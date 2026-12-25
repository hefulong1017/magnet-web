"""libtorrent 2.0 下载引擎：异步元数据、队列调度、播放优先、磁盘保护、持久化与事件推送。"""
from __future__ import annotations

import asyncio
import logging
import os
import queue
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
import uuid
import warnings
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .errors import AppError
from .events import Event, EventBus
from .parser import ParsedSource, default_priorities, make_file_entry, parse_torrent_bytes, sanitize_component, sanitize_rel_path
from .store import TASK_ID_RE, TaskRecord, TaskStore

try:  # libtorrent 是硬依赖，但缺失时服务仍可启动并给出明确中文错误
    import libtorrent as lt  # type: ignore
except Exception:  # pragma: no cover
    lt = None  # type: ignore

MB = 1024 * 1024
GB = 1024 * MB
DHT_BOOTSTRAP = [
    ("router.bittorrent.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("dht.libtorrent.org", 25401),
    ("router.bitcomet.com", 6881),
    ("dht.aelitis.com", 6881),
]
# 磁力链接只带 info-hash（不带 tracker）时，仅靠 DHT 找元数据/找 peer 很慢；自动补一批公共 tracker 并行 announce。
# 列表来源 ngosang/trackerslist（trackers_best / trackers_all_https / trackers_best_ip），并按 UDP/HTTP/HTTPS 混合排序。
EXTRA_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker.qu.ax:6969/announce",
    "udp://tracker.t-rb.org:6969/announce",
    "udp://explodie.org:6969/announce",
    "udp://tracker.theoks.net:6969/announce",
    "udp://tracker.bittor.pw:1337/announce",
    "udp://tracker-udp.gbitt.info:80/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://tracker.dler.org:6969/announce",
    "udp://tracker.ixuexi.click:6969/announce",
    "http://tracker.dler.com:6969/announce",
    "http://tracker2.dler.org:80/announce",
    "https://tracker.aburaya.live:443/announce",
    "https://track3r.site:443/announce",
    "https://t1.hloli.org:443/announce",
    "https://tracker.pmman.tech:443/announce",
    "https://tracker.nekomi.cn:443/announce",
    "https://tracker.gcrenwp.top:443/announce",
    "https://tracker.zhuqiy.com:443/announce",
    "https://tracker.foreverpirates.co:443/announce",
    "https://tr.nyacat.pw:443/announce",
    "https://open.ftorrent.com:443/announce",
    "https://edgev.duckdns.org:443/announce",
    "udp://93.158.213.92:1337/announce",
    "udp://109.201.134.183:80/announce",
    "udp://209.141.59.16:6969/announce",
    "udp://34.66.57.33:80/announce",
    "udp://34.66.57.33:1337/announce",
    "udp://85.17.12.232:6969/announce",
    "udp://65.109.28.17:6969/announce",
    "udp://95.217.80.20:6969/announce",
    "http://211.75.210.221:6969/announce",
]


def merge_trackers(*groups: Any, limit: int = 200) -> list[str]:
    """按顺序合并去重 tracker，最多保留 limit 个。"""
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for item in group or []:
            url = str(item).strip()
            if url and url not in seen:
                seen.add(url)
                merged.append(url)
                if len(merged) >= limit:
                    return merged
    return merged


ACTIVE_STATES = {"metadata", "ready", "downloading", "checking"}
# 公共 .torrent 元数据缓存源：只按 info-hash 查询（不知 hash 就查不到），拿到后仍会本地校验 sha1(info)==info-hash。
# 与 DHT/Tracker/P2P 同时进行，谁先拿到元数据用谁，热门种子可做到 1 秒内识别文件列表。
HTTP_META_CACHE_URLS = [
    "https://itorrents.net/torrent/{hash}.torrent",
    "https://itorrents.org/torrent/{hash}.torrent",
]
HTTP_META_CACHE_TIMEOUT = 6.0
# 起播前必须拿到的文件尾部字节数：多数 MP4（moov 在末尾）/ MKV（Cues）/ AVI（idx1）的索引都放在文件最后
TAIL_INDEX_BYTES = 6 * MB
SUBTITLE_CONVERTIBLE = {"srt", "ass", "ssa", "vtt"}
POLL_INTERVAL = 0.5


def format_bytes(num: float) -> str:
    value = float(max(0, num))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


@dataclass
class Runtime:
    handle: Any
    metadata_seen: bool = False
    metadata_started_at: float | None = None
    queued: bool = False
    file_progress: list[int] = field(default_factory=list)
    file_progress_at: float = 0.0
    last_disk_check: float = 0.0
    last_save_request: float = 0.0
    last_persist: float = 0.0
    last_persisted_progress: float = -1.0
    last_persisted_state: str = ""
    last_sig: Any = None
    metrics: dict[str, Any] = field(default_factory=dict)
    selected_size: int = 0


