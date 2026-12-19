"""任务持久化（data/tasks.json）与任务目录安全访问。"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .errors import AppError
from .parser import ParsedSource, default_priorities, sanitize_component

TASK_ID_RE = re.compile(r"^[0-9a-f]{16}$")


def now_ts() -> float:
    return time.time()


@dataclass
class TaskRecord:
    id: str
    kind: str  # magnet | torrent
    source: str  # 规范化磁力 URI 或上传文件名
    name: str
    info_hash: str = ""
    v1_hash: str = ""
    v2_hash: str = ""
    total_size: int = 0
    num_files: int = 0
    files: list[dict[str, Any]] = field(default_factory=list)
    trackers: list[str] = field(default_factory=list)
    web_seeds: list[str] = field(default_factory=list)
    select_only: list[int] = field(default_factory=list)
    state: str = "queued"
    desired: str = "running"  # running | paused
    error: str = ""
    progress: float = 0.0
    downloaded: int = 0
    uploaded: int = 0
    created_at: float = field(default_factory=now_ts)
    updated_at: float = field(default_factory=now_ts)
    # 媒体探测缓存：{"0": {"probe": {...}, "mode": "direct|hls|unsupported", "at": 123}}
    media: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def task_dir(self) -> str:
        """仅返回任务目录名，实际绝对路径由 TaskStore 拼接。"""
        return self.id

    def __post_init__(self) -> None:
        for item in self.files:
            item.setdefault("priority", 4 if item.get("selected") else 0)
            item.setdefault("selected", int(item.get("priority", 0)) > 0)
            item.setdefault("storage_path", item.get("path", "_"))
            item.setdefault("kind", "other")
            item.setdefault("playable", item.get("kind") in {"video", "audio"})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskRecord":
        known = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known}
        obj = cls(**filtered)
        if not TASK_ID_RE.fullmatch(obj.id):
            raise ValueError("任务 id 非法")
        return obj

    def public_file(self, index: int, downloaded: int | None = None) -> dict[str, Any]:
        item = self.files[index]
        size = int(item.get("size", 0))
        dl = int(downloaded if downloaded is not None else (size if self.progress >= 0.999999 and item.get("priority", 0) > 0 else 0))
        dl = max(0, min(size, dl))
        return {
            "index": index,
            "path": item.get("path", "_"),
            "size": size,
            "kind": item.get("kind", "other"),
            "playable": bool(item.get("playable")),
            "priority": int(item.get("priority", 0)),
            "selected": int(item.get("priority", 0)) > 0,
            "downloaded": dl,
            "progress": (dl / size) if size > 0 else (1.0 if self.progress >= 0.999999 else 0.0),
        }


class TaskStore:
    def __init__(self, settings, logger: logging.Logger | None = None) -> None:
        self.settings = settings
        self.logger = logger or logging.getLogger("magnet.store")
        self._lock = threading.RLock()
        self._tasks: dict[str, TaskRecord] = {}
        self._order: list[str] = []
        self._load()

    # ---------------- 路径 ----------------
    def task_download_dir(self, task_id: str) -> Path:
        if not TASK_ID_RE.fullmatch(task_id):
            raise AppError("INVALID_TASK_ID", "任务 ID 非法", 400)
        base = self.settings.download_dir.resolve()
        target = (base / task_id).resolve()
        if os.path.commonpath([str(base), str(target)]) != str(base) or target.parent != base:
            raise AppError("FORBIDDEN_PATH", "非法的任务目录", 400)
        return target

    def session_file(self, task_id: str, suffix: str) -> Path:
        if not TASK_ID_RE.fullmatch(task_id) or not re.fullmatch(r"\.[a-z]+", suffix):
            raise AppError("INVALID_TASK_ID", "任务 ID 或文件后缀非法", 400)
        return self.settings.session_dir / f"{task_id}{suffix}"

    def resolve_file_path(self, task_id: str, file_index: int) -> Path:
        """只允许通过 task_id + 文件索引定位；解析后再次确认仍位于任务目录内。"""
        task = self.get(task_id)
        if file_index < 0 or file_index >= len(task.files):
            raise AppError("FILE_NOT_FOUND", "文件不存在", 404)
        rel = task.files[file_index].get("storage_path") or task.files[file_index].get("path")
        base = self.task_download_dir(task_id)
        return self.safe_join(base, rel)

    @staticmethod
    def safe_join(base: Path, relative: str) -> Path:
        base_resolved = base.resolve()
        candidate = (base_resolved / str(relative)).resolve()
        try:
            inside = os.path.commonpath([str(base_resolved), str(candidate)]) == str(base_resolved)
        except ValueError:
            inside = False
        if not inside or candidate == base_resolved:
            raise AppError("FORBIDDEN_PATH", "检测到非法文件路径，已拒绝访问", 400)
        return candidate

    def delete_download_dir(self, task_id: str) -> None:
        target = self.task_download_dir(task_id)
        if target.exists() or target.is_symlink():
            if target.is_symlink():
                target.unlink(missing_ok=True)
            else:
                shutil.rmtree(target, ignore_errors=False)

    def delete_state_files(self, task_id: str) -> None:
        for suffix in (".fastresume", ".torrent"):
            self.session_file(task_id, suffix).unlink(missing_ok=True)

    # ---------------- 载入 / 保存 ----------------
    def _load(self) -> None:
        path = self.settings.tasks_file
        if not path.is_file():
            self._persist()
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            items = raw.get("tasks", []) if isinstance(raw, dict) else []
            for item in items:
                try:
                    task = TaskRecord.from_dict(item)
                except Exception as exc:  # 单条损坏不影响其他任务
                    self.logger.warning("跳过损坏的任务记录：%s", exc)
                    continue
                if task.id in self._tasks:
                    continue
                self._tasks[task.id] = task
                self._order.append(task.id)
        except (OSError, json.JSONDecodeError) as exc:
            # 损坏文件先备份，再以空任务列表启动，绝不让服务崩溃。
            backup = path.with_suffix(f".json.corrupt-{int(time.time())}")
            try:
                shutil.copy2(path, backup)
            except OSError:
                pass
            self.logger.error("读取 tasks.json 失败，已备份为 %s：%s", backup, exc)
            self._tasks.clear()
            self._order.clear()
            self._persist()

    def _persist(self) -> None:
        path = self.settings.tasks_file
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "tasks": [self._tasks[tid].to_dict() for tid in self._order if tid in self._tasks],
        }
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    # ---------------- CRUD ----------------
    def create_from_parsed(self, task_id: str, parsed: ParsedSource) -> TaskRecord:
        files: list[dict[str, Any]] = []
        for item in parsed.files:
            entry = dict(item)
            entry.setdefault("storage_path", entry.get("path", "_"))
            files.append(entry)
        priorities = default_priorities(files, parsed.select_only)
        for item, priority in zip(files, priorities):
            item["priority"] = priority
            item["selected"] = priority > 0
        task = TaskRecord(
            id=task_id,
            kind=parsed.kind,
            source=parsed.uri if parsed.kind == "magnet" else (parsed.original_filename or parsed.name),
            name=sanitize_component(parsed.name or "未命名任务"),
            info_hash=parsed.info_hash,
            v1_hash=parsed.v1_hash,
            v2_hash=parsed.v2_hash,
            total_size=parsed.total_size,
            num_files=parsed.num_files,
            files=files,
            trackers=list(parsed.trackers),
            web_seeds=list(parsed.web_seeds),
            select_only=list(parsed.select_only),
            state="queued",
            desired="running",
        )
        with self._lock:
            if task_id in self._tasks:
                raise AppError("DUPLICATE_TASK", "任务已存在", 409)
            self._tasks[task_id] = task
            self._order.append(task_id)
            self._persist()
        return task

    def save(self, task: TaskRecord | None = None) -> None:
        with self._lock:
            if task is not None:
                task.updated_at = now_ts()
                if task.id in self._tasks:
                    self._tasks[task.id] = task
            self._persist()

    def get(self, task_id: str) -> TaskRecord:
        with self._lock:
            task = self._tasks.get(task_id)
        if task is None:
            raise AppError("TASK_NOT_FOUND", "任务不存在或已被删除", 404)
        return task

    def get_optional(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            return self._tasks.get(task_id)

    def all(self) -> list[TaskRecord]:
        with self._lock:
            return [self._tasks[tid] for tid in self._order if tid in self._tasks]

    def count(self) -> int:
        with self._lock:
            return len(self._tasks)

    def delete(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            task = self._tasks.pop(task_id, None)
            self._order = [tid for tid in self._order if tid != task_id]
            self._persist()
            return task

    def find_by_hash(self, info_hash: str) -> TaskRecord | None:
        if not info_hash:
            return None
        with self._lock:
            for task in self._tasks.values():
                if info_hash in {task.info_hash, task.v1_hash} or (task.v2_hash and info_hash == task.v2_hash):
                    return task
        return None

    def snapshot(self, task: TaskRecord) -> TaskRecord:
        """用于 API 低频只读场景的深拷贝，避免调用方持有可变引用。"""
        return copy.deepcopy(task)