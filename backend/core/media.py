"""ffprobe 媒体探测、ffmpeg HLS 分片转码、缓存清理与字幕转 VTT。"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any

from .errors import AppError
from .parser import SUBTITLE_EXTS, _detect_fallback_encoding, _try_decode

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DIRECT_VIDEO_EXTS = {"mp4", "m4v", "mov", "webm"}
DIRECT_AUDIO_EXTS = {"mp3", "m4a", "wav", "flac", "ogg", "oga", "opus", "weba"}
DIRECT_AUDIO_CODECS = {
    "mp3", "aac", "flac", "opus", "vorbis", "pcm_s16le", "pcm_s16be", "pcm_u8",
    "pcm_f32le", "pcm_s24le", "pcm_s32le",
}
CONVERTIBLE_SUBTITLE_EXTS = {"srt", "ass", "ssa", "vtt"}

# 输出给 /api/formats 的静态说明
FORMAT_INFO: dict[str, Any] = {
    "containers": ["MP4", "M4V", "MOV", "WebM", "MKV", "AVI", "WMV", "FLV", "TS", "M2TS", "MPG", "MPEG", "RMVB", "RM", "OGV", "OGM", "3GP", "ASF", "VOB"],
    "video_codecs": ["H.264", "HEVC (H.265)", "VP8", "VP9", "AV1", "MPEG-2", "MPEG-4", "DivX / XviD", "WMV2 / WMV3 / VC-1", "RV10~RV40", "FLV1", "VP6", "MSMPEG4"],
    "audio_codecs": ["AAC", "MP3", "AC3 / E-AC3", "DTS", "FLAC", "Opus", "Vorbis", "WMA / WMAPRO", "Cook (RealAudio)", "AMR", "PCM", "ALAC"],
    "direct_browser": [
        "MP4 / M4V / MOV：H.264 视频 + AAC/MP3 音频（或无音频）",
        "WebM：VP8 / VP9 / AV1 视频 + Opus / Vorbis 音频",
        "音频直连：MP3、M4A(AAC)、WAV、FLAC、OGG/Opus（取决于浏览器）",
    ],
    "transcoded": "其余容器/编码统一由 ffmpeg 实时转为 H.264 + AAC 的 MPEG-TS HLS 分片（6 秒一段，按需转码并缓存），由 hls.js 或 Safari 原生 HLS 播放。",
    "subtitles": "支持 SRT / ASS / SSA / VTT 转为 WebVTT 外挂字幕；不做视频内烧录（burn-in）。",
    "unsupported": [
        "DRM / 加密媒体（Widevine、FairPlay、PlayReady 等）",
        "带密码的压缩包、ISO 光盘镜像、游戏程序或普通数据文件",
        "需要专用解码器且 ffmpeg 不支持的私有格式",
        "RealMedia 的某些极端旧编码（Cook/RealVideo 由 ffmpeg 尽力解码，失败时只能下载后用本地播放器）",
    ],
    "legacy_webtransport": "不采用纯前端 WebTorrent：WebRTC 浏览器节点无法访问传统 BitTorrent 的 DHT/TRACKER 生态，且无法调用 ffmpeg，无法满足全格式转码与本地任务持久化。",
}


class MediaProbeError(Exception):
    pass


def _clean_error(raw: bytes | str, limit: int = 320) -> str:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    text = " ".join(text.strip().split())
    return text[-limit:]


def _safe_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _rate_to_float(value: Any) -> float:
    text = str(value or "")
    if "/" in text:
        left, _, right = text.partition("/")
        try:
            den = float(right)
            return float(left) / den if den else 0.0
        except ValueError:
            return 0.0
    return _safe_float(text)


class TranscodeService:
    def __init__(self, settings, logger: logging.Logger | None = None) -> None:
        self.settings = settings
        self.logger = logger or logging.getLogger("magnet.media")
        self._segment_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._last_cleanup = 0.0

    # ---------------- 工具可用性 ----------------
    def resolve_tool(self, configured: str) -> str | None:
        if not configured:
            return None
        path = Path(configured).expanduser()
        if path.parent != Path(".") or os.sep in configured or (os.altsep and os.altsep in configured):
            return str(path) if path.is_file() else None
        return shutil.which(configured)

    def tool_status(self) -> dict[str, Any]:
        ffmpeg = self.resolve_tool(self.settings.ffmpeg_path)
        ffprobe = self.resolve_tool(self.settings.ffprobe_path)
        return {
            "ffmpeg_available": bool(ffmpeg),
            "ffprobe_available": bool(ffprobe),
            "ffmpeg_path": ffmpeg or self.settings.ffmpeg_path,
            "ffprobe_path": ffprobe or self.settings.ffprobe_path,
            "transcode_enabled": bool(self.settings.transcode_enabled),
            "can_transcode": bool(ffmpeg and ffprobe and self.settings.transcode_enabled),
        }

    def _run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )

    # ---------------- ffprobe ----------------
    def probe(self, input_path: Path) -> dict[str, Any]:
        ffprobe = self.resolve_tool(self.settings.ffprobe_path)
        if not ffprobe:
            raise AppError(
                "FFPROBE_MISSING",
                "未找到 ffprobe，请先安装 ffmpeg 并确认已加入 PATH（或在设置中填写 ffprobe 路径）。",
                503,
            )
        if not input_path.is_file():
            raise MediaProbeError("文件尚未写入磁盘")
        cmd = [
            ffprobe, "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(input_path),
        ]
        try:
            proc = self._run(cmd, timeout=self.settings.probe_timeout_sec)
        except subprocess.TimeoutExpired as exc:
            raise MediaProbeError("ffprobe 探测超时") from exc
        except OSError as exc:
            raise MediaProbeError(f"无法启动 ffprobe：{exc}") from exc
        if proc.returncode != 0:
            raise MediaProbeError(_clean_error(proc.stderr) or "ffprobe 返回错误")
        try:
            raw = json.loads(proc.stdout.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError as exc:
            raise MediaProbeError("ffprobe 输出不是合法 JSON") from exc

        streams = raw.get("streams") or []
        fmt = raw.get("format") or {}
        video_stream = None
        for stream in streams:
            if stream.get("codec_type") != "video":
                continue
            if (stream.get("disposition") or {}).get("attached_pic"):
                continue  # 封面图不是视频轨
            video_stream = stream
            break

        audio_tracks: list[dict[str, Any]] = []
        for stream in streams:
            if stream.get("codec_type") != "audio":
                continue
            ordinal = len(audio_tracks)
            tags = stream.get("tags") or {}
            audio_tracks.append({
                "index": ordinal,
                "stream_index": stream.get("index"),
                "codec": (stream.get("codec_name") or "").lower(),
                "profile": stream.get("profile") or "",
                "channels": int(stream.get("channels") or 0),
                "channel_layout": stream.get("channel_layout") or "",
                "sample_rate": int(_safe_float(stream.get("sample_rate"))),
                "bit_rate": int(_safe_float(stream.get("bit_rate"))),
                "language": str(tags.get("language") or ""),
                "title": str(tags.get("title") or ""),
                "is_default": bool((stream.get("disposition") or {}).get("default")),
            })

        duration = _safe_float(fmt.get("duration"))
        if duration <= 0 and video_stream:
            duration = _safe_float(video_stream.get("duration"))
        if duration <= 0 and audio_tracks:
            for stream in streams:
                if stream.get("codec_type") == "audio":
                    duration = max(duration, _safe_float(stream.get("duration")))
                    break

        video = None
        if video_stream:
            video = {
                "codec": (video_stream.get("codec_name") or "").lower(),
                "profile": video_stream.get("profile") or "",
                "width": int(video_stream.get("width") or 0),
                "height": int(video_stream.get("height") or 0),
                "pix_fmt": video_stream.get("pix_fmt") or "",
                "fps": round(_rate_to_float(video_stream.get("avg_frame_rate")), 3),
                "bit_rate": int(_safe_float(video_stream.get("bit_rate"))),
            }

        ext = PurePosixPath(input_path.name).suffix.lower().lstrip(".")
        return {
            "duration": round(duration, 3),
            "size": int(_safe_float(fmt.get("size"))),
            "bit_rate": int(_safe_float(fmt.get("bit_rate"))),
            "format_name": fmt.get("format_name") or "",
            "ext": ext,
            "video": video,
            "audio_tracks": audio_tracks,
            "has_video": video is not None,
            "has_audio": bool(audio_tracks),
        }

    def decide_mode(self, probe: dict[str, Any], ext: str) -> str:
        """返回 direct / hls / unsupported。"""
        ext = (ext or probe.get("ext") or "").lower().lstrip(".")
        video = probe.get("video")
        audio_tracks = probe.get("audio_tracks") or []
        audio_codec = audio_tracks[0]["codec"] if audio_tracks else None

        if video:
            video_codec = video.get("codec")
            pix_fmt = video.get("pix_fmt")
            if (
                ext in {"mp4", "m4v", "mov"}
                and video_codec == "h264"
                and audio_codec in {None, "aac", "mp3"}
                and pix_fmt in {None, "", "yuv420p", "yuvj420p"}
            ):
                return "direct"
            if ext == "webm" and video_codec in {"vp8", "vp9", "av1"} and audio_codec in {None, "opus", "vorbis"}:
                return "direct"
            return "hls" if self.settings.transcode_enabled else "unsupported"

        if audio_tracks:
            if ext in DIRECT_AUDIO_EXTS and audio_codec in DIRECT_AUDIO_CODECS:
                return "direct"
            return "hls" if self.settings.transcode_enabled else "unsupported"
        return "unsupported"

    # ---------------- HLS ----------------
    def _segments_info(self, duration: float) -> tuple[int, float]:
        if not math.isfinite(duration) or duration <= 0:
            raise AppError("TRANSCODE_FAILED", "无法获取媒体时长，暂时不能分段转码。", 422)
        seg = float(self.settings.segment_seconds)
        count = int(math.ceil(duration / seg))
        if count > 50000:
            raise AppError("TRANSCODE_FAILED", "媒体时长异常，分段数量超过上限。", 422)
        return count, seg

    @staticmethod
    def _cache_root(task_id: str, file_index: int, audio_index: int) -> Path:
        # task_id 与索引均为内部校验过的整数/十六进制，不接收用户路径
        return Path("tasks") / task_id / str(int(file_index)) / f"a{int(audio_index)}"

    def _cache_dir(self, task_id: str, file_index: int, audio_index: int) -> Path:
        root = self.settings.transcode_cache_dir.resolve()
        target = (root / self._cache_root(task_id, file_index, audio_index)).resolve()
        if os.path.commonpath([str(root), str(target)]) != str(root):
            raise AppError("FORBIDDEN_PATH", "非法的转码缓存路径", 400)
        return target

    def build_playlist(self, task_id: str, file_index: int, probe: dict[str, Any],
                       audio_index: int = 0, force: bool = False) -> str:
        if not self.settings.transcode_enabled and not force:
            raise AppError("TRANSCODE_DISABLED", "转码功能已关闭，无法播放该格式。", 422)
        if not self.tool_status()["can_transcode"]:
            raise AppError(
                "FFMPEG_MISSING",
                "未找到可用的 ffmpeg / ffprobe，无法转码播放。请先安装 ffmpeg 并加入 PATH。",
                503,
            )
        duration = _safe_float(probe.get("duration"))
        count, seg = self._segments_info(duration)
        audio_tracks = probe.get("audio_tracks") or []
        if audio_index < 0 or audio_index >= len(audio_tracks):
            audio_index = 0
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            "#EXT-X-INDEPENDENT-SEGMENTS",
            f"#EXT-X-TARGETDURATION:{int(math.ceil(seg))}",
            "#EXT-X-MEDIA-SEQUENCE:0",
        ]
        for n in range(count):
            start = n * seg
            dur = min(seg, duration - start)
            if dur <= 0.001:
                break
            lines.append(f"#EXTINF:{dur:.3f},")
            lines.append(f"segment/{n}.ts?audio={audio_index}")
        lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    # ---------------- 快速封装（video copy）HLS ----------------
    @staticmethod
    def remux_allowed(probe: dict[str, Any]) -> bool:
        """H.264 8bit 视频可直接封装成 HLS（不重新编码视频），在弱 CPU 上也能秒起播。"""
        video = probe.get("video")
        if not video:
            return False
        if (video.get("codec") or "").lower() != "h264":
            return False
        pix = (video.get("pix_fmt") or "").lower()
        return pix in {"", "yuv420p", "yuvj420p", "nv12"}

    def _remux_dir(self, task_id: str, file_index: int, audio_index: int) -> Path:
        return self._cache_dir(task_id, file_index, audio_index) / "remux"

    def remux_segment_path(self, task_id: str, file_index: int, audio_index: int, seg_no: int) -> Path | None:
        path = self._remux_dir(task_id, file_index, audio_index) / f"seg_{int(seg_no):06d}.ts"
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            return None
        return None

    def ensure_remux_playlist(self, task_id: str, file_index: int, input_path: Path, probe: dict[str, Any],
                              audio_index: int = 0) -> Path | None:
        """整部文件 H.264 直接 copy 封装为 HLS（音频必要时仅音频转 AAC）。失败返回 None 回退到实时转码。"""
        if not self.remux_allowed(probe):
            return None
        status = self.tool_status()
        if not status["ffmpeg_available"] or not input_path.is_file():
            return None
        audio_tracks = probe.get("audio_tracks") or []
        if not audio_tracks:
            audio_index = 0
        elif audio_index < 0 or audio_index >= len(audio_tracks):
            return None
        out_dir = self._remux_dir(task_id, file_index, audio_index)
        playlist = out_dir / "index.m3u8"
        if playlist.is_file() and playlist.stat().st_size > 0:
            return playlist
        cache_key = f"remux:{task_id}:{file_index}:{audio_index}"
        with self._locks_guard:
            lock = self._segment_locks.setdefault(cache_key, threading.Lock())
        with lock:
            if playlist.is_file() and playlist.stat().st_size > 0:
                return playlist
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp_playlist = out_dir / "index.tmp.m3u8"
            seg_seconds = float(self.settings.segment_seconds)
            cmd: list[str] = [
                status["ffmpeg_path"], "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                "-i", str(input_path),
                "-map", "0:v:0", "-map_metadata", "-1", "-map_chapters", "-1", "-sn", "-dn",
                "-c:v", "copy",
            ]
            if audio_tracks:
                codec = (audio_tracks[audio_index].get("codec") or "").lower()
                if codec == "aac":
                    cmd += ["-c:a", "copy"]
                else:
                    cmd += ["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "160k"]
                cmd += ["-map", f"0:a:{audio_index}?"]
            else:
                cmd += ["-an"]
            cmd += [
                "-f", "hls", "-hls_time", f"{max(2.0, seg_seconds):.3f}",
                "-hls_playlist_type", "vod", "-hls_flags", "+independent_segments",
                "-hls_segment_filename", str(out_dir / "seg_%06d.ts"),
                str(tmp_playlist),
            ]
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=600, creationflags=CREATE_NO_WINDOW,
                )
                if proc.returncode != 0 or not tmp_playlist.is_file():
                    logger.warning("remux failed task=%s index=%s rc=%s err=%s", task_id, file_index,
                                   proc.returncode, (proc.stderr or "")[-400:])
                    shutil.rmtree(out_dir, ignore_errors=True)
                    return None
                os.replace(tmp_playlist, playlist)
                return playlist
            except Exception as exc:
                logger.warning("remux error task=%s index=%s err=%s", task_id, file_index, exc)
                shutil.rmtree(out_dir, ignore_errors=True)
                return None

    @staticmethod
    def build_remux_playlist_text(playlist_path: Path, audio_index: int = 0) -> str:
        """把 ffmpeg 生成的 m3u8 改写成本服务的分段路由。"""
        entries: list[tuple[str, int]] = []
        pending = ""
        for raw in playlist_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("#EXTINF"):
                pending = line
            elif line and not line.startswith("#"):
                m = re.search(r"seg_(\d+)\.ts", line)
                if m and pending:
                    entries.append((pending, int(m.group(1))))
                    pending = ""
        if not entries:
            raise AppError("TRANSCODE_FAILED", "快速封装未生成有效分片列表。", 500)
        max_dur = 6.0
        for ext, _ in entries:
            try:
                max_dur = max(max_dur, float(ext.split(":", 1)[1].split(",", 1)[0]))
            except Exception:
                pass
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            "#EXT-X-INDEPENDENT-SEGMENTS",
            f"#EXT-X-TARGETDURATION:{int(math.ceil(max_dur))}",
            "#EXT-X-MEDIA-SEQUENCE:0",
        ]
        for ext, n in entries:
            lines.append(ext)
            lines.append(f"segment/{n}.ts?audio={int(audio_index)}")
        lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def ensure_segment(self, task_id: str, file_index: int, input_path: Path, probe: dict[str, Any],
                       seg_no: int, audio_index: int = 0, seg_seconds: float | None = None) -> Path:
        """按需转码第 seg_no 段并原子写入缓存；同一段并发请求会串行等待。"""
        status = self.tool_status()
        if not status["ffmpeg_available"]:
            raise AppError(
                "FFMPEG_MISSING",
                "未找到 ffmpeg，无法转码播放。请安装 ffmpeg 并加入 PATH，或直接下载文件后用本地播放器观看。",
                503,
            )
        duration = _safe_float(probe.get("duration"))
        count, seg = self._segments_info(duration)
        seg_seconds = float(seg_seconds or seg)
        if seg_no < 0 or seg_no >= count:
            raise AppError("SEGMENT_NOT_FOUND", "请求的转码分片不存在", 404)
        audio_tracks = probe.get("audio_tracks") or []
        if not audio_tracks:
            audio_index = 0
        elif audio_index < 0 or audio_index >= len(audio_tracks):
            raise AppError("AUDIO_TRACK_NOT_FOUND", "所选音轨不存在", 404)

        out_dir = self._cache_dir(task_id, file_index, audio_index)
        out_dir.mkdir(parents=True, exist_ok=True)
        part = out_dir / f"part_{seg_no:06d}.ts"
        out_path = out_dir / f"seg_{seg_no:06d}.ts"
        cache_key = f"{task_id}:{file_index}:{audio_index}:{seg_no}"
        if out_path.is_file() and out_path.stat().st_size > 0:
            try:
                os.utime(out_path, None)
            except OSError:
                pass
            return out_path

        with self._locks_guard:
            lock = self._segment_locks.setdefault(cache_key, threading.Lock())
        with lock:
            if out_path.is_file() and out_path.stat().st_size > 0:
                return out_path
            if not input_path.is_file():
                raise AppError("FILE_NOT_DOWNLOADED", "源文件尚未写入磁盘，无法转码。", 409)

            start = seg_no * seg
            length = min(seg, duration - start)
            ffmpeg = status["ffmpeg_path"]
            cmd: list[str] = [
                ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            ]
            # 仅对非首段做输入 seek：ffmpeg 4.4 对 FLV 等容器传 "-ss 0" 会触发
            # “first frame is no keyframe” 导致丢掉开头数秒；首段直接从 0 解码。
            if start > 0.0005:
                cmd += ["-ss", f"{start:.3f}"]
            cmd += [
                "-probesize", "5000000", "-analyzeduration", "2000000",
                "-i", str(input_path), "-t", f"{length + 0.08:.3f}",
                "-map_metadata", "-1", "-map_chapters", "-1", "-sn", "-dn",
            ]
            has_video = bool(probe.get("video"))
            if has_video:
                cmd += ["-map", "0:v:0"]
            if audio_tracks:
                cmd += ["-map", f"0:a:{audio_index}?"]
            if has_video:
                cmd += [
                    "-vf", "scale=w='trunc(min(854,iw)/2)*2':h=-2:flags=bicubic,format=yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-crf", "28",
                    "-maxrate", "2500k", "-bufsize", "5000k", "-threads", "0",
                    "-force_key_frames", "expr:gte(t,n_forced*2)", "-sc_threshold", "0",
                ]
            else:
                cmd += ["-vn"]
            if audio_tracks:
                cmd += ["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "160k"]
            else:
                cmd += ["-an"]
            if start > 0.0005:
                cmd += ["-output_ts_offset", f"{start:.3f}"]
            cmd += ["-f", "mpegts", str(part)]
            try:
                proc = self._run(cmd, timeout=180)
            except subprocess.TimeoutExpired as exc:
                part.unlink(missing_ok=True)
                self.logger.error("transcode timeout task=%s file=%s seg=%s", task_id, file_index, seg_no)
                raise AppError("TRANSCODE_FAILED", "转码超时，该段视频可能损坏或编码过于复杂。", 500) from exc
            except OSError as exc:
                part.unlink(missing_ok=True)
                raise AppError("FFMPEG_MISSING", f"无法启动 ffmpeg：{exc}", 503) from exc
            if proc.returncode != 0 or not part.is_file() or part.stat().st_size == 0:
                part.unlink(missing_ok=True)
                detail = _clean_error(proc.stderr)
                self.logger.error(
                    "transcode failed task=%s file=%s seg=%s rc=%s detail=%s",
                    task_id, file_index, seg_no, proc.returncode, detail,
                )
                raise AppError(
                    "TRANSCODE_FAILED",
                    "转码失败：源文件可能尚未下载完整、已损坏，或包含 ffmpeg 无法解码的编码。可尝试下载后用本地播放器打开。",
                    500,
                )
            os.replace(part, out_path)
            self._maybe_cleanup()
            return out_path

    # ---------------- 缓存清理 ----------------
    def _maybe_cleanup(self) -> None:
        now = time.time()
        if now - self._last_cleanup < 300:
            return
        if not self._cleanup_lock.acquire(blocking=False):
            return
        try:
            self._last_cleanup = now
            self.cleanup_cache()
        except Exception as exc:  # 清理失败不能影响转码
            self.logger.warning("transcode cache cleanup failed: %s", exc)
        finally:
            self._cleanup_lock.release()

    def cleanup_cache(self, now: float | None = None) -> dict[str, int]:
        root = self.settings.transcode_cache_dir
        root.mkdir(parents=True, exist_ok=True)
        now = now or time.time()
        max_bytes = int(self.settings.transcode_cache_max_gb * (1024 ** 3))
        max_age = float(self.settings.transcode_cache_max_hours) * 3600.0
        entries: list[tuple[float, int, Path]] = []
        total = 0
        removed_files = 0
        removed_bytes = 0

        for path in root.rglob("*"):
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            age = now - stat.st_mtime
            # 超过时间的直接删除；超过 1 小时的残留临时文件也删除
            if age > max_age or (path.name.startswith("part_") and path.suffix == ".ts" and age > 3600):
                try:
                    path.unlink()
                    removed_files += 1
                    removed_bytes += stat.st_size
                except OSError:
                    pass
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
            total += stat.st_size

        if total > max_bytes:
            entries.sort(key=lambda item: item[0])
            for _, size, path in entries:
                if total <= max_bytes:
                    break
                try:
                    path.unlink()
                    total -= size
                    removed_files += 1
                    removed_bytes += size
                except OSError:
                    pass

        # 删除空目录（不删缓存根目录）
        for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if path.is_dir():
                try:
                    path.rmdir()
                except OSError:
                    pass
        return {"removed_files": removed_files, "removed_bytes": removed_bytes, "remaining_bytes": max(0, total)}

    def cache_stats(self) -> dict[str, int]:
        root = self.settings.transcode_cache_dir
        total = 0
        count = 0
        if root.is_dir():
            for path in root.rglob("*"):
                if path.is_file():
                    try:
                        total += path.stat().st_size
                        count += 1
                    except OSError:
                        pass
        return {"files": count, "bytes": total}

    # ---------------- 字幕 ----------------
    def subtitle_to_vtt(self, input_path: Path, ext: str) -> str:
        ext = ext.lower().lstrip(".")
        if ext not in SUBTITLE_EXTS:
            raise AppError("SUBTITLE_UNSUPPORTED", "该字幕格式不受支持", 422)
        if ext not in CONVERTIBLE_SUBTITLE_EXTS:
            raise AppError("SUBTITLE_UNSUPPORTED", f".{ext} 字幕暂不支持在线转换，请下载后使用本地播放器。", 422)
        if not input_path.is_file():
            raise AppError("SUBTITLE_NOT_READY", "字幕文件尚未下载到本地。", 409)
        if input_path.stat().st_size > 20 * 1024 * 1024:
            raise AppError("SUBTITLE_UNSUPPORTED", "字幕文件超过 20MB，拒绝转换。", 422)
        data = input_path.read_bytes()

        if ext == "vtt":
            text = self._decode_subtitle(data)
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            if not text.lstrip("\ufeff \n\t").upper().startswith("WEBVTT"):
                text = "WEBVTT\n\n" + text.lstrip("\ufeff")
            return text

        if ext == "srt":
            return self._srt_to_vtt(self._decode_subtitle(data))

        # ASS / SSA：先统一为 UTF-8 再交给 ffmpeg 的 webvtt 转换器
        status = self.tool_status()
        if not status["ffmpeg_available"]:
            raise AppError("FFMPEG_MISSING", "未找到 ffmpeg，无法把 ASS/SSA 字幕转成 VTT。", 503)
        text = self._decode_subtitle(data)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=f".{ext}", encoding="utf-8", delete=False) as fh:
                fh.write(text)
                tmp_path = Path(fh.name)
            cmd = [
                status["ffmpeg_path"], "-hide_banner", "-nostdin", "-loglevel", "error",
                "-i", str(tmp_path), "-map", "0:s:0", "-c:s", "webvtt", "-f", "webvtt", "pipe:1",
            ]
            proc = self._run(cmd, timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise AppError("SUBTITLE_FAILED", "字幕转换超时。", 422) from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        if proc.returncode != 0 or not proc.stdout.strip():
            detail = _clean_error(proc.stderr)
            self.logger.warning("subtitle convert failed path=%s detail=%s", input_path.name, detail)
            raise AppError("SUBTITLE_FAILED", "字幕转换失败：ASS/SSA 文件可能已损坏或没有字幕事件。", 422)
        result = proc.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        if not result.lstrip("\ufeff \n\t").upper().startswith("WEBVTT"):
            result = "WEBVTT\n\n" + result
        return result

    @staticmethod
    def _decode_subtitle(data: bytes) -> str:
        if data.startswith(b"\xff\xfe"):
            return data[2:].decode("utf-16-le", errors="replace").lstrip("\ufeff")
        if data.startswith(b"\xfe\xff"):
            return data[2:].decode("utf-16-be", errors="replace").lstrip("\ufeff")
        if data.startswith(b"\xef\xbb\xbf"):
            return data[3:].decode("utf-8", errors="replace")
        text = _try_decode(data, "utf-8")
        if text is not None:
            return text
        encoding = _detect_fallback_encoding([data[:8192]])
        return data.decode(encoding, errors="replace")

    @staticmethod
    def _srt_to_vtt(raw: str) -> str:
        text = raw.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
        lines = text.split("\n")
        out: list[str] = ["WEBVTT", ""]
        for i, line in enumerate(lines):
            stripped = line.strip()
            # SRT 的纯数字序号行在 WebVTT 中可省略
            if stripped.isdigit() and i + 1 < len(lines) and "-->" in lines[i + 1]:
                continue
            if "-->" in line:
                line = line.replace(",", ".")
            out.append(line)
        result = "\n".join(out).rstrip() + "\n"
        # 防止存在重复 WEBVTT 头
        return result