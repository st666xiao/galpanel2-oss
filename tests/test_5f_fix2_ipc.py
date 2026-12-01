"""Tests for Local IPC ghost-write prevention and in-flight cancellation on stop."""
from __future__ import annotations

import threading
import time
import types

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from galpanel2.core import ipc
from galpanel2.ui import ipc_bridge


def _qapp():
    return QApplication.instance() or QApplication([])


def _bridge_env(*, job_seconds: float = 0.0, busy: bool = False, never_finish: bool = False):
    _qapp()
    counter = {"ran": 0}

    class FakeWindow(QObject):
        def __init__(self):
            super().__init__()
            self.busy = busy
            self.closing = False
            self.screenshot_mode = False
            self.lib = types.SimpleNamespace(readonly=False, path="x", uuid="u")
            self.status = types.SimpleNamespace(idle=lambda *a, **k: None, notice=lambda *a, **k: None)
            self.library_page = types.SimpleNamespace(
                detail_open=lambda: False,
                view=types.SimpleNamespace(currentIndex=lambda: types.SimpleNamespace(data=lambda r: None)),
            )

        def reload_library(self, *a, **k):
            pass

        def refresh_proposals_badge(self, *a, **k):
            return 0

        def run_job(self, label, task, ok, err=None, cancellable=True, *, writes_library=False):
            if self.busy:
                raise ValueError("busy")

            def work():
                try:
                    res = task(lambda: False)
                except Exception as exc:  # noqa: BLE001
                    if err:
                        err(exc)
                    return
                if not never_finish:
                    ok(res)

            threading.Thread(target=work, daemon=True).start()

    def fake_action(lib, action, params, **kw):
        counter["ran"] += 1
        if job_seconds:
            time.sleep(job_seconds)
        if never_finish:
            time.sleep(60)
        return {"ok": True, "action": action, "via": kw.get("via")}

    ipc.execute_core_action = fake_action
    win = FakeWindow()
    br = ipc_bridge.GuiIpcBridge(win)
    br._lib = win.lib
    br._server = types.SimpleNamespace(port=0, stop=lambda: None)
    br._stopped = False
    return br, win, counter


def _call_async(br, action="set_shelf"):
    box = {}

    def run():
        try:
            box["result"] = br._dispatch_from_http(action, {"work_id": 1})
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc
        box["done"] = time.monotonic()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, box


def _pump(until, timeout: float) -> bool:
    app = _qapp()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if until():
            return True
        time.sleep(0.01)
    return False


def test_started_request_waits_for_real_result(monkeypatch):
    orig = ipc.execute_core_action
    try:
        br, win, counter = _bridge_env(job_seconds=0.6)
        monkeypatch.setattr(type(br), "WAIT_TIMEOUT", 0.2)
        _t, box = _call_async(br)
        assert _pump(lambda: "done" in box, 10.0)
        assert "error" not in box
        assert box["result"]["ok"] is True
        assert box["result"]["via"] == "gui_ipc"
        assert counter["ran"] == 1
    finally:
        ipc.execute_core_action = orig


def test_queued_request_times_out_without_running(monkeypatch):
    orig = ipc.execute_core_action
    try:
        br, win, counter = _bridge_env(busy=True)
        monkeypatch.setattr(type(br), "WAIT_TIMEOUT", 0.2)
        _t, box = _call_async(br)
        assert _pump(lambda: "done" in box, 5.0)
        assert isinstance(box.get("error"), ipc.IpcBusyError)
        win.busy = False
        br.drain()
        _pump(lambda: False, 0.4)
        assert counter["ran"] == 0
    finally:
        ipc.execute_core_action = orig


def test_stop_fails_inflight_requests(monkeypatch):
    orig = ipc.execute_core_action
    try:
        br, win, counter = _bridge_env(never_finish=True)
        monkeypatch.setattr(type(br), "WAIT_TIMEOUT", 0.2)
        _t, box = _call_async(br)
        assert _pump(lambda: counter["ran"] == 1, 5.0)
        _pump(lambda: False, 0.35)
        assert "done" not in box
        t0 = time.monotonic()
        br.stop()
        assert _pump(lambda: "done" in box, 2.0)
        assert box["done"] - t0 < 1.0
        assert isinstance(box.get("error"), ipc.IpcUnavailableError)
    finally:
        ipc.execute_core_action = orig
