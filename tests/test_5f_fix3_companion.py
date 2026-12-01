"""Tests for T4: translator placeholders, reuse hint, stop_launched, and close_with_game."""
from __future__ import annotations

import uuid

import pytest

from galpanel2.core import domain as D, store, translation
from galpanel2.launch import companion as C, process, tracker as T
from galpanel2.ui.settings import DEFAULT_TRANSLATOR, normalize_translator
from test_ui import app, wait, window  # noqa: F401


class FakeCompanionBackend:
    def __init__(self, *, running: bool = False, api_ok: bool = False, image: str | None = None, uac: bool = False):
        self.running = running
        self.api_ok = api_ok
        self.image = image
        self.uac = uac
        self.spawned: list[tuple[str, str, str]] = []
        self.terminated: list[int] = []
        self.now = 100.0

    def is_windows(self) -> bool:
        return True

    def file_exists(self, path: str) -> bool:
        return True

    def monotonic(self) -> float:
        return self.now

    def probe_api(self, port: int, timeout: float = 0.3) -> bool:
        return self.api_ok

    def is_process_running(self, exe_path: str) -> bool:
        return self.running

    def spawn_detached(self, exe_path: str, args: str, cwd: str) -> int | None:
        if self.uac:
            err = OSError("requires elevation")
            err.winerror = 740
            raise err
        self.spawned.append((exe_path, args, cwd))
        return 4321

    def spawn_elevated(self, exe_path: str, args: str, cwd: str) -> bool:
        self.spawned.append((exe_path, args, cwd))
        return True

    def process_image_path(self, pid: int) -> str | None:
        return self.image

    def terminate_pid(self, pid: int) -> bool:
        self.terminated.append(pid)
        return True


def test_expand_placeholders_and_missing_pid():
    game = C.GameContext(5678, r"C:\Games\My Visual Novel\bin\game.exe", r"C:\Games\My Visual Novel\bin")
    expanded = C.expand_translator_args("--pid={pid} --exe {exe} --dir {exe_dir}", game)
    assert "--pid=5678" in expanded
    assert '"C:\\Games\\My Visual Novel\\bin\\game.exe"' in expanded
    assert '"C:\\Games\\My Visual Novel\\bin"' in expanded

    with pytest.raises(ValueError, match=r"\{pid\}"):
        C.expand_translator_args("--attach {pid}", None)
    with pytest.raises(ValueError, match=r"\{pid\}"):
        C.expand_translator_args("--attach {pid}", C.GameContext(None, r"C:\g.exe", "C:\\"))


def test_ensure_running_placeholders_reuse_and_stop_launched():
    cfg = C.TranslatorConfig.from_dict(
        {
            "enabled": True,
            "exe_path": r"C:\Tools\LunaTranslator.exe",
            "args": "--pid {pid} --exe {exe}",
            "auto_launch": True,
            "close_with_game": True,
        }
    )
    assert cfg.close_with_game is True
    assert C.TranslatorConfig.from_dict({"close_with_game": "yes"}).close_with_game is False
    assert normalize_translator({"close_with_game": True})["close_with_game"] is True
    assert normalize_translator({"close_with_game": 1})["close_with_game"] is False
    assert DEFAULT_TRANSLATOR["close_with_game"] is False

    # Missing pid fails without spawning
    be = FakeCompanionBackend()
    out_fail = C.CompanionManager(backend=be).ensure_running(cfg, game=None)
    assert not out_fail.ok and out_fail.status == "failed" and not be.spawned
    assert "{pid}" in out_fail.message

    # Launch with game context replaces placeholders
    game = C.GameContext(9001, r"D:\Gal Space\main.exe", r"D:\Gal Space")
    be2 = FakeCompanionBackend()
    out_ok = C.CompanionManager(backend=be2).ensure_running(cfg, game=game)
    assert out_ok.ok and out_ok.status == "launched" and out_ok.pid == 4321
    assert "--pid 9001" in be2.spawned[0][1]
    assert '"D:\\Gal Space\\main.exe"' in be2.spawned[0][1]

    # Reuse process / API / cooldown warns game info was not forwarded
    be_proc = FakeCompanionBackend(running=True)
    out_proc = C.CompanionManager(backend=be_proc).ensure_running(cfg, game=game)
    assert out_proc.ok and not be_proc.spawned
    assert "翻译伴侣已在运行，本局游戏信息没有传给它" in out_proc.message

    cfg_api = C.TranslatorConfig.from_dict(
        {
            "enabled": True,
            "exe_path": r"C:\Tools\LunaTranslator.exe",
            "args": "--pid {pid}",
            "api_check": True,
            "api_port": 2333,
        }
    )
    be_api = FakeCompanionBackend(api_ok=True)
    out_api = C.CompanionManager(backend=be_api).ensure_running(cfg_api, game=game)
    assert out_api.ok and not be_api.spawned
    assert "翻译伴侣已在运行，本局游戏信息没有传给它" in out_api.message

    # stop_launched verifies image path
    be_mismatch = FakeCompanionBackend(image=r"C:\Windows\System32\notepad.exe")
    assert C.CompanionManager(backend=be_mismatch).stop_launched(4321, r"C:\Tools\LunaTranslator.exe") is False
    assert be_mismatch.terminated == []

    be_none = FakeCompanionBackend(image=None)
    assert C.CompanionManager(backend=be_none).stop_launched(4321, r"C:\Tools\LunaTranslator.exe") is False
    assert be_none.terminated == []

    be_match = FakeCompanionBackend(image=r"c:/tools/lunatranslator.exe")
    assert C.CompanionManager(backend=be_match).stop_launched(4321, r"C:\Tools\LunaTranslator.exe") is True
    assert be_match.terminated == [4321]


