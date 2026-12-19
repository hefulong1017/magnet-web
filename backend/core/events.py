"""线程安全的进程内事件总线，用于把后台线程事件转发到 asyncio 的 SSE 队列。"""
from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Event:
    type: str
    task_id: str | None
    data: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_payload(self) -> dict[str, Any]:
        return {"type": self.type, "task_id": self.task_id, "data": self.data, "ts": self.ts}


class EventBus:
    """一个订阅者一条有界队列；队列满时丢弃最旧事件，保证后台线程永不阻塞。"""

    def __init__(self, max_queue: int = 256) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[tuple[asyncio.Queue, str | None]] = set()
        self._lock = threading.Lock()
        self._max_queue = max_queue

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, task_id: str | None = None) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._max_queue)
        with self._lock:
            self._subscribers.add((queue, task_id))
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers = {item for item in self._subscribers if item[0] is not queue}

    def _put_nowait(self, queue: asyncio.Queue, payload: dict[str, Any]) -> None:
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
                queue.put_nowait(payload)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass

    def publish(self, event: Event) -> None:
        """可从任意线程调用。没有运行中的事件循环时静默丢弃。"""
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return
        with self._lock:
            targets = [queue for queue, task_filter in self._subscribers
                       if task_filter is None or task_filter == event.task_id]
        if not targets:
            return
        payload = event.to_payload()
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            for queue in targets:
                self._put_nowait(queue, payload)
            return
        for queue in targets:
            try:
                loop.call_soon_threadsafe(self._put_nowait, queue, payload)
            except RuntimeError:
                break