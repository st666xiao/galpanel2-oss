"""Qt main-thread bridge for Local IPC requests and proposal notifications."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading

from PySide6.QtCore import QObject, Qt, Signal, Slot

from galpanel2 import __version__
from galpanel2.core import ipc


@dataclass(eq=False)
class _PendingIpcRequest:
    action: str
    params: dict
    done: threading.Event = field(default_factory=threading.Event)
    result: dict | None = None
    error: Exception | None = None
    cancelled: bool = False
    started: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    def resolve(self, *, result: dict | None = None, error: Exception | None = None) -> None:
        with self.lock:
            if not self.done.is_set():
                self.result = result
                self.error = error
                self.done.set()

    def mark_cancelled(self) -> None:
        with self.lock:
            self.cancelled = True


class GuiIpcBridge(QObject):
    """Owns the loopback ``LocalIpcServer`` and serializes writes onto ``Window.run_job``."""

    _request_signal = Signal(object)
    _notify_signal = Signal(str, object)

    MAX_QUEUE = 8
    WAIT_TIMEOUT = 15.0
    RUNNING_GRACE = 300.0

    def __init__(self, owner):
        super().__init__(owner)
        self.window = owner
        self._server: ipc.LocalIpcServer | None = None
        self._lib = None
        self._queue: deque[_PendingIpcRequest] = deque()
        self._inflight: set[_PendingIpcRequest] = set()
        self._inflight_lock = threading.Lock()
        self._stopped = True
        self._request_signal.connect(self._enqueue_request, Qt.ConnectionType.QueuedConnection)
        self._notify_signal.connect(self._handle_notify, Qt.ConnectionType.QueuedConnection)

    @property
    def port(self) -> int:
        return self._server.port if self._server is not None else 0

    def start(self, lib) -> int:
        """Start Local IPC server for a writable library; never runs in readonly/screenshot mode."""
        self.stop()
        if lib is None or lib.readonly or getattr(self.window, "screenshot_mode", False):
            return 0
        self._lib = lib
        self._stopped = False
        server = ipc.LocalIpcServer(
            lib.path,
            lib.uuid,
            dispatcher=self._dispatch_from_http,
            status_provider=self._status_snapshot,
            notify_callback=self._notify_from_http,
            app_version=__version__,
        )
        self._server = server
        return server.start()

    def stop(self) -> None:
        """Stop Local IPC server, fail queued and in-flight callers, and remove discovery file."""
        self._stopped = True
        while self._queue:
            req = self._queue.popleft()
            req.resolve(error=ipc.IpcUnavailableError("窗口已关闭或库已切换"))
        with self._inflight_lock:
            inflight = list(self._inflight)
            self._inflight.clear()
        for req in inflight:
            req.resolve(error=ipc.IpcUnavailableError("窗口已关闭或库已切换"))
        server = self._server
        self._server = None
        self._lib = None
        if server is not None:
            server.stop()

    def _status_snapshot(self) -> dict:
        return {
            "busy": bool(self.window.busy),
            "closing": bool(self.window.closing),
            "queued": len(self._queue),
        }

    def _dispatch_from_http(self, action: str, params: dict) -> dict:
        if self._stopped or self._server is None:
            raise ipc.IpcUnavailableError("GUI IPC bridge is not active")
        req = _PendingIpcRequest(action=action, params=params)
        self._request_signal.emit(req)
        if not req.done.wait(timeout=self.WAIT_TIMEOUT):
            with req.lock:
                already_done = req.done.is_set()
                already_started = req.started
                if not already_done and not already_started:
                    req.cancelled = True
            if not already_done:
                if not already_started:
                    raise ipc.IpcBusyError("GUI 正忙，等待队列超时")
                if not req.done.wait(timeout=self.RUNNING_GRACE) and not req.done.is_set():
                    raise ipc.IpcBusyError("GUI 写入仍在进行，结果未知；请先查询再决定是否重试")
        if req.error is not None:
            raise req.error
        return req.result or {}

    def _notify_from_http(self, event: str, payload: dict) -> None:
        if not self._stopped:
            self._notify_signal.emit(event, payload)

    @Slot(object)
    def _enqueue_request(self, req: _PendingIpcRequest) -> None:
        with req.lock:
            if req.cancelled:
                return
        if (
            self._stopped
            or self.window.closing
            or self.window.lib is None
            or self.window.lib is not self._lib
            or self._lib.readonly
        ):
            req.resolve(error=ipc.IpcUnavailableError("窗口正在关闭或库不可写"))
            return
        if len(self._queue) >= self.MAX_QUEUE:
            req.resolve(error=ipc.IpcBusyError("GUI 请求队列已满"))
            return
        self._queue.append(req)
        self.drain()

    @Slot(str, object)
    def _handle_notify(self, event: str, payload: object) -> None:
        if self._stopped or self.window.closing or self.window.lib is not self._lib:
            return
        if event == "proposals_updated":
            lib = self._lib

            def _after_badge(count: int) -> None:
                if self._stopped or self.window.closing or self.window.lib is not lib or self.window.busy:
                    return
                if count > 0:
                    self.window.status.notice(f"AI 助手提交了新建议（共 {count} 条待确认）", "info")
                else:
                    self.window.status.idle("AI 建议队列已更新")

            try:
                res = self.window.refresh_proposals_badge(_after_badge)
            except TypeError:
                res = self.window.refresh_proposals_badge()
                if isinstance(res, int):
                    _after_badge(res)
            else:
                if isinstance(res, int):
                    _after_badge(res)

    def drain(self) -> None:
        """Start the next queued IPC write if the window is idle."""
        while self._queue:
            head = self._queue[0]
            with head.lock:
                if head.cancelled:
                    self._queue.popleft()
                    continue
            break
        if self._stopped or not self._queue or self.window.closing or self.window.busy:
            return
        if self.window.lib is None or self.window.lib is not self._lib or self._lib.readonly:
            while self._queue:
                self._queue.popleft().resolve(error=ipc.IpcUnavailableError("库不可写或已关闭"))
            return

        req = None
        while self._queue:
            cand = self._queue.popleft()
            with cand.lock:
                if cand.cancelled:
                    continue
                cand.started = True
                req = cand
                break
        if req is None:
            return

        with self._inflight_lock:
            if self._stopped:
                req.resolve(error=ipc.IpcUnavailableError("窗口已关闭或库已切换"))
                return
            self._inflight.add(req)

        lib = self._lib
        action = req.action
        params = req.params
        labels = {
            "set_shelf": "更新分类/状态",
            "update_tags": "更新标签",
            "update_notes": "更新备注",
        }
        action_label = labels.get(action, action)

        def task(cancel):
            return ipc.execute_core_action(lib, action, params, via="gui_ipc")

        def on_ok(res):
            with self._inflight_lock:
                self._inflight.discard(req)
            req.resolve(result=res)
            if self._stopped or self.window.closing or self.window.lib is not lib or self.window.busy:
                return
            page = self.window.library_page
            select = None
            if page.detail_open() and page.detail.work is not None:
                select = page.detail.work.id
            else:
                cur = page.view.currentIndex().data(Qt.ItemDataRole.UserRole)
                if cur is not None:
                    select = cur.id
            self.window.reload_library(select=select, message=f"AI 助手已{action_label}", message_kind="done")

        def on_err(error):
            with self._inflight_lock:
                self._inflight.discard(req)
            req.resolve(error=error)
            if not self._stopped and not self.window.closing:
                self.window.status.idle(f"AI 助手{action_label}未生效：{error}")

        try:
            self.window.run_job(
                f"AI 助手 · {action_label}",
                task,
                on_ok,
                on_err,
                cancellable=False,
                writes_library=True,
            )
        except Exception as exc:
            with self._inflight_lock:
                self._inflight.discard(req)
            req.resolve(error=exc)