def test_window_close_with_game_behavior(window, app, tmp_path, monkeypatch):
    game_dir = tmp_path / "Games" / "G1"
    game_dir.mkdir(parents=True)
    (game_dir / "Game.exe").write_bytes(b"MZ")
    db_path = tmp_path / "comp_win.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(1,?,?,?,?)",
                (str(uuid.uuid4()), "CompGame", D.utc_now(), D.utc_now()),
            )
            c.execute(
                "INSERT INTO copies(id,work_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                "VALUES(10,1,'folder',?,?,'Game.exe','ok','scan',?)",
                (str(game_dir), str(game_dir).casefold(), D.utc_now()),
            )
        translation.set_copy_translation(lib, 10, "companion", "")

    class FakeProc:
        def __init__(self, alive_flag):
            self.pid = 7788
            self._alive = alive_flag

        def alive(self):
            return self._alive[0]

        def release(self):
            pass

    alive_flag = [True]
    monkeypatch.setattr(T, "TICK_SECONDS", 0.02)
    monkeypatch.setattr(process, "launch", lambda spec: FakeProc(alive_flag))
    monkeypatch.setattr(
        window.library_page.detail, "update_start", window.library_page.detail.update_start
    )

    # Make resolve_launch succeed with Windows-shaped path on Mac too
    from galpanel2.core import launchopts

    spec = launchopts.LaunchSpec(1, 10, r"C:\Games\My Game\Game.exe", "", r"C:\Games\My Game")
    monkeypatch.setattr(launchopts, "resolve_launch", lambda _lib, _cid: spec)

    window.open_library_path(str(db_path), select=1)
    wait(app, window)

    def spin_until(pred, timeout=5.0):
        import time

        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            app.processEvents()
            if pred():
                return
            time.sleep(0.01)
        assert pred()

    # 1) close_with_game=False -> stop_launched is NOT called on game exit
    be1 = FakeCompanionBackend(image=r"C:\Tools\Luna.exe")
    window.companion = C.CompanionManager(backend=be1)
    window.settings.data["translator"] = {
        **DEFAULT_TRANSLATOR,
        "enabled": True,
        "exe_path": r"C:\Tools\Luna.exe",
        "args": "--pid {pid}",
        "close_with_game": False,
    }
    alive_flag[0] = True
    window.start_game(1, 10)
    spin_until(lambda: bool(be1.spawned) and window.tracker is not None)
    assert "--pid 7788" in be1.spawned[0][1]
    alive_flag[0] = False
    spin_until(lambda: window.tracker is None)
    wait(app, window)
    assert be1.terminated == []

    # 2) close_with_game=True -> stop_launched IS called when game exits naturally
    be2 = FakeCompanionBackend(image=r"C:\Tools\Luna.exe")
    window.companion = C.CompanionManager(backend=be2)
    window.settings.data["translator"] = {
        **DEFAULT_TRANSLATOR,
        "enabled": True,
        "exe_path": r"C:\Tools\Luna.exe",
        "args": "--pid {pid}",
        "close_with_game": True,
    }
    alive_flag[0] = True
    window.start_game(1, 10)
    spin_until(lambda: bool(be2.spawned) and window.tracker is not None and window.tracker in window._launched_companion)
    alive_flag[0] = False
    spin_until(lambda: window.tracker is None and be2.terminated == [4321])
    wait(app, window)

    # 3) Reused process with close_with_game=True -> NOT terminated
    be3 = FakeCompanionBackend(running=True, image=r"C:\Tools\Luna.exe")
    window.companion = C.CompanionManager(backend=be3)
    alive_flag[0] = True
    window.start_game(1, 10)
    spin_until(lambda: window.tracker is not None and "没有传" in window.last_message)
    alive_flag[0] = False
    spin_until(lambda: window.tracker is None)
    wait(app, window)
    assert be3.terminated == []

    # 4) UAC-launched with close_with_game=True -> NOT terminated
    be4 = FakeCompanionBackend(uac=True, image=r"C:\Tools\Luna.exe")
    window.companion = C.CompanionManager(backend=be4)
    window.settings.data["translator"]["allow_uac_prompt"] = True
    alive_flag[0] = True
    window.start_game(1, 10)
    spin_until(lambda: window.tracker is not None and bool(be4.spawned))
    alive_flag[0] = False
    spin_until(lambda: window.tracker is None)
    wait(app, window)
    assert be4.terminated == []
