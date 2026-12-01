"""Offscreen Qt tests for Task 3 translation settings, LaunchDialog, Detail, and start_game."""
import json
import os
from pathlib import Path
import time
import uuid

from galpanel2.core import domain as D, engines, launchopts, play, store, translation
from galpanel2.launch import companion, process, tracker as T
from galpanel2.ui.externaldialogs import SettingsDialog
from galpanel2.ui.settings import DEFAULT_TRANSLATOR, Settings
from test_ui import app, library, wait, window  # noqa: F401


def _wait_until(app, predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    assert predicate()


def _add_folder_work(path: Path, folder: Path, title: str = "KiriGame"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Game.exe").write_bytes(b"MZ")
    with store.open_library(str(path)) as lib:
        with lib.transaction() as c:
            wid = c.execute(
                "INSERT INTO works(uuid,title,added_at,updated_at) VALUES(?,?,?,?)",
                (str(uuid.uuid4()), title, D.utc_now(), D.utc_now()),
            ).lastrowid
            cid = c.execute(
                "INSERT INTO copies(work_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                "VALUES(?, 'folder', ?, ?, 'Game.exe', 'ok', 'scan', ?)",
                (wid, str(folder), D.path_key(str(folder)), D.utc_now()),
            ).lastrowid
    return int(wid), int(cid)


def test_settings_translator_defaults_and_dialog_persistence(window, app, tmp_path, monkeypatch):
    # Corrupt JSON gracefully falls back without touching .galdb.
    assert Settings().data["translator"] == DEFAULT_TRANSLATOR
    (tmp_path / "settings" / "settings.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "settings" / "settings.json").write_text(
        json.dumps({"translator": {"enabled": "yes", "tool": "bad", "api_port": 999999}}),
        encoding="utf-8",
    )
    loaded = Settings().data["translator"]
    assert loaded == DEFAULT_TRANSLATOR

    class StubCompanion:
        def inspect(self, cfg):
            return companion.CompanionStatus(
                True, True, True, True, f"程序运行中 · 本地 API {cfg.api_port} 可达"
            )

    window.companion = StubCompanion()
    dlg = SettingsDialog(window)
    dlg.translator_enabled.setChecked(True)
    dlg.translator_tool.setCurrentIndex(dlg.translator_tool.findData("custom"))
    dlg.translator_exe.setText(r"C:\Tools\LunaTranslator.exe")
    dlg.translator_args.setText("--minimized")
    dlg.translator_api_check.setChecked(True)
    dlg.translator_api_port.setValue(2444)
    dlg.translator_auto_launch.setChecked(False)
    dlg.translator_uac.setChecked(True)
    dlg.check_translator()
    wait(app, window)
    _wait_until(app, lambda: "本地 API 2444 可达" in dlg.translator_status.text())
    assert "本地 API 2444 可达" in dlg.translator_status.text()

    dlg.save()
    app.processEvents()
    saved = json.loads((tmp_path / "settings" / "settings.json").read_text(encoding="utf-8"))
    assert saved["translator"] == {
        "enabled": True,
        "tool": "custom",
        "exe_path": r"C:\Tools\LunaTranslator.exe",
        "args": "--minimized",
        "auto_launch": False,
        "api_check": True,
        "api_port": 2444,
        "allow_uac_prompt": True,
        "close_with_game": False,
        "luna_register": True,
    }


def test_launch_dialog_translation_and_detail_update(window, app, library, tmp_path):
    lib_path = library[0]
    game_dir = tmp_path / "Games" / "KrkrSample"
    game_dir.mkdir(parents=True)
    (game_dir / "data.xp3").write_bytes(b"xp3")
    wid, cid = _add_folder_work(lib_path, game_dir, "KrkrSample")

    other_dir = tmp_path / "Games" / "UnityMonoSample"
    (other_dir / "App_Data" / "Managed").mkdir(parents=True)
    (other_dir / "UnityPlayer.dll").write_bytes(b"u")
    (other_dir / "App_Data" / "Managed" / "Assembly-CSharp.dll").write_bytes(b"m")
    (other_dir / "Game.exe").write_bytes(b"MZ")
    with store.open_library(str(lib_path)) as lib:
        with lib.transaction() as c:
            cid2 = c.execute(
                "INSERT INTO copies(work_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                "VALUES(?, 'folder', ?, ?, 'Game.exe', 'ok', 'scan', ?)",
                (wid, str(other_dir), D.path_key(str(other_dir)), D.utc_now()),
            ).lastrowid

    window.open_library_path(str(lib_path), select=wid)
    wait(app, window)
    detail = window.library_page.detail
    assert detail.work.id == wid
    assert "翻译：关闭" in detail.translation_label.text()

    window.launch_settings(wid, cid)
    wait(app, window)
    dlg = window.launch_dialog
    assert "KiriKiri" in dlg.engine_label.text()
    idx = dlg.trans_mode.findData("companion")
    assert idx >= 0
    dlg.trans_mode.setCurrentIndex(idx)
    dlg.trans_note.setText("/HSN123")
    dlg.args.setText("-window")

    # Switch to second copy, edit its mode, then switch back to verify draft retention.
    dlg.copy_box.setCurrentIndex(dlg.copy_box.findData(int(cid2)))
    assert "Unity (Mono)" in dlg.engine_label.text()
    dlg.trans_mode.setCurrentIndex(dlg.trans_mode.findData("guide"))
    dlg.copy_box.setCurrentIndex(dlg.copy_box.findData(cid))
    assert dlg.trans_mode.currentData() == "companion"
    assert dlg.trans_note.text() == "/HSN123"

    dlg.save()
    wait(app, window)
    assert not dlg.isVisible()

    assert "联动翻译伴侣" in detail.translation_label.text()
    assert "/HSN123" in detail.translation_label.text()

    # Persisted in library copy_translation, not polluted with local exe path.
    with store.open_library(str(lib_path), readonly=True) as ro:
        assert translation.get_copy_translation(ro, cid) == translation.CopyTranslation(
            cid, "companion", "/HSN123"
        )
        assert launchopts.get_launch_options(ro, cid).args == "-window"


def test_start_game_companion_coupling_and_timer_isolation(window, app, library, tmp_path, monkeypatch):
    lib_path = library[0]
    g_off = tmp_path / "Games" / "GameOff"
    g_comp = tmp_path / "Games" / "GameComp"
    wid_off, cid_off = _add_folder_work(lib_path, g_off, "GameOff")
    wid_comp, cid_comp = _add_folder_work(lib_path, g_comp, "GameComp")
    with store.open_library(str(lib_path)) as lib:
        translation.set_copy_translation(lib, cid_comp, "companion", "")

    calls = []

    class RecordingCompanion:
        def __init__(self, outcome=None, exc=None):
            self.outcome = outcome
            self.exc = exc

        def ensure_running(self, cfg, *, force_launch=False):
            calls.append((cfg, force_launch))
            if self.exc is not None:
                raise self.exc
            return self.outcome

    class FakeProc:
        pid = 7788

        def alive(self):
            return True

        def release(self):
            pass

    monkeypatch.setattr(process, "launch", lambda spec: FakeProc())
    monkeypatch.setattr(T, "TICK_SECONDS", 0.02)
    monkeypatch.setattr(window, "confirm_stop_tracking", lambda *a: True)

    window.settings.data["translator"] = {
        **DEFAULT_TRANSLATOR,
        "enabled": True,
        "exe_path": r"C:\Tools\LunaTranslator.exe",
    }

    window.open_library_path(str(lib_path), select=wid_off)
    wait(app, window)

    # 1) mode=off must NOT touch companion.
    window.companion = RecordingCompanion(companion.CompanionOutcome("launched", "已独立拉起 LunaTranslator", True))
    window.start_game(wid_off, cid_off)
    wait(app, window)
    assert calls == []
    assert window.tracker is not None
    assert window._stop_tracking("title")
    wait(app, window)

    # 2) mode=companion triggers companion without polluting Job Object or Tracker.
    window.start_game(wid_comp, cid_comp)
    wait(app, window)
    _wait_until(app, lambda: len(calls) == 1 and "LunaTranslator" in window.last_message)
    assert len(calls) == 1
    assert calls[0][0].exe_path == r"C:\Tools\LunaTranslator.exe"
    assert window.tracker is not None
    assert "LunaTranslator" in window.last_message
    assert window._stop_tracking("title")
    wait(app, window)

    # 3) Companion exception / elevation refusal must NOT block game launch or tracking.
    calls.clear()
    window.companion = RecordingCompanion(exc=RuntimeError("boom"))
    window.start_game(wid_comp, cid_comp)
    wait(app, window)
    _wait_until(app, lambda: len(calls) == 1 and "游戏与计时正常运行" in window.last_message)
    assert len(calls) == 1
    assert window.tracker is not None
    assert "游戏与计时正常运行" in window.last_message

    # Closing the panel stops tracking only; companion must never be terminated.
    window.close()
    app.processEvents()
    assert window.tracker is None and not window.isVisible()