class TorrentEngine:
    def __init__(self, settings, store: TaskStore, bus: EventBus, logger: logging.Logger | None = None) -> None:
        self.settings = settings
        self.store = store
        self.bus = bus
        self.logger = logger or logging.getLogger("magnet.engine")
        self.lt = lt
        self.session = None
        self.available = lt is not None
        self._lock = threading.RLock()
        self._runtimes: dict[str, Runtime] = {}
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # 会话生命周期
    # ------------------------------------------------------------------
    def _build_session_settings(self) -> dict[str, Any]:
        rate_dl = int(self.settings.download_limit_kb) * 1024
        rate_ul = int(self.settings.upload_limit_kb) * 1024
        enc = {"forced": 0, "enabled": 1, "disabled": 2}[self.settings.encryption_mode]
        alert_mask = int(
            lt.alert.category_t.error_notification
            | lt.alert.category_t.status_notification
            | lt.alert.category_t.storage_notification
            | lt.alert.category_t.tracker_notification
            | lt.alert.category_t.port_mapping_notification
        )
        return {
            "listen_interfaces": f"0.0.0.0:{int(self.settings.bt_port)}",
            "enable_dht": bool(self.settings.dht_enabled),
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
            "enable_outgoing_utp": True,
            "enable_incoming_utp": True,
            "enable_outgoing_tcp": True,
            "enable_incoming_tcp": True,
            "allow_multiple_connections_per_ip": True,
            "download_rate_limit": rate_dl,
            "upload_rate_limit": rate_ul,
            # 获取元数据阶段需要尽快连上大量 peer：放大连接/握手并行度，缩短死节点超时
            "connections_limit": 800,
            "max_peerlist_size": 10000,
            "connection_speed": 100,
            "torrent_connect_boost": 100,
            "peer_connect_timeout": 8,
            "handshake_timeout": 6,
            "announce_to_all_trackers": True,
            "announce_to_all_tiers": True,
            "active_dht_limit": 256,
            "dht_restrict_search_ips": False,
            "active_downloads": -1,
            "active_seeds": -1,
            "active_limit": -1,
            "dht_bootstrap_nodes": ",".join(f"{host}:{port}" for host, port in DHT_BOOTSTRAP),
            "out_enc_policy": enc,
            "in_enc_policy": enc,
            "alert_mask": alert_mask,
            "user_agent": "MagnetWeb/1.0 libtorrent",
            "piece_timeout": 20,
            "request_timeout": 10,
        }

    def start(self) -> None:
        """在后台线程/启动阶段调用；不阻塞 asyncio 事件循环。"""
        if not self.available:
            self.logger.error("libtorrent 未安装或无法导入，磁力/种子任务功能不可用")
            return
        try:
            self.session = lt.session(self._build_session_settings())
            if self.settings.dht_enabled:
                for host, port in DHT_BOOTSTRAP:
                    try:
                        self.session.add_dht_node((host, port))
                    except Exception:
                        pass
        except Exception as exc:
            self.available = False
            self.logger.exception("创建 libtorrent 会话失败：%s", exc)
            return

        with self._lock:
            for task in self.store.all():
                self._restore_task_locked(task)
            self._schedule_locked()
            self.store.save()

        self._stop_event.clear()
        self._monitor_thread = threading.Thread(target=self._monitor_loop, name="torrent-monitor", daemon=True)
        self._monitor_thread.start()
        self.logger.info(
            "libtorrent %s 会话已启动，BT 端口=%s，并发上限=%s，DHT=%s",
            getattr(lt, "__version__", "?"), self.settings.bt_port,
            self.settings.max_concurrent_tasks, self.settings.dht_enabled,
        )

    def stop(self) -> None:
        if not self.available or self.session is None:
            return
        self._stop_event.set()
        thread = self._monitor_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        with self._lock:
            for rt in self._runtimes.values():
                try:
                    if rt.handle.is_valid():
                        rt.handle.pause()
                        self._request_save_resume_locked(rt, force=True)
                except Exception:
                    pass
        # 给 save_resume_data_alert 一点时间到达并落盘
        deadline = time.time() + 2.5
        while time.time() < deadline:
            if not self._process_alerts():
                time.sleep(0.1)
        with self._lock:
            self.store.save()
            try:
                # 会话析构前移除 handle，避免后台线程悬挂
                for rt in list(self._runtimes.values()):
                    try:
                        if rt.handle.is_valid():
                            self.session.remove_torrent(rt.handle)
                    except Exception:
                        pass
                self._runtimes.clear()
            except Exception:
                pass
        self.session = None
        self.logger.info("libtorrent 会话已停止")

    def _restore_task_locked(self, task: TaskRecord) -> None:
        try:
            pause = task.desired == "paused"
            handle = self._add_handle_locked(task)
            rt = Runtime(handle=handle)
            try:
                rt.metadata_seen = bool(handle.status().has_metadata)
            except Exception:
                rt.metadata_seen = False
            if not rt.metadata_seen and handle.torrent_file() is not None:
                rt.metadata_seen = True
            self._runtimes[task.id] = rt
            rt.selected_size = sum(int(f.get("size", 0)) for f in task.files if int(f.get("priority", 0)) > 0)
            if pause:
                rt.queued = False
                rt.metadata_started_at = None
                task.state = "paused"
            else:
                rt.queued = True
                task.state = "queued"
                task.error = ""
            self.logger.info("已恢复任务 %s（%s，%s 文件）", task.id, task.name, len(task.files))
        except Exception as exc:
            task.state = "error"
            task.error = f"恢复任务失败：{exc}"
            task.desired = "paused"
            self.logger.exception("恢复任务 %s 失败：%s", task.id, exc)

    def _add_handle_locked(self, task: TaskRecord):
        task_dir = self.store.task_download_dir(task.id)
        task_dir.mkdir(parents=True, exist_ok=True)
        torrent_path = self.store.session_file(task.id, ".torrent")
        resume_path = self.store.session_file(task.id, ".fastresume")
        atp = None

        if resume_path.is_file():
            try:
                atp = lt.read_resume_data(resume_path.read_bytes())
                if atp.ti is None and torrent_path.is_file():
                    atp.ti = lt.torrent_info(str(torrent_path))
                if atp.ti is None:
                    atp = None
                else:
                    self.logger.info("任务 %s 使用 fastresume 恢复", task.id)
            except Exception as exc:
                self.logger.warning("任务 %s fastresume 无效，回退重新校验：%s", task.id, exc)
                atp = None

        if atp is None:
            if torrent_path.is_file():
                atp = lt.add_torrent_params()
                atp.ti = lt.torrent_info(str(torrent_path))
            elif task.kind == "magnet" and task.source.lower().startswith("magnet:?"):
                atp = lt.parse_magnet_uri(task.source)
            else:
                raise RuntimeError("缺少种子元数据与磁力链接，无法恢复")

        atp.save_path = str(task_dir)
        flags = int(atp.flags)
        flags |= int(lt.torrent_flags.paused)  # 新加入的 handle 先暂停，由队列调度统一恢复
        atp.flags = flags
        if atp.ti is not None:
            num = int(atp.ti.num_files())
            if len(task.files) == num and num > 0:
                atp.file_priorities = [max(0, min(7, int(f.get("priority", 0)))) for f in task.files]
        # 无论磁力/种子/fastresume 恢复，统一补公共 tracker：加速获取元数据与发现 peer
        try:
            original_trackers = list(getattr(atp, "trackers", None) or [])
            merged = merge_trackers(task.trackers, original_trackers, EXTRA_TRACKERS)
            atp.trackers = merged
            if merged != list(task.trackers):
                task.trackers = merged
        except Exception as exc:  # 兼容不同 libtorrent 版本，失败不影响加入任务
            self.logger.debug("合并公共 tracker 失败（忽略）：%s", exc)
        return self.session.add_torrent(atp)

    # ------------------------------------------------------------------
    # 事件与序列化辅助
    # ------------------------------------------------------------------
    def _emit(self, event_type: str, task_id: str | None, data: dict[str, Any]) -> None:
        self.bus.publish(Event(event_type, task_id, data))

    @staticmethod
    def _empty_metrics() -> dict[str, Any]:
        return {
            "selected_size": 0,
            "download_speed": 0,
            "upload_speed": 0,
            "eta": None,
            "num_peers": 0,
            "num_seeds": 0,
            "num_connections": 0,
            "has_metadata": False,
            "is_finished": False,
            "is_seeding": False,
            "disk_free": None,
        }

    def _summary_locked(self, task: TaskRecord) -> dict[str, Any]:
        rt = self._runtimes.get(task.id)
        metrics = dict(rt.metrics) if rt and rt.metrics else self._empty_metrics()
        selected_size = metrics.get("selected_size")
        if selected_size is None:
            selected_size = sum(int(f.get("size", 0)) for f in task.files if int(f.get("priority", 0)) > 0)
        selected_files = sum(1 for f in task.files if int(f.get("priority", 0)) > 0)
        return {
            "id": task.id,
            "kind": task.kind,
            "name": task.name,
            "info_hash": task.info_hash,
            "v1_hash": task.v1_hash,
            "v2_hash": task.v2_hash,
            "total_size": int(task.total_size),
            "num_files": int(task.num_files or len(task.files)),
            "selected_files": selected_files,
            "selected_size": int(selected_size),
            "trackers": list(task.trackers),
            "web_seeds": list(task.web_seeds),
            "state": task.state,
            "desired": task.desired,
            "error": task.error,
            "progress": float(task.progress),
            "downloaded": int(task.downloaded),
            "uploaded": int(task.uploaded),
            "download_speed": int(metrics.get("download_speed", 0)),
            "upload_speed": int(metrics.get("upload_speed", 0)),
            "eta": metrics.get("eta"),
            "num_peers": int(metrics.get("num_peers", 0)),
            "num_seeds": int(metrics.get("num_seeds", 0)),
            "num_connections": int(metrics.get("num_connections", 0)),
            "has_metadata": bool(task.files) or bool(metrics.get("has_metadata", False)),
            "is_finished": bool(metrics.get("is_finished", task.state in {"seeding", "completed"})),
            "is_seeding": bool(metrics.get("is_seeding", task.state == "seeding")),
            "disk_free": metrics.get("disk_free"),
            "created_at": task.created_at,
            "updated_at": task.updated_at,
        }

    def _publish_task_locked(self, task: TaskRecord) -> None:
        self._emit("task_update", task.id, self._summary_locked(task))

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            tasks = sorted(self.store.all(), key=lambda t: t.created_at, reverse=True)
            return [self._summary_locked(t) for t in tasks]

    def get_summary(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            return self._summary_locked(self.store.get(task_id))

    def _file_downloaded_locked(self, task: TaskRecord, rt: Runtime | None, index: int) -> int:
        item = task.files[index]
        size = int(item.get("size", 0))
        if size <= 0:
            return 0
        if task.state in {"seeding", "completed"} and task.progress >= 0.999999:
            return size
        if rt and index < len(rt.file_progress):
            return max(0, min(size, int(rt.file_progress[index])))
        return 0

    def get_detail(self, task_id: str, file_offset: int = 0, file_limit: int = 100) -> dict[str, Any]:
        with self._lock:
            task = self.store.get(task_id)
            rt = self._runtimes.get(task_id)
            data = self._summary_locked(task)
            total_files = len(task.files)
            offset = max(0, int(file_offset))
            limit = max(1, min(500, int(file_limit)))
            end = min(total_files, offset + limit)
            files = []
            for index in range(offset, end):
                downloaded = self._file_downloaded_locked(task, rt, index)
                files.append(task.public_file(index, downloaded))
            media = {str(i): task.media[str(i)] for i in range(offset, end) if str(i) in task.media}
            data.update({
                "files": files,
                "files_total": total_files,
                "files_offset": offset,
                "files_limit": limit,
                "media": media,
            })
            return data

    # ------------------------------------------------------------------
    # 新增任务
    # ------------------------------------------------------------------
    def _check_free_space(self, needed: int, reserve_extra: int = 0) -> int:
        free = shutil.disk_usage(self.settings.download_dir).free
        reserve = int(self.settings.disk_reserve_mb) * MB + reserve_extra
        if needed + reserve > free:
            raise AppError(
                "DISK_FULL",
                f"磁盘空间不足：本次需要约 {format_bytes(needed)}，保留空间 {format_bytes(reserve)}，"
                f"当前可用 {format_bytes(free)}。请清理磁盘或调整选择后再试。",
                507,
            )
        return free

    def add_from_parsed(self, parsed: ParsedSource, raw_torrent: bytes | None = None) -> dict[str, Any]:
        if not self.available or self.session is None:
            raise AppError(
                "LIBTORRENT_MISSING",
                "libtorrent 未安装或会话不可用。请先执行 pip install -r requirements.txt，然后重启服务。",
                503,
            )
        with self._lock:
            # 去重：v1/v2 任一 hash 命中既有任务都拒绝
            existing = self.store.find_by_hash(parsed.info_hash) or self.store.find_by_hash(parsed.v1_hash)
            if existing is None and parsed.v2_hash:
                for item in self.store.all():
                    if item.v2_hash and item.v2_hash == parsed.v2_hash:
                        existing = item
                        break
            if existing is not None:
                raise AppError("DUPLICATE_TASK", f"该磁力/种子已存在（任务：{existing.name}）", 409)

            if parsed.kind == "torrent":
                priorities = default_priorities(parsed.files, parsed.select_only)
                selected_size = sum(int(f["size"]) for f, p in zip(parsed.files, priorities) if p > 0)
                self._check_free_space(selected_size)
            else:
                self._check_free_space(100 * MB)

            task_id = uuid.uuid4().hex[:16]
            while self.store.get_optional(task_id) is not None:
                task_id = uuid.uuid4().hex[:16]
            task_dir = self.store.task_download_dir(task_id)
            task_dir.mkdir(parents=True, exist_ok=True)

            try:
                if parsed.kind == "torrent":
                    if not raw_torrent:
                        raise AppError("INVALID_TORRENT", "缺少 .torrent 原始数据")
                    _atomic_write(self.store.session_file(task_id, ".torrent"), raw_torrent)
                task = self.store.create_from_parsed(task_id, parsed)
                handle = self._add_handle_locked(task)
                rt = Runtime(handle=handle, queued=True, metadata_seen=(parsed.kind == "torrent"))
                try:
                    rt.metadata_seen = bool(handle.status().has_metadata) or handle.torrent_file() is not None
                except Exception:
                    pass
                rt.selected_size = sum(int(f.get("size", 0)) for f in task.files if int(f.get("priority", 0)) > 0)
                self._runtimes[task_id] = rt
                task.state = "queued"
                task.desired = "running"
                task.error = ""
                self._schedule_locked()
                self.store.save()
            except AppError:
                self._cleanup_failed_add_locked(task_id)
                raise
            except Exception as exc:
                self._cleanup_failed_add_locked(task_id)
                self.logger.exception("添加任务失败：%s", exc)
                raise AppError("TORRENT_ADD_FAILED", f"加入下载会话失败：{exc}", 400) from exc

            self._publish_task_locked(task)
            self.logger.info("新增任务 %s：%s（%s）", task.id, task.name, task.kind)
            summary = self._summary_locked(task)

        # 磁力任务：P2P（DHT/Tracker）继续跑的同时，并行向公共 .torrent 缓存源按 info-hash 查询，谁先到用谁
        if parsed.kind == "magnet" and getattr(parsed, "v1_hash", ""):
            self._start_http_metadata_lookup(task_id, parsed.v1_hash)
        return summary

    # ------------------------------------------------------------------
    # HTTP 元数据缓存加速（与 P2P 并行）
    # ------------------------------------------------------------------
    def _meta_cache_path(self, v1_hash: str) -> Path:
        safe = re.sub(r"[^0-9a-f]", "", v1_hash.lower())
        return self.settings.data_dir / "meta_cache" / f"{safe}.torrent"

    def _start_http_metadata_lookup(self, task_id: str, v1_hash: str) -> None:
        if not v1_hash:
            return
        try:
            thread = threading.Thread(
                target=self._http_metadata_lookup,
                args=(task_id, v1_hash),
                name=f"meta-http-{task_id[:6]}",
                daemon=True,
            )
            thread.start()
        except Exception as exc:
            self.logger.debug("启动 HTTP 元数据查询线程失败（忽略）：%s", exc)

    def _http_metadata_lookup(self, task_id: str, v1_hash: str) -> None:
        v1_hash = v1_hash.lower()
        cache_path = self._meta_cache_path(v1_hash)
        try:
            if cache_path.is_file():
                cached = cache_path.read_bytes()
                if cached and self._apply_external_metadata(task_id, v1_hash, cached):
                    return
        except Exception:
            pass
        results: "queue.Queue[bytes]" = queue.Queue()

        def worker(url: str) -> None:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "MagnetWeb/1.0"})
                with urllib.request.urlopen(req, timeout=HTTP_META_CACHE_TIMEOUT) as resp:
                    if getattr(resp, "status", 200) == 200:
                        data = resp.read(16 * 1024 * 1024)
                        if data:
                            results.put(data)
            except Exception as exc:
                self.logger.debug("HTTP 元数据源 %s 未命中：%s", url, exc)

        for template in HTTP_META_CACHE_URLS:
            url = template.format(hash=v1_hash.upper())
            threading.Thread(target=worker, args=(url,), name="meta-http-get", daemon=True).start()

        deadline = time.time() + HTTP_META_CACHE_TIMEOUT + 0.5
        while time.time() < deadline and not self._stop_event.is_set():
            try:
                data = results.get(timeout=0.2)
            except queue.Empty:
                continue
            if self._apply_external_metadata(task_id, v1_hash, data):
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write(cache_path, data)
                except Exception as exc:
                    self.logger.debug("写入本地元数据缓存失败（忽略）：%s", exc)
                return

    def _apply_external_metadata(self, task_id: str, v1_hash: str, data: bytes) -> bool:
        """把 HTTP 缓存源拿到的 .torrent 注入到还在等元数据的磁力任务里。"""
        if not self.available or self.session is None or lt is None:
            return False
        try:
            parsed = parse_torrent_bytes(data, "metadata.torrent")
        except Exception as exc:
            self.logger.debug("HTTP 元数据不是合法种子（忽略）：%s", exc)
            return False
        if not parsed.v1_hash or parsed.v1_hash.lower() != v1_hash.lower():
            self.logger.warning("HTTP 元数据校验失败：info-hash 不匹配，已丢弃")
            return False
        with self._lock:
            task = self.store.get_optional(task_id)
            rt = self._runtimes.get(task_id)
            if task is None or rt is None or rt.metadata_seen:
                return False
            if task.desired != "running" or rt.queued or task.state != "metadata":
                return False
            try:
                if not rt.handle.is_valid() or rt.handle.status().has_metadata:
                    return False
            except Exception:
                return False
            torrent_path = self.store.session_file(task_id, ".torrent")
            try:
                _atomic_write(torrent_path, data)
                ti = lt.torrent_info(str(torrent_path))
                if str(ti.info_hash()).lower() != v1_hash.lower():
                    return False
                atp = lt.add_torrent_params()
                atp.ti = ti
                atp.save_path = str(self.store.task_download_dir(task_id))
                try:
                    atp.trackers = merge_trackers(task.trackers, EXTRA_TRACKERS)
                except Exception:
                    pass
                old_handle = rt.handle
                try:
                    self.session.remove_torrent(old_handle)
                except Exception:
                    pass
                new_handle = self.session.add_torrent(atp)
                rt.handle = new_handle
                rt.metadata_seen = False
                rt.metadata_started_at = None
                rt.last_sig = None
                rt.file_progress = []
                self.logger.info("任务 %s 通过 HTTP 元数据缓存秒取成功：%s（%s 个文件）", task_id, parsed.name, len(parsed.files))
                # 立即按正常流程落地文件列表并推送 metadata_ready，不等下一个 0.5 秒轮询
                try:
                    if new_handle.torrent_file() is not None:
                        self._on_metadata_locked(task, rt)
                        self._publish_task_locked(task)
                except Exception as exc:
                    self.logger.debug("HTTP 元数据落地延后到轮询处理：%s", exc)
                return True
            except Exception as exc:
                self.logger.warning("注入 HTTP 元数据失败（回退 P2P 继续获取）：%s", exc)
                try:
                    if not rt.handle.is_valid():
                        rt.handle = self._add_handle_locked(task)
                except Exception:
                    pass
                return False

    def _cleanup_failed_add_locked(self, task_id: str) -> None:
        rt = self._runtimes.pop(task_id, None)
        if rt is not None:
            try:
                if rt.handle.is_valid():
                    self.session.remove_torrent(rt.handle)
            except Exception:
                pass
        self.store.delete(task_id)
        try:
            self.store.delete_state_files(task_id)
            self.store.delete_download_dir(task_id)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 队列调度
    # ------------------------------------------------------------------
    def _schedule_locked(self) -> bool:
        if self.session is None:
            return False
        changed = False
        limit = int(self.settings.max_concurrent_tasks)
        active: list[tuple[TaskRecord, Runtime]] = []
        queued: list[tuple[TaskRecord, Runtime]] = []
        for task in self.store.all():
            rt = self._runtimes.get(task.id)
            if rt is None:
                continue
            if task.desired != "running":
                continue
            if task.state == "error":
                continue
            if task.state in ACTIVE_STATES and not rt.queued:
                active.append((task, rt))
            elif task.state == "queued" or rt.queued:
                queued.append((task, rt))

        # 并发上限调小：把超出的任务重新排队（优先保留较早的）
        active.sort(key=lambda pair: pair[0].created_at)
        while len(active) > limit:
            task, rt = active.pop()
            try:
                rt.handle.pause()
            except Exception:
                pass
            rt.queued = True
            rt.metadata_started_at = None
            if task.state != "queued":
                task.state = "queued"
                changed = True

        slots = max(0, limit - len(active))
        queued.sort(key=lambda pair: pair[0].created_at)
        now = time.time()
        for task, rt in queued[:slots]:
            if not rt.handle.is_valid():
                continue
            try:
                rt.handle.resume()
            except Exception as exc:
                self.logger.warning("恢复任务 %s 失败：%s", task.id, exc)
                continue
            rt.queued = False
            task.error = ""
            if rt.metadata_seen:
                rt.metadata_started_at = None
                task.state = "ready"
            else:
                rt.metadata_started_at = now
                task.state = "metadata"
            changed = True
        return changed

    # ------------------------------------------------------------------
    # 操作：暂停 / 继续 / 删除 / 优先级
    # ------------------------------------------------------------------
    def action(self, task_id: str, action: str, file_indices: list[int] | None = None,
               delete_files: bool = False) -> dict[str, Any]:
        action = (action or "").lower().strip()
        if action not in {"start", "pause", "resume", "remove"}:
            raise AppError("INVALID_ACTION", "action 只能是 start / pause / resume / remove", 400)
        with self._lock:
            task = self.store.get(task_id)
            if action == "remove":
                return self._remove_locked(task, delete_files)

            rt = self._runtimes.get(task_id)
            indices: list[int] | None = None
            if file_indices is not None:
                if not isinstance(file_indices, list) or len(file_indices) > 50000:
                    raise AppError("INVALID_FILE_INDICES", "file_indices 必须是文件索引数组", 400)
                indices = []
                for raw in file_indices:
                    if isinstance(raw, bool) or not isinstance(raw, int):
                        raise AppError("INVALID_FILE_INDICES", "文件索引必须是整数", 400)
                    if raw < 0 or raw >= len(task.files):
                        raise AppError("FILE_NOT_FOUND", f"文件索引 {raw} 不存在", 404)
                    indices.append(raw)

            if indices is not None and action in {"pause", "start", "resume"}:
                if rt is None:
                    raise AppError("TASK_NOT_IN_SESSION", "任务当前不在下载会话中", 409)
                for idx in indices:
                    item = task.files[idx]
                    if action == "pause":
                        new_priority = 0
                    else:
                        new_priority = int(item.get("priority", 0)) or 4
                    self._apply_file_priority_locked(task, rt, idx, new_priority)
                self.store.save(task)
                self._publish_task_locked(task)

            if action == "pause" and not indices:
                self._pause_task_locked(task, rt)
                self._schedule_locked()
                self.store.save(task)
                self._publish_task_locked(task)
                return self._summary_locked(task)

            if action in {"start", "resume"}:
                if rt is None:
                    raise AppError("TASK_NOT_IN_SESSION", "任务当前不在下载会话中", 409)
                was_paused = task.desired != "running" or task.state in {"paused", "error", "queued"}
                task.desired = "running"
                task.error = ""
                if not rt.metadata_seen:
                    rt.metadata_started_at = None
                if was_paused:
                    task.state = "queued"
                    rt.queued = True
                    rt.metadata_started_at = None
                    try:
                        rt.handle.pause()
                    except Exception:
                        pass
                    self._schedule_locked()
                self.store.save(task)
                self._publish_task_locked(task)
                return self._summary_locked(task)

            # action == pause 且 file_indices == []：按文件列表为空时不暂停整个任务，仅保存
            self.store.save(task)
            return self._summary_locked(task)

    def _pause_task_locked(self, task: TaskRecord, rt: Runtime | None) -> None:
        task.desired = "paused"
        task.state = "paused"
        task.error = ""
        if rt is not None:
            rt.queued = False
            rt.metadata_started_at = None
            try:
                rt.handle.pause()
            except Exception:
                pass
            self._request_save_resume_locked(rt, force=True)
            metrics = dict(rt.metrics or self._empty_metrics())
            metrics.update({"download_speed": 0, "upload_speed": 0, "eta": None})
            rt.metrics = metrics

    def _remove_locked(self, task: TaskRecord, delete_files: bool) -> dict[str, Any]:
        rt = self._runtimes.pop(task.id, None)
        if rt is not None:
            try:
                if rt.handle.is_valid():
                    self.session.remove_torrent(rt.handle)
            except Exception as exc:
                self.logger.warning("移除 handle 失败 task=%s err=%s", task.id, exc)
        self.store.delete(task.id)
        try:
            self.store.delete_state_files(task.id)
        except Exception as exc:
            self.logger.warning("删除任务状态文件失败 task=%s err=%s", task.id, exc)
        if delete_files:
            try:
                self.store.delete_download_dir(task.id)
            except Exception as exc:
                self.logger.exception("删除任务文件失败 task=%s err=%s", task.id, exc)
                raise AppError("DELETE_FILES_FAILED", f"任务已移除，但删除本地文件失败：{exc}", 500) from exc
        self._schedule_locked()
        self._emit("task_removed", task.id, {"id": task.id, "files_deleted": bool(delete_files)})
        self.logger.info("删除任务 %s（删除文件=%s）", task.id, delete_files)
        return {"id": task.id, "removed": True, "files_deleted": bool(delete_files)}

    def _apply_file_priority_locked(self, task: TaskRecord, rt: Runtime | None, index: int, priority: int) -> None:
        item = task.files[index]
        old = int(item.get("priority", 0))
        new = max(0, min(7, int(priority)))
        if old == new:
            return
        if new > 0 and old == 0:
            size = int(item.get("size", 0))
            free = shutil.disk_usage(self.settings.download_dir).free
            reserve = int(self.settings.disk_reserve_mb) * MB
            if size + reserve > free:
                raise AppError(
                    "DISK_FULL",
                    f"磁盘空间不足：选择“{item.get('path', '')}”需要 {format_bytes(size)}，"
                    f"当前可用 {format_bytes(free)}（需保留 {format_bytes(reserve)}）。",
                    507,
                )
        item["priority"] = new
        item["selected"] = new > 0
        if rt is not None and rt.metadata_seen:
            try:
                rt.handle.file_priority(index, new)
            except Exception as exc:
                # 回滚内存状态，避免与 libtorrent 不一致
                item["priority"] = old
                item["selected"] = old > 0
                raise AppError("PRIORITY_FAILED", f"设置文件优先级失败：{exc}", 500) from exc
        if rt is not None:
            rt.selected_size = sum(int(f.get("size", 0)) for f in task.files if int(f.get("priority", 0)) > 0)
            if rt.metrics:
                rt.metrics["selected_size"] = rt.selected_size

    def set_file_priority(self, task_id: str, index: int, priority: int) -> dict[str, Any]:
        if isinstance(priority, bool) or not isinstance(priority, int) or not (0 <= priority <= 7):
            raise AppError("INVALID_PRIORITY", "priority 必须是 0~7 的整数（0 表示不下载，7 最高）", 400)
        with self._lock:
            task = self.store.get(task_id)
            if index < 0 or index >= len(task.files):
                raise AppError("FILE_NOT_FOUND", "文件不存在", 404)
            rt = self._runtimes.get(task_id)
            if rt is None or not rt.metadata_seen:
                raise AppError("METADATA_NOT_READY", "文件列表尚未就绪，请等待元数据获取完成", 409)
            self._apply_file_priority_locked(task, rt, index, priority)
            self.store.save(task)
            self._publish_task_locked(task)
            return {
                "task_id": task_id,
                "file": task.public_file(index, self._file_downloaded_locked(task, rt, index)),
            }

    def set_selection(self, task_id: str, mode: str, indices: list[int] | None = None) -> dict[str, Any]:
        """批量选择文件：clear / video / playable / audio / all / select / deselect。"""
        mode = (mode or "").strip().lower()
        if mode not in {"clear", "video", "playable", "audio", "all", "select", "deselect"}:
            raise AppError("INVALID_SELECTION_MODE", "不支持的批量选择方式", 400)
        with self._lock:
            task = self.store.get(task_id)
            rt = self._runtimes.get(task_id)
            if rt is None or not rt.metadata_seen:
                raise AppError("METADATA_NOT_READY", "文件列表尚未就绪，请等待元数据获取完成", 409)
            count = len(task.files)
            targets: dict[int, int] = {}
            if mode in {"clear", "video", "playable", "audio", "all"}:
                for i, item in enumerate(task.files):
                    kind = item.get("kind")
                    if mode == "clear":
                        p = 0
                    elif mode == "all":
                        p = 4 if int(item.get("size", 0)) > 0 else 0
                    elif mode == "video":
                        p = 4 if kind == "video" and int(item.get("size", 0)) > 0 else (1 if kind == "subtitle" else 0)
                    elif mode == "playable":
                        p = 4 if kind in {"video", "audio"} and int(item.get("size", 0)) > 0 else 0
                    else:  # audio
                        p = 4 if kind == "audio" and int(item.get("size", 0)) > 0 else 0
                    targets[i] = p
            else:
                if not isinstance(indices, list) or len(indices) > 50000:
                    raise AppError("INVALID_FILE_INDICES", "indices 必须是文件索引数组", 400)
                for raw in indices:
                    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0 or raw >= count:
                        raise AppError("FILE_NOT_FOUND", f"文件索引 {raw} 不存在", 404)
                    old = int(task.files[raw].get("priority", 0))
                    if mode == "select":
                        targets[raw] = old if old > 0 else 4
                    else:
                        targets[raw] = 0

            delta = 0
            for i, new_p in targets.items():
                old_p = int(task.files[i].get("priority", 0))
                if old_p == 0 and new_p > 0:
                    delta += int(task.files[i].get("size", 0))
                elif old_p > 0 and new_p == 0:
                    delta -= int(task.files[i].get("size", 0))
            if delta > 0:
                free = shutil.disk_usage(self.settings.download_dir).free
                reserve = int(self.settings.disk_reserve_mb) * MB
                if delta + reserve > free:
                    raise AppError(
                        "DISK_FULL",
                        f"磁盘空间不足：此次选择还需约 {format_bytes(delta)}，当前可用 {format_bytes(free)}"
                        f"（需保留 {format_bytes(reserve)}）。请减少选择或清理磁盘。",
                        507,
                    )
            changed = 0
            for i, new_p in targets.items():
                item = task.files[i]
                if int(item.get("priority", 0)) == new_p:
                    continue
                try:
                    rt.handle.file_priority(i, new_p)
                except Exception as exc:
                    raise AppError("PRIORITY_FAILED", f"设置文件优先级失败：{exc}", 500) from exc
                item["priority"] = new_p
                item["selected"] = new_p > 0
                changed += 1
            rt.selected_size = sum(int(f.get("size", 0)) for f in task.files if int(f.get("priority", 0)) > 0)
            if rt.metrics:
                rt.metrics["selected_size"] = rt.selected_size
            self.store.save(task)
            self._publish_task_locked(task)
            return {"task_id": task_id, "changed": changed, "task": self._summary_locked(task)}

    # ------------------------------------------------------------------
    # 播放准备与可用字节检查
    # ------------------------------------------------------------------
    def _prepare_subtitles_locked(self, task: TaskRecord, rt: Runtime, video_index: int) -> None:
        try:
            video_stem = PurePosixPath(task.files[video_index]["path"]).stem.lower()
            parent = str(PurePosixPath(task.files[video_index]["path"]).parent)
            subtitle_indices = []
            for i, item in enumerate(task.files):
                if item.get("kind") != "subtitle":
                    continue
                ext = PurePosixPath(item["path"]).suffix.lower().lstrip(".")
                if ext not in SUBTITLE_CONVERTIBLE:
                    continue
                if str(PurePosixPath(item["path"]).parent) == parent:
                    stem = PurePosixPath(item["path"]).stem.lower()
                    if stem == video_stem or stem.startswith(video_stem + ".") or stem.startswith(video_stem + "-") or stem.startswith(video_stem + "_"):
                        subtitle_indices.append(i)
            if not subtitle_indices:
                # 整个任务只有一个视频且字幕很少时，自动带上全部同目录字幕
                video_count = sum(1 for f in task.files if f.get("kind") == "video")
                if video_count == 1:
                    subtitle_indices = [
                        i for i, item in enumerate(task.files)
                        if item.get("kind") == "subtitle" and str(PurePosixPath(item["path"]).parent) == parent
                        and PurePosixPath(item["path"]).suffix.lower().lstrip(".") in SUBTITLE_CONVERTIBLE
                    ][:12]
            for i in subtitle_indices[:12]:
                item = task.files[i]
                if int(item.get("priority", 0)) == 0:
                    size = int(item.get("size", 0))
                    free = shutil.disk_usage(self.settings.download_dir).free
                    if size + int(self.settings.disk_reserve_mb) * MB < free:
                        self._apply_file_priority_locked(task, rt, i, 1)
        except Exception as exc:
            self.logger.debug("自动选择匹配字幕失败：%s", exc)

    def _boost_pieces_locked(self, task: TaskRecord, rt: Runtime, index: int, byte_offset: int = 0) -> None:
        handle = rt.handle
        ti = handle.torrent_file()
        if ti is None:
            return
        item = task.files[index]
        size = int(item.get("size", 0))
        piece_len = int(ti.piece_length())
        if size <= 0 or piece_len <= 0:
            return
        base = int(ti.files().file_offset(index))
        target_bytes = int(min(size, max(5 * MB, int(size * 0.03)), 10 * MB))
        start_byte = max(0, min(size - 1, int(byte_offset)))
        first_piece = (base + start_byte) // piece_len
        last_piece = (base + min(size, start_byte + target_bytes) - 1) // piece_len
        piece_count = min(256, last_piece - first_piece + 1)
        # 尾部索引区（moov / Cues / idx1）通常在文件末尾，没有它 ffprobe / ffmpeg 无法定位，
        # 会一直等到整部下载完才能起播。
        tail_first = tail_last = None
        try:
            tail_bytes = int(min(size, TAIL_INDEX_BYTES))
            if tail_bytes > 0:
                tail_first = (base + max(0, size - tail_bytes)) // piece_len
                tail_last = (base + size - 1) // piece_len
        except Exception:
            tail_first = tail_last = None

        # 关键：仅靠 set_piece_deadline 在真实 swarm 里并不可靠，这里改用「分片优先级整形」——
        # 先把该文件所有分片降到 1，再把开头与尾部优先区间提到 7，libtorrent 会严格先下 7。
        try:
            total_pieces = int(ti.num_pieces())
            file_first = base // piece_len
            file_last = (base + size - 1) // piece_len
            if 0 < file_last - file_first + 1 <= 50000:
                for p in range(file_first, file_last + 1):
                    if handle.piece_priority(p) != 1:
                        handle.piece_priority(p, 1)
                for p in range(first_piece, first_piece + piece_count):
                    handle.piece_priority(p, 7)
                if tail_first is not None and tail_last is not None:
                    for p in range(tail_first, min(tail_last, tail_first + 511) + 1):
                        handle.piece_priority(p, 7)
        except Exception:
            pass

        # 顺序下载：尾部索引已到手时开启，保证后续播放平滑；否则先关掉，避免尾部被排在最后。
        try:
            tail_done = True
            if tail_first is not None and tail_last is not None:
                tail_done = all(handle.have_piece(p) for p in range(tail_first, tail_last + 1))
            if tail_done:
                handle.set_flags(lt.torrent_flags.sequential_download)
            else:
                handle.unset_flags(lt.torrent_flags.sequential_download)
        except Exception:
            pass
        for n in range(piece_count):
            piece = first_piece + n
            try:
                handle.set_piece_deadline(
                    piece, 100 + n * 100, lt.deadline_flags_t.alert_when_available
                )
            except Exception:
                break
        try:
            if tail_first is not None and tail_last is not None:
                count_tail = min(512, tail_last - tail_first + 1)
                for n in range(count_tail):
                    piece = tail_first + n
                    try:
                        handle.set_piece_deadline(
                            piece, 300 + n * 100, lt.deadline_flags_t.alert_when_available
                        )
                    except Exception:
                        break
        except Exception:
            pass

    def prepare_playback(self, task_id: str, index: int, byte_offset: int = 0) -> dict[str, Any]:
        """点播放/拖动时调用：自动继续任务、把文件提到最高优先级、顺序下载并给开头分片设 deadline。"""
        with self._lock:
            task = self.store.get(task_id)
            if index < 0 or index >= len(task.files):
                raise AppError("FILE_NOT_FOUND", "文件不存在", 404)
            item = task.files[index]
            if not item.get("playable"):
                raise AppError("NOT_PLAYABLE", "该文件不是可播放的音视频格式，请直接下载。", 400)
            rt = self._runtimes.get(task_id)
            if rt is None or not rt.metadata_seen:
                raise AppError("METADATA_NOT_READY", "文件列表尚未就绪，请等待元数据获取完成", 409)

            changed = False
            if int(item.get("priority", 0)) != 7:
                self._apply_file_priority_locked(task, rt, index, 7)
                changed = True
            if item.get("kind") == "video":
                before = sum(1 for f in task.files if int(f.get("priority", 0)) > 0)
                self._prepare_subtitles_locked(task, rt, index)
                after = sum(1 for f in task.files if int(f.get("priority", 0)) > 0)
                changed = changed or before != after

            # 暂停/出错的任务在用户点播放时自动恢复（磁盘不足会由后续检查再次拦住）
            if task.desired != "running" or task.state in {"paused", "error", "queued"}:
                task.desired = "running"
                task.error = ""
                if not rt.metadata_seen:
                    rt.metadata_started_at = None
                task.state = "queued"
                rt.queued = True
                rt.metadata_started_at = None
                try:
                    rt.handle.pause()
                except Exception:
                    pass
                changed = True
            self._schedule_locked()
            self._boost_pieces_locked(task, rt, index, byte_offset)
            if changed:
                self.store.save(task)
                self._publish_task_locked(task)
            return self._summary_locked(task)

    def prepare_download(self, task_id: str, index: int) -> dict[str, Any]:
        """下载前调用：若文件未选中则选中；若任务暂停/排队则恢复下载。"""
        with self._lock:
            task = self.store.get(task_id)
            if index < 0 or index >= len(task.files):
                raise AppError("FILE_NOT_FOUND", "文件不存在", 404)
            rt = self._runtimes.get(task_id)
            if rt is None or not rt.metadata_seen:
                raise AppError("METADATA_NOT_READY", "文件列表尚未就绪，请等待元数据获取完成", 409)
            changed = False
            if int(task.files[index].get("priority", 0)) == 0:
                self._apply_file_priority_locked(task, rt, index, 4)
                changed = True
            if task.desired != "running" or task.state in {"paused", "error", "queued"}:
                task.desired = "running"
                task.error = ""
                task.state = "queued"
                rt.queued = True
                rt.metadata_started_at = None
                try:
                    rt.handle.pause()
                except Exception:
                    pass
                changed = True
            self._schedule_locked()
            if changed:
                self.store.save(task)
                self._publish_task_locked(task)
            return self._summary_locked(task)

    def is_file_complete(self, task_id: str, index: int) -> bool:
        with self._lock:
            task = self.store.get_optional(task_id)
            if task is None or index < 0 or index >= len(task.files):
                return False
            rt = self._runtimes.get(task_id)
            size = int(task.files[index].get("size", 0))
            if size == 0:
                return True
            if task.state in {"seeding", "completed"} and task.progress >= 0.999999:
                return True
            if rt is None:
                return False
            try:
                fp = rt.handle.file_progress()
                if index < len(fp):
                    rt.file_progress = [int(x) for x in fp]
                    return int(rt.file_progress[index]) >= size
            except Exception:
                pass
            return index < len(rt.file_progress) and int(rt.file_progress[index]) >= size

    @staticmethod
    def _have_all_file_pieces_locked(rt: Runtime, index: int, size: int) -> bool:
        ti = rt.handle.torrent_file()
        if ti is None:
            return False
        fstorage = ti.files()
        base = int(fstorage.file_offset(index))
        piece_len = int(ti.piece_length())
        first = base // piece_len
        last = (base + size - 1) // piece_len
        for piece in range(first, last + 1):
            if not rt.handle.have_piece(piece):
                return False
        return True

    def file_bytes_available_sync(self, task_id: str, index: int, offset: int, length: int) -> bool:
        """检查文件 [offset, offset+length) 涉及的 piece 是否都已下载；不读取整个文件。"""
        with self._lock:
            task = self.store.get_optional(task_id)
            if task is None or index < 0 or index >= len(task.files):
                return False
            size = int(task.files[index].get("size", 0))
            if size == 0:
                return True
            offset = max(0, int(offset))
            if offset >= size:
                return True
            length = max(0, min(int(length), size - offset))
            if length == 0:
                return True
            rt = self._runtimes.get(task_id)
            if rt is None or not rt.handle.is_valid():
                return False
            if task.state in {"seeding", "completed"} and task.progress >= 0.999999:
                return True
            ti = rt.handle.torrent_file()
            if ti is None:
                return False
            try:
                fstorage = ti.files()
                base = int(fstorage.file_offset(index))
                piece_len = int(ti.piece_length())
                first = (base + offset) // piece_len
                last = (base + offset + length - 1) // piece_len
                for piece in range(first, last + 1):
                    if not rt.handle.have_piece(piece):
                        return False
                return True
            except Exception:
                return False

    def piece_range_diag(self, task_id: str, index: int, offset: int, length: int) -> str:
        with self._lock:
            task = self.store.get_optional(task_id)
            rt = self._runtimes.get(task_id)
            if task is None or rt is None or index >= len(task.files):
                return "diag:no-task"
            handle = rt.handle
            if not handle.is_valid():
                return "diag:no-handle"
            ti = handle.torrent_file()
            if ti is None:
                return "diag:no-ti"
            piece_len = int(ti.piece_length())
            base = int(ti.files().file_offset(index))
            first = (base + offset) // piece_len
            last = (base + offset + max(1, length) - 1) // piece_len
            missing = [p for p in range(first, last + 1) if not handle.have_piece(p)]
            prios = sorted({int(handle.piece_priority(p)) for p in range(first, last + 1)})
            flags = handle.flags()
            seq = bool(flags & lt.torrent_flags.sequential_download)
            st = handle.status()
            return (f"diag:pl={piece_len//1024}K first={first} last={last} "
                    f"missing={len(missing)}/{last-first+1} missing_idx={missing[:6]} "
                    f"prios={prios} seq={int(seq)} peers={st.num_peers} "
                    f"rate={st.download_rate//1024}KB/s prog={st.progress:.2f}")

    async def wait_for_file_bytes(self, task_id: str, index: int, offset: int, length: int,
                                  timeout: float | None = None) -> None:
        """异步等待指定字节范围就绪；不阻塞事件循环。"""
        timeout = float(self.settings.stream_wait_sec if timeout is None else timeout)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            task = self.store.get_optional(task_id)
            if task is None:
                raise AppError("TASK_NOT_FOUND", "任务不存在或已被删除", 404)
            if index < 0 or index >= len(task.files):
                raise AppError("FILE_NOT_FOUND", "文件不存在", 404)
            if self.file_bytes_available_sync(task_id, index, offset, length):
                return
            if task.desired != "running" or task.state in {"paused", "error"}:
                raise AppError(
                    "FILE_NOT_DOWNLOADING",
                    "所需数据尚未下载，且任务当前未在下载。请先点“继续”并确认有可用节点后再试。",
                    409,
                )
            if loop.time() >= deadline:
                raise AppError(
                    "BUFFER_TIMEOUT",
                    "还没有下载到足够的数据。请确认任务正在下载、磁盘空间充足，并且已经连接到节点。",
                    425,
                )
            await asyncio.sleep(0.2)

    def estimate_bytes_for_time(self, task_id: str, index: int, end_seconds: float, headroom_seconds: float = 1.5) -> int:
        """按播放时间比例估算顺序下载时需要的文件字节数，用于 HLS 分段前的预缓冲判断。"""
        with self._lock:
            task = self.store.get_optional(task_id)
            if task is None or index < 0 or index >= len(task.files):
                return 0
            size = int(task.files[index].get("size", 0))
            cached = task.media.get(str(index)) or {}
            probe = cached.get("probe") or {}
            duration = float(probe.get("duration") or 0)
            if size <= 0:
                return 0
            if duration <= 0:
                return min(size, max(5 * MB, int(size * 0.03)))
            fraction = min(1.0, max(0.0, (float(end_seconds) + headroom_seconds) / duration))
            if fraction >= 1.0:
                return size
            return min(size, max(64 * 1024, int(size * fraction)))

    def prefix_bytes_required(self, task_id: str, index: int) -> int:
        with self._lock:
            task = self.store.get_optional(task_id)
            if task is None or index < 0 or index >= len(task.files):
                return 0
            size = int(task.files[index].get("size", 0))
            if size <= 0:
                return 0
            return min(size, max(5 * MB, int(size * 0.03)), 10 * MB)

    def tail_bytes_required(self, task_id: str, index: int) -> int:
        """起播/转码前还需等待的文件尾部字节数（索引区，如 moov / Cues）。"""
        with self._lock:
            task = self.store.get_optional(task_id)
            if task is None or index < 0 or index >= len(task.files):
                return 0
            size = int(task.files[index].get("size", 0))
            if size <= 0:
                return 0
            return min(size, TAIL_INDEX_BYTES)

    def cache_probe(self, task_id: str, index: int, probe: dict[str, Any], mode: str, ext: str) -> dict[str, Any]:
        with self._lock:
            task = self.store.get(task_id)
            if index < 0 or index >= len(task.files):
                raise AppError("FILE_NOT_FOUND", "文件不存在", 404)
            entry = {"probe": probe, "mode": mode, "ext": ext, "at": time.time()}
            task.media[str(index)] = entry
            self.store.save(task)
            return entry

    def get_cached_media(self, task_id: str, index: int) -> dict[str, Any] | None:
        with self._lock:
            task = self.store.get(task_id)
            return task.media.get(str(index))

    def file_info(self, task_id: str, index: int) -> dict[str, Any]:
        with self._lock:
            task = self.store.get(task_id)
            if index < 0 or index >= len(task.files):
                raise AppError("FILE_NOT_FOUND", "文件不存在", 404)
            rt = self._runtimes.get(task_id)
            downloaded = self._file_downloaded_locked(task, rt, index)
            return task.public_file(index, downloaded)

    def get_task_name(self, task_id: str) -> str:
        with self._lock:
            return self.store.get(task_id).name

    # ------------------------------------------------------------------
    # 配置热更新
    # ------------------------------------------------------------------
    def apply_runtime_settings(self, new_settings) -> None:
        old = self.settings
        self.settings = new_settings
        self.store.settings = new_settings
        if self.session is not None:
            try:
                self.session.apply_settings({
                    "download_rate_limit": int(new_settings.download_limit_kb) * 1024,
                    "upload_rate_limit": int(new_settings.upload_limit_kb) * 1024,
                })
            except Exception as exc:
                self.logger.warning("应用限速配置失败：%s", exc)
        with self._lock:
            if self._schedule_locked():
                self.store.save()
        if old.max_concurrent_tasks != new_settings.max_concurrent_tasks:
            self.logger.info("并发任务上限调整为 %s", new_settings.max_concurrent_tasks)

    # ------------------------------------------------------------------
    # 后台监控线程
    # ------------------------------------------------------------------
    def _request_save_resume_locked(self, rt: Runtime, force: bool = False) -> None:
        now = time.time()
        if not force and now - rt.last_save_request < 2.0:
            return
        try:
            if rt.handle.is_valid():
                rt.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
                rt.last_save_request = now
        except Exception as exc:
            self.logger.debug("请求保存 fastresume 失败：%s", exc)

    def _monitor_loop(self) -> None:
        while not self._stop_event.wait(POLL_INTERVAL):
            try:
                self._process_alerts()
                with self._lock:
                    tids = list(self._runtimes.keys())
                for tid in tids:
                    if self._stop_event.is_set():
                        break
                    try:
                        self._poll_task(tid)
                    except Exception as exc:
                        # 单个任务异常不能拖垮监控线程
                        self.logger.exception("轮询任务 %s 异常：%s", tid, exc)
                        self._mark_task_error(tid, f"任务运行异常：{exc}")
            except Exception as exc:
                self.logger.exception("监控循环异常：%s", exc)
                self._stop_event.wait(1.0)

    def _process_alerts(self) -> bool:
        if self.session is None:
            return False
        try:
            alerts = self.session.pop_alerts()
        except Exception:
            return False
        had_work = False
        for alert in alerts[:200]:
            had_work = True
            try:
                if isinstance(alert, lt.save_resume_data_alert):
                    save_path = str(getattr(alert.params, "save_path", ""))
                    task_id = Path(save_path).name
                    if TASK_ID_RE.fullmatch(task_id) and self.store.get_optional(task_id) is not None:
                        data = lt.bencode(lt.write_resume_data(alert.params))
                        _atomic_write(self.store.session_file(task_id, ".fastresume"), data)
                elif isinstance(alert, lt.save_resume_data_failed_alert):
                    self.logger.warning("保存 fastresume 失败：%s", alert.message())
                elif isinstance(alert, lt.file_error_alert):
                    save_path = str(getattr(alert, "save_path", ""))
                    # save_path 可能是任务目录或其中的文件
                    task_id = ""
                    parts = Path(save_path).parts
                    for part in parts:
                        if TASK_ID_RE.fullmatch(part) and self.store.get_optional(part) is not None:
                            task_id = part
                            break
                    if task_id:
                        self.logger.error("文件写入错误 task=%s msg=%s", task_id, alert.message())
                        self._mark_task_error(
                            task_id,
                            "写入磁盘失败：请检查磁盘空间、目录权限或文件是否被其他程序占用。",
                        )
                elif isinstance(alert, lt.metadata_failed_alert):
                    self.logger.warning("获取元数据失败：%s", alert.message())
            except Exception as exc:
                self.logger.warning("处理 libtorrent alert 失败：%s", exc)
        return had_work

    def _mark_task_error(self, task_id: str, message: str) -> None:
        with self._lock:
            task = self.store.get_optional(task_id)
            rt = self._runtimes.get(task_id)
            if task is None:
                return
            task.state = "error"
            task.error = message
            task.desired = "paused"
            if rt is not None:
                rt.queued = False
                rt.metadata_started_at = None
                try:
                    rt.handle.pause()
                except Exception:
                    pass
                self._request_save_resume_locked(rt, force=True)
                metrics = dict(rt.metrics or self._empty_metrics())
                metrics.update({"download_speed": 0, "upload_speed": 0, "eta": None})
                rt.metrics = metrics
            self._schedule_locked()
            self.store.save(task)
            self._emit("error", task.id, {"id": task.id, "message": message, "state": "error"})
            self._publish_task_locked(task)

    def _fail_task_locked(self, task: TaskRecord, rt: Runtime, message: str) -> None:
        task.state = "error"
        task.error = message
        task.desired = "paused"
        rt.queued = False
        rt.metadata_started_at = None
        try:
            rt.handle.pause()
        except Exception:
            pass
        self._request_save_resume_locked(rt, force=True)
        metrics = dict(rt.metrics or self._empty_metrics())
        metrics.update({"download_speed": 0, "upload_speed": 0, "eta": None})
        rt.metrics = metrics
        self.logger.warning("任务 %s 进入错误状态：%s", task.id, message)
        self._schedule_locked()
        self.store.save(task)
        self._emit("error", task.id, {"id": task.id, "message": message, "state": "error"})
        self._publish_task_locked(task)

    def _on_metadata_locked(self, task: TaskRecord, rt: Runtime) -> None:
        handle = rt.handle
        ti = handle.torrent_file()
        if ti is None:
            raise RuntimeError("状态显示已有元数据，但 torrent_file() 为空")
        fstorage = ti.files()
        num = int(fstorage.num_files())
        existing = task.files
        # ti.metadata() 是 info 字典原始字节；包回顶层 bencode 后用同一套解析器取得正确解码的
        # 中文文件名（磁力任务在元数据到达前没有文件列表）。libtorrent 的 file_path() 仍作为真实存储路径。
        decoded_entries: list[dict[str, Any]] = []
        decoded_name = ""
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                raw_info_bytes = ti.metadata()
            if raw_info_bytes:
                decoded_parsed = parse_torrent_bytes(b"d4:info" + raw_info_bytes + b"e")
                if len(decoded_parsed.files) == num:
                    decoded_entries = decoded_parsed.files
                    decoded_name = decoded_parsed.name
        except Exception as exc:
            self.logger.debug("解码 libtorrent 元数据文件名失败 task=%s err=%s", task.id, exc)

        files: list[dict[str, Any]] = []
        for i in range(num):
            actual_storage = fstorage.file_path(i).replace("\\", "/")
            size = max(0, int(fstorage.file_size(i)))
            # 先校验真实存储路径不越界；若库返回可疑路径则拒绝并回退清理后的路径
            try:
                self.store.safe_join(self.store.task_download_dir(task.id), actual_storage)
                storage_path = actual_storage
            except Exception:
                storage_path = sanitize_rel_path(actual_storage)
            if len(existing) == num:
                entry = dict(existing[i])
                entry["size"] = size
            elif len(decoded_entries) == num:
                entry = dict(decoded_entries[i])
                entry["size"] = size
            else:
                entry = make_file_entry(i, sanitize_rel_path(actual_storage), size)
            entry["index"] = i
            entry["storage_path"] = storage_path
            files.append(entry)

        if len(existing) != num:
            priorities = default_priorities(files, task.select_only)
            for item, priority in zip(files, priorities):
                item["priority"] = priority
                item["selected"] = priority > 0
        else:
            for item in files:
                item.setdefault("priority", 4)
                item["selected"] = int(item.get("priority", 0)) > 0

        task.files = files
        task.num_files = num
        task.total_size = sum(int(f.get("size", 0)) for f in files)
        if task.kind == "magnet":
            final_name = sanitize_component(decoded_name or ti.name() or task.name)
            if final_name and final_name != "_":
                task.name = final_name
        # 合并 trackers
        merged_trackers = list(task.trackers)
        try:
            for tracker in ti.trackers():
                url = getattr(tracker, "url", "")
                if url and url not in merged_trackers and len(merged_trackers) < 200:
                    merged_trackers.append(url)
        except Exception:
            pass
        task.trackers = merged_trackers

        for i, item in enumerate(files):
            try:
                handle.file_priority(i, max(0, min(7, int(item.get("priority", 0)))))
            except Exception as exc:
                self.logger.warning("任务 %s 初始化文件优先级 %s 失败：%s", task.id, i, exc)

        # 元数据一到就先给「最大的那个可播放视频」预置头部+尾部优先级，
        # 这样用户点播放时片头和索引区往往已经在本地，起播几乎不用等。
        try:
            best_index = -1
            best_size = -1
            for i, item in enumerate(files):
                if item.get("playable") and item.get("kind") == "video":
                    size_i = int(item.get("size", 0))
                    if int(item.get("priority", 0)) > 0 and size_i > best_size:
                        best_index, best_size = i, size_i
            if best_index >= 0:
                self._boost_pieces_locked(task, rt, best_index, 0)
        except Exception as exc:
            self.logger.debug("任务 %s 预置起播优先级失败：%s", task.id, exc)

        # 导出带 trackers 的完整 .torrent，重启后可直接恢复，无需重新等元数据
        try:
            ct = lt.create_torrent(ti)
            for url in task.trackers:
                try:
                    ct.add_tracker(url)
                except Exception:
                    pass
            raw_torrent = lt.bencode(ct.generate())
            _atomic_write(self.store.session_file(task.id, ".torrent"), raw_torrent)
        except Exception as exc:
            self.logger.warning("任务 %s 导出 .torrent 失败（不影响当前下载）：%s", task.id, exc)

        rt.metadata_seen = True
        rt.metadata_started_at = None
        rt.selected_size = sum(int(f.get("size", 0)) for f in files if int(f.get("priority", 0)) > 0)
        rt.file_progress = [0] * num
        task.error = ""
        task.state = "ready"
        self._request_save_resume_locked(rt, force=True)
        self.logger.info("任务 %s 元数据就绪：%s，共 %s 个文件", task.id, task.name, num)

        # 元数据就绪后立即检查剩余空间
        free = shutil.disk_usage(self.settings.download_dir).free
        reserve = int(self.settings.disk_reserve_mb) * MB
        if rt.selected_size > 0 and rt.selected_size + reserve > free:
            self._fail_task_locked(
                task, rt,
                f"磁盘空间不足：已选文件约 {format_bytes(rt.selected_size)}，可用 {format_bytes(free)}。"
                "请清理空间或取消部分文件后点“继续”。",
            )
            self._emit("metadata_ready", task.id, self._summary_locked(task))
            return
        self._emit("metadata_ready", task.id, self._summary_locked(task))

    def _poll_task(self, task_id: str) -> None:
        with self._lock:
            task = self.store.get_optional(task_id)
            rt = self._runtimes.get(task_id)
            if task is None or rt is None:
                return
            handle = rt.handle
            if not handle.is_valid():
                if task.desired == "running" and task.state != "error":
                    self._fail_task_locked(task, rt, "下载句柄已失效，请删除任务后重新添加。")
                return
            status = handle.status()
            now = time.time()

            # 1) 元数据阶段
            if not status.has_metadata:
                if task.desired != "running" and task.state == "error":
                    new_state = "error"
                elif task.desired != "running":
                    new_state = "paused"
                elif rt.queued or task.state == "queued":
                    new_state = "queued"
                else:
                    new_state = "metadata"
                    if rt.metadata_started_at is None:
                        rt.metadata_started_at = now
                    timeout = int(self.settings.metadata_timeout_sec)
                    if now - rt.metadata_started_at > timeout:
                        self._fail_task_locked(
                            task, rt,
                            f"在 {timeout} 秒内没有找到可获取元数据的节点。可能原因：磁力链接冷门/已失效、"
                            "本机网络屏蔽了 DHT 或 BT 流量、防火墙拦截 UDP/TCP。请检查网络或换一个磁力后重试。",
                        )
                        return
                if task.state != new_state:
                    task.state = new_state
                metrics = dict(rt.metrics or self._empty_metrics())
                metrics.update({
                    "has_metadata": False,
                    "num_peers": int(status.num_peers),
                    "num_seeds": int(status.num_seeds),
                    "num_connections": int(status.num_connections),
                    "download_speed": 0,
                    "upload_speed": 0,
                    "eta": None,
                    "selected_size": 0,
                })
                rt.metrics = metrics
                sig = (task.state, metrics["num_peers"], metrics["num_seeds"], task.error)
                if sig != rt.last_sig:
                    rt.last_sig = sig
                    self._publish_task_locked(task)
                return

            # 2) 元数据刚就绪
            if not rt.metadata_seen:
                self._on_metadata_locked(task, rt)
                status = handle.status()
                now = time.time()

            # 3) 状态计算
            desired_paused = task.desired != "running"
            err_disk = 0
            total_wanted = int(status.total_wanted)
            total_done = int(status.total_wanted_done)
            is_seeding = bool(status.is_seeding)
            is_finished = bool(status.is_finished)
            if total_wanted > 0:
                progress = 1.0 if is_seeding else max(0.0, min(1.0, total_done / total_wanted))
            else:
                progress = 1.0 if is_seeding else 0.0

            if task.state == "error" and desired_paused:
                # 等用户处理错误后点“继续”
                new_state = "error"
            elif desired_paused:
                new_state = "paused"
            elif rt.queued:
                new_state = "queued"
            elif is_seeding:
                new_state = "seeding"
            elif total_wanted == 0:
                new_state = "ready"
            elif bool(status.paused):
                # 运行中却被暂停：通常是 libtorrent 内部自动管理或句柄等待，重新排队
                rt.queued = True
                new_state = "queued"
                err_disk = 1
            elif total_done > 0:
                new_state = "downloading"
            else:
                new_state = "ready"

            if new_state != "error":
                task.state = new_state
                task.error = ""

            task.progress = round(progress, 6)
            task.downloaded = total_done
            task.uploaded = int(status.total_upload)

            remaining = max(0, total_wanted - total_done)
            dl_rate = int(status.download_rate)
            ul_rate = int(status.upload_rate)
            eta: int | None = None
            if remaining == 0 or is_seeding:
                eta = 0
            elif dl_rate > 0:
                eta = int(min(remaining / dl_rate, 10 ** 7))
            free_space = None
            did_disk_check = False
            if now - rt.last_disk_check >= 10.0 or not rt.metrics:
                rt.last_disk_check = now
                did_disk_check = True
                try:
                    free_space = shutil.disk_usage(self.settings.download_dir).free
                except OSError:
                    free_space = None
            else:
                free_space = rt.metrics.get("disk_free")

            # 下载过程中的磁盘空间保护（每 10 秒检查一次）
            if (
                did_disk_check
                and new_state == "downloading"
                and remaining > 0
                and free_space is not None
            ):
                reserve = int(self.settings.disk_reserve_mb) * MB
                if remaining + reserve > free_space:
                    self._fail_task_locked(
                        task, rt,
                        f"磁盘空间不足：剩余还需约 {format_bytes(remaining)}，可用 {format_bytes(free_space)}。"
                        "已暂停下载，请清理磁盘后点“继续”。",
                    )
                    return

            metrics = {
                "selected_size": total_wanted,
                "download_speed": dl_rate if new_state in {"downloading", "seeding", "ready"} else 0,
                "upload_speed": ul_rate if new_state in {"downloading", "seeding", "ready"} else 0,
                "eta": eta if new_state in {"downloading", "ready"} else None,
                "num_peers": int(status.num_peers),
                "num_seeds": int(status.num_seeds),
                "num_connections": int(status.num_connections),
                "has_metadata": True,
                "is_finished": is_finished,
                "is_seeding": is_seeding,
                "disk_free": free_space,
            }
            rt.metrics = metrics
            if new_state == "downloading":
                rt.selected_size = total_wanted

            # 4) 缓存每个文件的已下载字节（1 秒一次，供详情页/下载显示）
            if now - rt.file_progress_at >= 1.0 or len(rt.file_progress) != len(task.files):
                rt.file_progress_at = now
                try:
                    fp = handle.file_progress()
                    rt.file_progress = [int(x) for x in fp]
                except Exception:
                    pass

            # 5) 状态跃迁：落盘 + 保存 fastresume
            transitioned = new_state != rt.last_persisted_state
            if new_state in {"seeding", "paused", "queued", "error"} and transitioned:
                self._request_save_resume_locked(rt, force=True)
            if transitioned and new_state == "seeding":
                self.logger.info("任务 %s 下载完成并进入做种：%s", task.id, task.name)

            persist_interval = 10.0 if len(task.files) <= 2000 else 25.0
            progress_changed = abs(progress - rt.last_persisted_progress) > 0.0005
            if transitioned or (now - rt.last_persist >= persist_interval and progress_changed):
                self.store.save(task)
                rt.last_persist = now
                rt.last_persisted_progress = progress
                rt.last_persisted_state = new_state

            # 6) 异常暂停（status.paused）后释放槽位并调度其它任务
            if err_disk:
                self._schedule_locked()

            # 7) 节流发布 SSE：监控线程本底 500ms 一次，签名变化才发
            sig = (
                task.state, round(progress, 4), dl_rate // 1024, ul_rate // 1024,
                metrics["num_peers"], metrics["num_seeds"], total_wanted, total_done // MB,
                task.error,
            )
            if sig != rt.last_sig:
                rt.last_sig = sig
                self._publish_task_locked(task)

            # 8) 状态变化可能释放并发槽位
            if transitioned and new_state in {"seeding", "queued"}:
                if self._schedule_locked():
                    self.store.save()