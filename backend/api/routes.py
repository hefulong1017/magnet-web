"""REST API 路由：任务、播放、转码、下载、SSE、设置与格式说明。"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import mimetypes
import os
import re
import time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.datastructures import UploadFile

from ..config import ConfigError, build_updated_settings, save_settings
from ..core.errors import AppError
from ..core.events import Event
from ..core.media import FORMAT_INFO, MediaProbeError
from ..core.parser import extract_magnet, parse_magnet, parse_source_text, parse_torrent_bytes
from .security import AUTH_COOKIE, ParseLimiter, is_request_authenticated, make_session_token

router = APIRouter(prefix="/api")
logger = logging.getLogger("magnet.api")

SUBTITLE_EXTS = {"srt", "ass", "ssa", "vtt"}
CHUNK_SIZE = 1024 * 1024  # 1MB 分块读取，绝不把大文件整个读入内存
SSE_KEEPALIVE_SEC = 15.0


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------

async def _read_json(request: Request) -> Any:
    try:
        raw = await request.body()
    except Exception as exc:
        raise AppError("INVALID_REQUEST", "读取请求体失败", 400) from exc
    if len(raw) > 512 * 1024:
        raise AppError("REQUEST_TOO_LARGE", "请求体过大", 413)
    try:
        return json.loads(raw.decode("utf-8") if raw else "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError("INVALID_JSON", "请求体不是合法的 JSON", 400) from exc


def _require_dict(data: Any, message: str = "请求体必须是 JSON 对象") -> dict[str, Any]:
    if not isinstance(data, dict):
        raise AppError("INVALID_REQUEST", message, 400)
    return data


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _settings(request: Request):
    return request.app.state.settings


def _engine(request: Request):
    return request.app.state.engine


def _store(request: Request):
    return request.app.state.store


def _transcode(request: Request):
    return request.app.state.transcode


def _ext_of(path: str) -> str:
    return PurePosixPath(path).suffix.lower().lstrip(".")


def _content_disposition(filename: str) -> str:
    """ASCII 回退名 + RFC 5987 UTF-8 文件名，兼容中文与老浏览器。"""
    name = str(filename or "download").replace("\r", "").replace("\n", "").replace("\x00", "")
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    ascii_stem = "".join(ch if 0x20 <= ord(ch) <= 0x7E and ch not in {'"', "\\", "/"} else "_" for ch in stem)
    ascii_stem = re.sub(r"_+", "_", ascii_stem).strip(" ._")[:96] or "file"
    ascii_ext = "".join(ch for ch in ext if ch.isascii() and (ch.isalnum() or ch in "-_"))[:16]
    ascii_name = f"{ascii_stem}.{ascii_ext}" if ascii_ext else ascii_stem
    encoded = quote(name, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


def _parse_range(range_header: str | None, total_size: int) -> tuple[int, int]:
    """解析单个 bytes Range，返回闭区间 (start, end)；非法时抛 ValueError。"""
    if total_size <= 0:
        return 0, -1
    if not range_header:
        return 0, total_size - 1
    header = range_header.strip()
    if not header.lower().startswith("bytes="):
        raise ValueError("unit")
    spec = header[6:].strip()
    if "," in spec:
        raise ValueError("multiple ranges not supported")
    if "-" not in spec:
        raise ValueError("missing dash")
    start_s, end_s = spec.split("-", 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    if start_s == "":
        if not end_s.isdigit():
            raise ValueError("bad suffix")
        suffix = int(end_s)
        if suffix <= 0:
            raise ValueError("zero suffix")
        start = max(0, total_size - suffix)
        end = total_size - 1
    else:
        if not start_s.isdigit() or (end_s and not end_s.isdigit()):
            raise ValueError("bad number")
        start = int(start_s)
        if start >= total_size:
            raise ValueError("out of range")
        end = total_size - 1 if end_s == "" else min(int(end_s), total_size - 1)
        if end < start:
            raise ValueError("end before start")
    return start, end


def _range_error(total_size: int) -> JSONResponse:
    return JSONResponse(
        status_code=416,
        content={"code": "RANGE_NOT_SATISFIABLE", "message": "请求的 Range 超出文件范围或不合法"},
        headers={"Content-Range": f"bytes */{total_size}", "Accept-Ranges": "bytes"},
    )


def _read_at(path: Path, offset: int, length: int) -> bytes:
    """线程中按偏移读取文件片段；只读取 length 字节。"""
    with open(path, "rb") as fh:
        fh.seek(offset)
        return fh.read(length)


async def _range_generator(request: Request, engine, stream_wait: float, path: Path,
                           task_id: str, index: int, start: int, length: int):
    """边下边传：每 1MB 检查一次 piece 是否已下载；未就绪则短暂等待。"""
    position = start
    remaining = length
    while remaining > 0:
        if await request.is_disconnected():
            break
        chunk_len = min(CHUNK_SIZE, remaining)
        try:
            await engine.wait_for_file_bytes(task_id, index, position, chunk_len, timeout=stream_wait)
        except AppError:
            # 响应头已发出，只能结束连接。浏览器会保留已缓冲内容，用户可拖动重试。
            break
        try:
            data = await asyncio.to_thread(_read_at, path, position, chunk_len)
        except OSError:
            break
        if not data:
            break
        yield data
        position += len(data)
        remaining -= len(data)


async def _stream_file_response(request: Request, *, task_id: str, index: int, attachment: bool,
                                direct_only: bool) -> Response:
    engine = _engine(request)
    store = _store(request)
    settings = _settings(request)
    file = engine.file_info(task_id, index)
    size = int(file["size"])
    if not attachment:
        if not file["playable"]:
            raise AppError("NOT_PLAYABLE", "该文件不是可播放的音视频格式，请使用下载。", 400)
        cached = engine.get_cached_media(task_id, index)
        if cached and cached.get("mode") not in {"direct"}:
            raise AppError(
                "TRANSCODE_REQUIRED",
                f"该文件需要转码播放，请使用 /api/transcode/{task_id}/{index}/playlist.m3u8。",
                409,
            )

    range_header = request.headers.get("range")
    try:
        start, end = _parse_range(range_header, size)
    except ValueError:
        return _range_error(size)
    partial = bool(range_header) and size > 0
    length = max(0, end - start + 1) if size > 0 else 0

    if attachment:
        state = engine.get_summary(task_id)["state"]
        if int(file["priority"]) == 0 or state in {"paused", "error", "queued"}:
            engine.prepare_download(task_id, index)
    else:
        engine.prepare_playback(task_id, index, byte_offset=start)

    if size > 0 and length > 0:
        initial = min(length, 64 * 1024 if attachment else 256 * 1024)
        await engine.wait_for_file_bytes(
            task_id, index, start, initial, timeout=float(settings.stream_wait_sec)
        )

    path = store.resolve_file_path(task_id, index)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
        "Content-Length": str(length),
        "X-Play-Mode": "download" if attachment else "direct",
    }
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if attachment:
        headers["Content-Disposition"] = _content_disposition(PurePosixPath(file["path"]).name)
        media_type = "application/octet-stream"
    else:
        media_type = mimetypes.guess_type(file["path"])[0] or "application/octet-stream"

    if length == 0:
        return Response(status_code=206 if partial else 200, headers=headers, media_type=media_type)

    generator = _range_generator(
        request, engine, float(settings.stream_wait_sec), path, task_id, index, start, length
    )
    return StreamingResponse(
        generator,
        status_code=206 if partial else 200,
        media_type=media_type,
        headers=headers,
    )


# ---------------------------------------------------------------------------
# 访问口令登录（替代浏览器原生 Basic 弹窗，登录后 Cookie 同时供 video/HLS/下载使用）
# ---------------------------------------------------------------------------

@router.get("/auth/status")
async def auth_status(request: Request):
    settings = _settings(request)
    required = bool(settings.access_password)
    return {
        "auth_required": required,
        "authenticated": (not required) or is_request_authenticated(request, settings.access_password),
    }


@router.post("/auth/login")
async def auth_login(request: Request):
    settings = _settings(request)
    body = _require_dict(await _read_json(request))
    if not settings.access_password:
        return {"ok": True, "auth_required": False}
    password = body.get("password")
    if not isinstance(password, str) or not password:
        raise AppError("INVALID_PASSWORD", "请输入访问口令", 400)
    if not hmac.compare_digest(password.encode("utf-8"), settings.access_password.encode("utf-8")):
        # 简单延迟，降低本地/内网暴力尝试速度
        await asyncio.sleep(0.25)
        raise AppError("INVALID_PASSWORD", "访问口令不正确", 401)
    response = JSONResponse({"ok": True, "auth_required": True})
    response.set_cookie(
        AUTH_COOKIE,
        make_session_token(settings.access_password),
        max_age=7 * 24 * 3600,
        httponly=True,
        samesite="strict",
        secure=(request.url.scheme == "https"),
        path="/",
    )
    return response


@router.post("/auth/logout")
async def auth_logout(request: Request):
    response = JSONResponse({"ok": True})
    response.delete_cookie(AUTH_COOKIE, path="/", samesite="strict", httponly=True)
    return response


# ---------------------------------------------------------------------------
# 任务：新增 / 列表 / 详情 / 操作
# ---------------------------------------------------------------------------

@router.post("/torrents")
async def create_torrent(request: Request):
    settings = _settings(request)
    engine = _engine(request)
    limiter: ParseLimiter = request.app.state.limiter
    content_type = (request.headers.get("content-type") or "").lower()
    ip = _client_ip(request)

    async with limiter.slot(ip, int(settings.max_parse_concurrent_per_ip)):
        if "application/json" in content_type:
            body = _require_dict(await _read_json(request))
            kind = str(body.get("kind") or "").strip().lower()
            if kind != "magnet":
                raise AppError("INVALID_KIND", "JSON 请求的 kind 只支持 \"magnet\"；.torrent 请用 multipart 上传。", 400)
            uri_raw = body.get("uri")
            if not isinstance(uri_raw, str):
                raise AppError("INVALID_MAGNET", "uri 必须是磁力链接文本", 400)
            cleaned = extract_magnet(uri_raw, max_chars=int(settings.max_input_chars))
            parsed = parse_magnet(cleaned)
            summary = await asyncio.to_thread(engine.add_from_parsed, parsed, None)
            return {"id": summary["id"], "task": summary}

        if "multipart/form-data" in content_type:
            try:
                form = await request.form()
            except Exception as exc:
                raise AppError("INVALID_UPLOAD", f"解析上传表单失败：{exc}", 400) from exc
            upload = form.get("file")
            if upload is None:
                for value in form.values():
                    if isinstance(value, UploadFile):
                        upload = value
                        break
            if not isinstance(upload, UploadFile):
                raise AppError("INVALID_UPLOAD", "请通过 file 字段上传 .torrent 文件", 400)
            max_bytes = int(settings.max_upload_mb) * 1024 * 1024
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise AppError(
                        "TORRENT_TOO_LARGE",
                        f"种子文件不能超过 {settings.max_upload_mb}MB",
                        413,
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            await upload.close()
            if not data:
                raise AppError("INVALID_TORRENT", "上传的种子文件为空", 400)
            filename = PurePosixPath((upload.filename or "upload.torrent").replace("\\", "/")).name[:200]
            parsed = await asyncio.to_thread(parse_torrent_bytes, data, filename)
            summary = await asyncio.to_thread(engine.add_from_parsed, parsed, data)
            return {"id": summary["id"], "task": summary}

        raise AppError(
            "UNSUPPORTED_CONTENT_TYPE",
            "请使用 application/json 提交磁力，或用 multipart/form-data 上传 .torrent 文件。",
            415,
        )


@router.get("/torrents")
async def list_torrents(request: Request):
    tasks = _engine(request).list_tasks()
    return {"tasks": tasks, "count": len(tasks)}


@router.get("/torrents/{task_id}")
async def get_torrent(
    request: Request,
    task_id: str,
    file_offset: int = Query(0, ge=0),
    file_limit: int = Query(100, ge=1, le=500),
):
    return _engine(request).get_detail(task_id, file_offset=file_offset, file_limit=file_limit)


@router.post("/torrents/{task_id}/action")
async def torrent_action(request: Request, task_id: str):
    body = _require_dict(await _read_json(request))
    action = body.get("action")
    if not isinstance(action, str):
        raise AppError("INVALID_ACTION", "缺少 action 字段", 400)
    file_indices = body.get("file_indices")
    if file_indices is not None and not isinstance(file_indices, list):
        raise AppError("INVALID_FILE_INDICES", "file_indices 必须是整数数组", 400)
    delete_files = bool(body.get("delete_files", False))
    result = _engine(request).action(task_id, action, file_indices=file_indices, delete_files=delete_files)
    return result


@router.post("/torrents/{task_id}/selection")
async def set_selection(request: Request, task_id: str):
    body = _require_dict(await _read_json(request))
    mode = body.get("mode")
    if not isinstance(mode, str):
        raise AppError("INVALID_SELECTION_MODE", "缺少 mode 字段", 400)
    indices = body.get("indices")
    if indices is not None and not isinstance(indices, list):
        raise AppError("INVALID_FILE_INDICES", "indices 必须是整数数组", 400)
    return _engine(request).set_selection(task_id, mode, indices=indices)


@router.post("/torrents/{task_id}/files/{index}/priority")
async def set_file_priority(request: Request, task_id: str, index: int):
    body = _require_dict(await _read_json(request))
    if "priority" not in body:
        raise AppError("INVALID_PRIORITY", "缺少 priority 字段（0~7）", 400)
    return _engine(request).set_file_priority(task_id, index, body["priority"])


# ---------------------------------------------------------------------------
# 播放信息、直连流、HLS 转码、字幕
# ---------------------------------------------------------------------------

def _playback_payload(request: Request, task_id: str, index: int, entry: dict[str, Any]) -> dict[str, Any]:
    engine = _engine(request)
    transcode = _transcode(request)
    settings = _settings(request)
    task = _store(request).get(task_id)
    file = engine.file_info(task_id, index)
    mode = entry.get("mode", "unsupported")
    probe = entry.get("probe") or {}
    tools = transcode.tool_status()
    if mode == "hls" and not tools["can_transcode"]:
        if not settings.transcode_enabled:
            raise AppError("TRANSCODE_DISABLED", "当前格式需要转码，但转码功能已关闭。请在设置中启用或下载后用本地播放器打开。", 422)
        raise AppError(
            "FFMPEG_MISSING",
            "当前格式需要转码，但未找到可用的 ffmpeg / ffprobe。请先安装 ffmpeg 并加入 PATH，然后重启服务。",
            503,
        )
    if mode == "unsupported":
        raise AppError("FORMAT_UNSUPPORTED", "该格式暂不支持在线播放，请下载后使用本地播放器打开。", 422)

    video_parent = str(PurePosixPath(task.files[index]["path"]).parent)
    video_stem = PurePosixPath(task.files[index]["path"]).stem.lower()
    subtitles: list[dict[str, Any]] = []
    for item in task.files:
        if item.get("kind") != "subtitle":
            continue
        ext = _ext_of(item["path"])
        if ext not in SUBTITLE_EXTS:
            continue
        sub_path = PurePosixPath(item["path"])
        same_parent = str(sub_path.parent) == video_parent
        same_stem = sub_path.stem.lower().startswith(video_stem)
        subtitles.append({
            "index": item["index"],
            "label": sub_path.name if same_parent else item["path"],
            "ext": ext,
            "selected": int(item.get("priority", 0)) > 0,
            "match": bool(same_parent and same_stem),
            "url": f"/api/subtitles/{task_id}/{item['index']}",
        })
        if len(subtitles) >= 50:
            break
    subtitles.sort(key=lambda s: (not s["match"], not s["selected"], s["label"]))

    return {
        "ready": True,
        "task_id": task_id,
        "index": index,
        "file": file,
        "mode": mode,
        "ext": entry.get("ext") or _ext_of(file["path"]),
        "probe": probe,
        "audio_tracks": probe.get("audio_tracks") or [],
        "subtitles": subtitles,
        "stream_url": f"/api/stream/{task_id}/{index}",
        "hls_url": f"/api/transcode/{task_id}/{index}/playlist.m3u8",
        "transcode_available": bool(tools["can_transcode"]),
        "transcode_enabled": bool(settings.transcode_enabled),
        "stream_wait_sec": int(settings.stream_wait_sec),
        "segment_seconds": int(settings.segment_seconds),
    }


async def _ensure_media_entry(request: Request, task_id: str, index: int, wait_seconds: float,
                              byte_offset: int = 0) -> tuple[dict[str, Any] | None, str]:
    """确保 ffprobe 缓存可用；返回 (entry, 未就绪原因)。会先调用 prepare_playback 提高优先级。"""
    engine = _engine(request)
    store = _store(request)
    transcode = _transcode(request)
    file = engine.file_info(task_id, index)
    if not file["playable"]:
        raise AppError("NOT_PLAYABLE", "该文件不是可播放的音视频格式，请直接下载。", 400)
    cached = engine.get_cached_media(task_id, index)
    if cached:
        return cached, ""

    engine.prepare_playback(task_id, index, byte_offset=byte_offset)
    # 探测只需要容器头部 + 尾部索引：真正播放/转码所需的后续字节由 stream 与 segment 路由分别等待。
    required = min(engine.prefix_bytes_required(task_id, index), 4 * 1024 * 1024)
    head_probe = min(required, 1024 * 1024)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(1.0, wait_seconds)
    size = int(file.get("size") or 0)
    tail = engine.tail_bytes_required(task_id, index)
    seq_waits: list[tuple[int, int, str]] = [(0, head_probe, "头部")]
    # 索引区（MP4 moov / MKV Cues / AVI idx1）通常在文件尾部，必须先拿到才能探测与起播
    if tail > 0 and size > required:
        seq_waits.append((max(0, size - tail), tail, "文件尾部索引"))
    seq_waits.append((0, required, "头部"))

    path = store.resolve_file_path(task_id, index)
    ext = _ext_of(file["path"])

    # 关键：不等整段 4MB 全部到齐再探测。真实 swarm 里总有几片卡在慢节点上，
    # 硬等会把起播拖到 40 秒。这里每轮先拿一小段数据，然后立刻试探测；
    # ffprobe 能读到 moov / Cues 就说明可以起播了。
    last_reason = ""
    complete = engine.is_file_complete(task_id, index)
    while True:
        remaining = deadline - loop.time()
        if not path.is_file():
            if remaining <= 0.3:
                return None, "文件尚未写入磁盘，正在等待下载开始…"
            await asyncio.sleep(0.4)
            continue
        try:
            probe = await asyncio.to_thread(transcode.probe, path)
        except MediaProbeError as exc:
            probe = None
            if complete:
                logger.warning("probe failed task=%s index=%s err=%s", task_id, index, exc)
                raise AppError(
                    "PROBE_FAILED",
                    "媒体探测失败：文件可能损坏、尚未下载完整，或不是有效的音视频文件。",
                    422,
                ) from exc
        if probe is not None:
            mode = transcode.decide_mode(probe, ext)
            return engine.cache_probe(task_id, index, probe, mode, ext), ""
        if remaining <= 0.3:
            offset, length, phase = seq_waits[-1]
            diag = engine.piece_range_diag(task_id, index, offset, length)
            return None, (
                f"正在优先下载{phase}与文件索引，还没有下载到足够的数据。"
                "请确认任务正在下载、磁盘空间充足，并且已经连接到节点。" + (last_reason or f" [{diag}]")
            )
        waited = False
        for offset, length, phase in seq_waits:
            try:
                await engine.wait_for_file_bytes(
                    task_id, index, offset, max(1, length), timeout=min(2.5, max(0.4, remaining))
                )
                waited = True
                break
            except AppError as exc:
                if exc.code != "BUFFER_TIMEOUT":
                    raise
                last_reason = (
                    f"（{phase}仍缺数据：{engine.piece_range_diag(task_id, index, offset, length)}）"
                )
        if not waited:
            engine.prepare_playback(task_id, index, byte_offset=byte_offset)
            await asyncio.sleep(0.2)


@router.get("/torrents/{task_id}/files/{index}/playback")
async def playback_info(request: Request, task_id: str, index: int):
    engine = _engine(request)
    settings = _settings(request)
    file = engine.file_info(task_id, index)
    if not file["playable"]:
        raise AppError("NOT_PLAYABLE", "该文件不是可播放的音视频格式，请直接下载。", 400)
    engine.prepare_playback(task_id, index, byte_offset=0)
    entry, reason = await _ensure_media_entry(
        request, task_id, index, wait_seconds=float(min(12, settings.stream_wait_sec))
    )
    if entry is None:
        summary = engine.get_summary(task_id)
        return {
            "ready": False,
            "reason": reason,
            "state": summary["state"],
            "error": summary.get("error", ""),
            "file": file,
        }
    return _playback_payload(request, task_id, index, entry)


@router.get("/stream/{task_id}/{index}")
async def stream_file(request: Request, task_id: str, index: int):
    return await _stream_file_response(request, task_id=task_id, index=index, attachment=False, direct_only=True)


@router.get("/download/{task_id}/{index}")
async def download_file(request: Request, task_id: str, index: int):
    return await _stream_file_response(request, task_id=task_id, index=index, attachment=True, direct_only=False)


@router.get("/transcode/{task_id}/{index}/playlist.m3u8")
async def transcode_playlist(
    request: Request,
    task_id: str,
    index: int,
    audio: int = Query(0, ge=0, le=64),
    force: bool = Query(False),
):
    transcode = _transcode(request)
    settings = _settings(request)
    engine = _engine(request)
    entry, reason = await _ensure_media_entry(
        request, task_id, index, wait_seconds=float(min(12, settings.stream_wait_sec))
    )
    if entry is None:
        raise AppError("BUFFER_TIMEOUT", reason or "还没有下载到足够的数据，请稍后重试。", 425)
    probe = entry["probe"]
    tracks = probe.get("audio_tracks") or []
    if tracks:
        if audio >= len(tracks):
            raise AppError("AUDIO_TRACK_NOT_FOUND", "所选音轨不存在", 404)
    elif audio != 0:
        raise AppError("AUDIO_TRACK_NOT_FOUND", "该文件没有音轨", 404)
    engine.prepare_playback(task_id, index, byte_offset=0)
    # 文件已完整下载且视频是 H.264：整片直接封装成 HLS（不重编码视频），弱 CPU 上也能秒起播
    if settings.transcode_enabled and engine.is_file_complete(task_id, index) and transcode.remux_allowed(probe):
        store = _store(request)
        try:
            remux_path = await asyncio.to_thread(
                transcode.ensure_remux_playlist, task_id, index,
                store.resolve_file_path(task_id, index), probe, audio,
            )
        except AppError:
            remux_path = None
        if remux_path is not None:
            text = transcode.build_remux_playlist_text(remux_path, audio_index=audio)
            return Response(
                content=text,
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store", "X-Play-Mode": "hls", "X-Play-Mode-Detail": "remux"},
            )
    text = transcode.build_playlist(task_id, index, probe, audio_index=audio, force=bool(force))
    return Response(
        content=text,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store", "X-Play-Mode": "hls"},
    )


@router.get("/transcode/{task_id}/{index}/segment/{seg_no}.ts")
async def transcode_segment(
    request: Request,
    task_id: str,
    index: int,
    seg_no: int,
    audio: int = Query(0, ge=0, le=64),
):
    engine = _engine(request)
    transcode = _transcode(request)
    settings = _settings(request)
    store = _store(request)
    entry = engine.get_cached_media(task_id, index)
    if entry is None:
        entry, reason = await _ensure_media_entry(
            request, task_id, index, wait_seconds=float(min(12, settings.stream_wait_sec))
        )
        if entry is None:
            raise AppError("BUFFER_TIMEOUT", reason or "还没有下载到足够的数据，请稍后重试。", 425)
    probe = entry["probe"]
    tracks = probe.get("audio_tracks") or []
    if tracks:
        if audio >= len(tracks):
            raise AppError("AUDIO_TRACK_NOT_FOUND", "所选音轨不存在", 404)
    elif audio != 0:
        raise AppError("AUDIO_TRACK_NOT_FOUND", "该文件没有音轨", 404)

    # 已生成快速封装（video copy）HLS 时直接返回对应分片
    remux_seg = transcode.remux_segment_path(task_id, index, audio, seg_no)
    if remux_seg is not None:
        return FileResponse(
            remux_seg,
            media_type="video/mp2t",
            headers={"Cache-Control": "public, max-age=3600", "X-Play-Mode": "hls"},
        )

    duration = float(probe.get("duration") or 0)
    if duration <= 0:
        raise AppError("TRANSCODE_FAILED", "无法获取媒体时长，不能分段转码。", 422)
    seg_seconds = float(settings.segment_seconds)
    segment_count = int(math.ceil(duration / seg_seconds))
    if seg_no < 0 or seg_no >= segment_count:
        raise AppError("SEGMENT_NOT_FOUND", "请求的转码分片不存在", 404)

    file = engine.file_info(task_id, index)
    size = int(file["size"])
    start = seg_no * seg_seconds
    end = min(duration, start + seg_seconds)
    byte_offset = int(size * min(1.0, max(0.0, start / duration))) if duration > 0 else 0
    engine.prepare_playback(task_id, index, byte_offset=byte_offset)

    required = engine.estimate_bytes_for_time(task_id, index, end, headroom_seconds=2.0)
    if seg_no == 0:
        required = max(required, engine.prefix_bytes_required(task_id, index))
    required = min(size, max(1, required))
    try:
        await engine.wait_for_file_bytes(
            task_id, index, 0, required, timeout=float(settings.stream_wait_sec)
        )
    except AppError as exc:
        if exc.code == "BUFFER_TIMEOUT":
            raise AppError(
                "BUFFER_TIMEOUT",
                f"第 {seg_no + 1} 段还在等待下载数据（需要约 {required // (1024 * 1024)}MB）。"
                "请保持任务运行，播放器会自动重试。",
                425,
            ) from exc
        raise
    # 转码/seek 依赖文件尾部索引（moov / Cues）；未拿到时尽力等待，超时也先尝试转码
    tail = engine.tail_bytes_required(task_id, index)
    if tail > 0 and size > required:
        try:
            await engine.wait_for_file_bytes(
                task_id, index, max(0, size - tail), tail,
                timeout=float(min(10, settings.stream_wait_sec)),
            )
        except AppError:
            pass

    source_path = store.resolve_file_path(task_id, index)
    try:
        out_path = await asyncio.to_thread(
            transcode.ensure_segment,
            task_id, index, source_path, probe, seg_no, audio, seg_seconds,
        )
    except AppError as exc:
        if exc.code == "TRANSCODE_FAILED":
            # hls.js 对 5xx 更容易触发重试；明确返回 500 表示服务端处理失败
            raise
        raise
    return FileResponse(
        out_path,
        media_type="video/mp2t",
        headers={"Cache-Control": "public, max-age=3600", "X-Play-Mode": "hls"},
    )


@router.get("/subtitles/{task_id}/{index}")
async def get_subtitle(request: Request, task_id: str, index: int):
    engine = _engine(request)
    transcode = _transcode(request)
    settings = _settings(request)
    file = engine.file_info(task_id, index)
    if file["kind"] != "subtitle":
        raise AppError("NOT_SUBTITLE", "该文件不是字幕文件", 400)
    ext = _ext_of(file["path"])
    if ext not in SUBTITLE_EXTS:
        raise AppError("SUBTITLE_UNSUPPORTED", f".{ext} 字幕暂不支持在线加载，请下载后使用本地播放器。", 422)
    if int(file["priority"]) == 0:
        engine.set_file_priority(task_id, index, 1)
    try:
        await engine.wait_for_file_bytes(
            task_id, index, 0, max(1, int(file["size"])),
            timeout=float(min(15, settings.stream_wait_sec)),
        )
    except AppError as exc:
        if exc.code in {"FILE_NOT_DOWNLOADING", "BUFFER_TIMEOUT"}:
            raise AppError("SUBTITLE_NOT_READY", "字幕文件尚未下载完成，请保持任务运行后重试。", 409) from exc
        raise
    path = _store(request).resolve_file_path(task_id, index)
    try:
        vtt = await asyncio.to_thread(transcode.subtitle_to_vtt, path, ext)
    except AppError:
        raise
    except Exception as exc:
        logger.exception("字幕转换异常：%s", exc)
        raise AppError("SUBTITLE_FAILED", "字幕转换失败，请下载字幕文件后用本地播放器加载。", 500) from exc
    return Response(
        content=vtt,
        media_type="text/vtt; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# SSE 事件
# ---------------------------------------------------------------------------

def _sse_format(event_type: str, payload: dict[str, Any]) -> str:
    safe_type = re.sub(r"[^a-z_]", "", event_type.lower()) or "message"
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {safe_type}\ndata: {data}\n\n"


@router.get("/events")
async def sse_events(request: Request, task_id: str | None = None):
    engine = _engine(request)
    if task_id is not None:
        engine.store.get(task_id)  # 不存在直接 404
    bus = request.app.state.bus
    queue = bus.subscribe(task_id)

    async def generator():
        try:
            yield ": connected\n\n"
            yield _sse_format("hello", {
                "type": "hello", "task_id": task_id,
                "data": {"ok": True, "ts": time.time()}, "ts": time.time(),
            })
            if task_id is not None:
                try:
                    summary = engine.get_summary(task_id)
                    yield _sse_format("task_update", {
                        "type": "task_update", "task_id": task_id, "data": summary, "ts": time.time(),
                    })
                except AppError:
                    pass
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=SSE_KEEPALIVE_SEC)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                except asyncio.CancelledError:
                    break
                yield _sse_format(str(payload.get("type") or "message"), payload)
        except asyncio.CancelledError:
            pass
        finally:
            bus.unsubscribe(queue)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# 设置、格式说明、健康检查
# ---------------------------------------------------------------------------

def _settings_response(request: Request, restart_required: list[str] | None = None) -> dict[str, Any]:
    settings = _settings(request)
    transcode = _transcode(request)
    return {
        "settings": settings.public_dict(),
        "tools": transcode.tool_status(),
        "cache": transcode.cache_stats(),
        "restart_required": restart_required or [],
    }


@router.get("/settings")
async def get_settings(request: Request):
    return _settings_response(request)


@router.put("/settings")
async def put_settings(request: Request):
    patch = _require_dict(await _read_json(request))
    old = _settings(request)
    try:
        new, restart_required = build_updated_settings(old, patch)
    except ConfigError as exc:
        raise AppError("INVALID_SETTINGS", str(exc), 400) from exc
    save_settings(new)
    request.app.state.settings = new
    app_engine = _engine(request)
    app_engine.apply_runtime_settings(new)
    _transcode(request).settings = new
    logger.info(
        "配置已更新：max_concurrent=%s download_limit_kb=%s upload_limit_kb=%s transcode=%s restart_required=%s",
        new.max_concurrent_tasks, new.download_limit_kb, new.upload_limit_kb,
        new.transcode_enabled, restart_required,
    )
    return _settings_response(request, restart_required)


@router.post("/cache/cleanup")
async def cleanup_cache(request: Request):
    transcode = _transcode(request)
    transcode._last_cleanup = 0.0
    result = await asyncio.to_thread(transcode.cleanup_cache)
    return {"result": result, "cache": transcode.cache_stats()}


@router.get("/formats")
async def get_formats(request: Request):
    transcode = _transcode(request)
    settings = _settings(request)
    return {
        "formats": FORMAT_INFO,
        "tools": transcode.tool_status(),
        "segment_seconds": int(settings.segment_seconds),
        "direct_containers": sorted(["mp4", "m4v", "mov", "webm"]),
        "direct_audio": sorted(["mp3", "m4a", "wav", "flac", "ogg", "oga", "opus", "weba"]),
    }


@router.get("/health")
async def health(request: Request):
    engine = _engine(request)
    transcode = _transcode(request)
    lt = engine.lt
    return {
        "status": "ok",
        "version": "1.0.0",
        "libtorrent_available": bool(engine.available and engine.session is not None),
        "libtorrent_version": getattr(lt, "__version__", None) if lt is not None else None,
        "tools": transcode.tool_status(),
        "tasks": _store(request).count(),
        "time": time.time(),
    }


# 必须放在所有 /api 路由之后：未匹配的 API 路径统一返回 JSON 404
@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def api_not_found(path: str):
    raise AppError("NOT_FOUND", "接口不存在", 404)