"""Tests for Local IPC security, stale fallback, live GUI Job bridge, and ProposalsDialog."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import socket
import threading
import time
import uuid

import pytest

from galpanel2.core import artstyle, ipc, proposals, repository, shelf, store
from galpanel2.core.domain import LibraryLocked
from galpanel2.mcp_live import handlers
from galpanel2.ui.proposals_dialog import ProposalsDialog
from galpanel2.ui.window import Window
from test_ui import app, wait, window  # noqa: F401


def _make_ipc_lib(tmp_path: Path):
    src = tmp_path / "Games"
    g1 = src / "IpcGame"
    g1.mkdir(parents=True)
    (g1 / "game.exe").write_bytes(b"MZ" + b"\0" * 512)
    lib_path = tmp_path / "ipc.galdb"
    with store.create_library(str(lib_path)) as lib:
        sid = repository.add_source(lib, str(src))
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                "VALUES(1, ?, 'IPC Game', 'Studio', '', 0, '2024-01-01', '2024-01-01')",
                (str(uuid.uuid4()),),
            )
            c.execute(
                "INSERT INTO copies(id, work_id, source_id, kind, path, path_key, exe_relpath, size_bytes, availability, origin, added_at) "
                "VALUES(10, 1, ?, 'folder', ?, ?, 'game.exe', 514, 'ok', 'scan', '2024-01-01')",
                (sid, str(g1), str(g1).casefold()),
            )
        lib_uuid = lib.uuid
    return lib_path, lib_uuid


def _raw_http(port: int, method: str, path: str, headers: dict, body: bytes | None = None) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
    finally:
        conn.close()


def test_local_ipc_security_checks_and_stale_fallback(tmp_path):
    lib_path, lib_uuid = _make_ipc_lib(tmp_path)
    srv = ipc.LocalIpcServer(
        str(lib_path),
        lib_uuid,
        dispatcher=lambda action, params: {"ok_action": action},
    )
    port = srv.start()
    try:
        good_headers = {
            "Host": f"127.0.0.1:{port}",
            "Authorization": f"Bearer {srv.token}",
            "X-GalPanel-Library-UUID": lib_uuid,
            "Connection": "close",
        }
        st, data = _raw_http(port, "GET", "/v1/ping", good_headers)
        assert st == 200 and data["ok"] is True

        # Wrong token -> 401
        st, _ = _raw_http(port, "GET", "/v1/ping", {**good_headers, "Authorization": "Bearer wrong"})
        assert st == 401

        # Wrong Host (DNS rebinding guard) -> 403
        st, _ = _raw_http(port, "GET", "/v1/ping", {**good_headers, "Host": "evil.example.com"})
        assert st == 403

        # Origin header present (browser CSRF guard) -> 403
        st, _ = _raw_http(port, "GET", "/v1/ping", {**good_headers, "Origin": "http://evil.local"})
        assert st == 403

        # Wrong Library UUID -> 409
        st, _ = _raw_http(port, "GET", "/v1/ping", {**good_headers, "X-GalPanel-Library-UUID": "wrong-uuid"})
        assert st == 409

        # Oversized body (> 1 MiB) -> 413
        big_body = b"x" * (ipc.MAX_IPC_BODY_BYTES + 16)
        st, _ = _raw_http(
            port,
            "POST",
            "/v1/execute",
            {**good_headers, "Content-Length": str(len(big_body))},
            big_body,
        )
        assert st == 413
    finally:
        srv.stop()

    assert not Path(ipc.ipc_path(str(lib_path))).exists()

    # Stale discovery file (dead port) falls back to direct core and cleans up discovery
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
    ipc.write_discovery(str(lib_path), lib_uuid, "127.0.0.1", dead_port, "stale-token")
    router = ipc.WriteRouter(str(lib_path), lib_uuid)
    res = router.execute_action("set_shelf", {"work_id": 1, "category": "日系", "status": "在玩"})
    assert res["via"] == "direct_core"
    assert not Path(ipc.ipc_path(str(lib_path))).exists()


def _run_threaded_with_qt(app, fn):
    holder = {}
    done = threading.Event()

    def worker():
        try:
            holder["result"] = fn()
        except BaseException as exc:
            holder["error"] = exc
        finally:
            done.set()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    deadline = time.monotonic() + 20.0
    while not done.is_set() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert done.is_set(), "Timed out waiting for IPC worker"
    if "error" in holder:
        raise holder["error"]
    return holder["result"]


def test_gui_ipc_bridge_live_write_queue_and_teardown(window, app, tmp_path):
    lib_path, lib_uuid = _make_ipc_lib(tmp_path)
    window.open_library_path(str(lib_path))
    wait(app, window)

    disc_file = Path(ipc.ipc_path(str(lib_path)))
    assert disc_file.is_file()
    disc = ipc.read_discovery(str(lib_path))
    assert disc is not None and disc["library_uuid"] == lib_uuid and disc["port"] == window.ipc_bridge.port

    # Direct external writer must still raise LibraryLocked while GUI holds the lock
    with pytest.raises(LibraryLocked):
        store.open_library(str(lib_path), readonly=False)

    # Tier 1 writes via MCP backend succeed through GUI IPC without LibraryLocked and refresh UI!
    backend = handlers.GalPanelMcpBackend(str(lib_path), write_policy="tiered")

    r1 = _run_threaded_with_qt(
        app,
        lambda: backend.call_tool(
            "update_work_shelf", {"work_id": 1, "category": "同人", "status": "在玩"}
        ),
    )
    wait(app, window)
    payload1 = json.loads(r1["content"][0]["text"])
    assert payload1["mode"] == "direct" and payload1["via"] == "gui_ipc"
    assert window.library_page.shelves[1].category == "同人"
    assert window.library_page.shelves[1].status == "在玩"

    r2 = _run_threaded_with_qt(
        app,
        lambda: backend.call_tool(
            "update_work_tags",
            {
                "work_id": 1,
                "expected_revision": 1,
                "add_tags": ["纯爱"],
                "create_missing": True,
                "default_group": "题材",
            },
        ),
    )
    wait(app, window)
    payload2 = json.loads(r2["content"][0]["text"])
    assert payload2["via"] == "gui_ipc" and payload2["revision"] == 2
    assert any(t.name == "纯爱" for t in window.library_page.tags.values())

    # Busy-queue serialization: start a foreground job, issue IPC write, then let job finish
    started = threading.Event()
    release = threading.Event()

    def busy_task(cancel):
        started.set()
        release.wait(5.0)
        return "done"

    window.run_job("busy test", busy_task, lambda _: None)
    deadline = time.monotonic() + 3.0
    while not started.is_set() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert window.busy

    holder = {}
    done_evt = threading.Event()

    def queued_call():
        holder["res"] = backend.call_tool(
            "update_work_notes",
            {"work_id": 1, "expected_revision": 2, "notes": "queued ok", "mode": "replace"},
        )
        done_evt.set()

    qt_worker = threading.Thread(target=queued_call, daemon=True)
    qt_worker.start()
    time.sleep(0.05)
    app.processEvents()
    release.set()

    deadline = time.monotonic() + 15.0
    while (not done_evt.is_set() or window.pending_jobs) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert done_evt.is_set()
    wait(app, window)
    payload3 = json.loads(holder["res"]["content"][0]["text"])
    assert payload3["via"] == "gui_ipc" and payload3["notes"] == "queued ok"
    assert window.library_page.details[1].notes == "queued ok"

    # Switching back to title screen cleans up .ipc.json
    window.show_title()
    app.processEvents()
    assert not disc_file.exists()


def test_screenshot_mode_never_starts_ipc_and_proposals_dialog_applies(app, tmp_path, monkeypatch):
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(tmp_path / "settings"))
    lib_path, lib_uuid = _make_ipc_lib(tmp_path)

    # 1. Screenshot mode never creates .ipc.json
    shot_win = Window(screenshot_mode=True)
    shot_win.open_library_path(str(lib_path))
    wait(app, shot_win)
    assert shot_win.ipc_bridge.port == 0
    assert not Path(ipc.ipc_path(str(lib_path))).exists()
    shot_win.close()
    app.processEvents()

    # 2. Normal window + ProposalsDialog end-to-end
    win = Window()
    monkeypatch.setattr(win, "notify", lambda text, kind="info": setattr(win, "last_message", text))
    win.show()
    app.processEvents()
    try:
        win.open_library_path(str(lib_path))
        wait(app, win)
        assert win.status.proposals_button.isHidden()

        backend = handlers.GalPanelMcpBackend(str(lib_path), write_policy="tiered")
        res = _run_threaded_with_qt(
            app,
            lambda: backend.call_tool(
                "propose_art_style",
                {
                    "items": [{"work_id": 1, "tags": ["厚涂"]}],
                    "reason": "封面笔触偏向厚涂",
                    "confidence": 0.9,
                },
            ),
        )
        app.processEvents()
        wait(app, win)
        data = json.loads(res["content"][0]["text"])
        assert data["mode"] == "proposal" and data["gui_notified"] is True
        assert win.status.proposals_button.isVisible()
        assert win.status.proposals_button.text() == "AI 建议 (1)"
        assert win.status.height() <= 28

        dlg = ProposalsDialog(win)
        assert len(dlg._rows) == 1
        dlg.apply_selected()
        wait(app, win)
        dlg.close()

        assert win.status.proposals_button.isHidden()
        assert proposals.ProposalStore(str(lib_path), lib_uuid).count_pending() == 0
        assert any(t.name == "厚涂" for t in artstyle.list_art_style_tags(win.lib))
        assert any(t.name == "厚涂" for t in win.library_page.tags.values())
    finally:
        wait(app, win)
        win.close()
        app.processEvents()
