"""LunaTranslator game-list registration (Luna attaches by itself to listed games)."""
from __future__ import annotations

import json

import pytest

from galpanel2.launch import companion as C, luna_games as L
from galpanel2.ui.settings import DEFAULT_TRANSLATOR, normalize_translator

GAME = r"C:\Games\My VN\game.exe"


def read(cfg_dir):
    return json.loads((cfg_dir / L.LIST_FILE).read_text(encoding="utf-8"))


def test_register_creates_list_and_is_idempotent(tmp_path):
    assert L.register_game(str(tmp_path), GAME, "我的作品") == "added"
    data = read(tmp_path)
    uid = data[0][0]
    assert data[1][uid]["gamepath"] == GAME
    assert data[1][uid]["title"] == "我的作品"
    assert data[2] == [None, 1]
    assert L.is_registered(str(tmp_path), GAME)
    assert not L.is_registered(str(tmp_path), r"C:\Games\Other\o.exe")

    assert L.register_game(str(tmp_path), GAME, "x") == "exists"
    assert read(tmp_path)[0] == [uid]
    # first write had no file to back up
    assert not (tmp_path / (L.LIST_FILE + L.BACKUP_SUFFIX)).exists()


def test_register_keeps_user_entries_moves_to_top_and_backs_up_once(tmp_path):
    original = [
        ["u-other", "u-game"],
        {
            "u-other": {"gamepath": r"D:\a\a.exe", "title": "A", "hook": [1]},
            "u-game": {"gamepath": GAME, "title": "mine", "hook": [2]},
        },
        [None, 1, {"games": ["u-other"], "title": "t", "opened": True, "uid": "g"}],
        None,
        {"keep": 1},
    ]
    (tmp_path / L.LIST_FILE).write_text(json.dumps(original), encoding="utf-8")
    assert L.register_game(str(tmp_path), GAME) == "exists"
    data = read(tmp_path)
    assert data[0] == ["u-game", "u-other"]
    assert data[1] == original[1]
    assert data[2] == original[2] and data[4] == {"keep": 1}
    backup = tmp_path / (L.LIST_FILE + L.BACKUP_SUFFIX)
    assert json.loads(backup.read_text(encoding="utf-8")) == original

    L.register_game(str(tmp_path), r"D:\b\b.exe")
    assert json.loads(backup.read_text(encoding="utf-8")) == original  # backup only once


def test_register_fixes_case_only_mismatch(tmp_path):
    data = [["u1"], {"u1": {"gamepath": r"c:\games\my vn\GAME.EXE", "title": "t"}}, [None, 1]]
    (tmp_path / L.LIST_FILE).write_text(json.dumps(data), encoding="utf-8")
    assert not L.is_registered(str(tmp_path), GAME)  # Luna matches paths exactly
    assert L.register_game(str(tmp_path), GAME) == "fixed"
    assert read(tmp_path)[1]["u1"]["gamepath"] == GAME
    assert L.is_registered(str(tmp_path), GAME)


def test_corrupt_list_is_left_untouched(tmp_path):
    (tmp_path / L.LIST_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(L.LunaListError):
        L.register_game(str(tmp_path), GAME)
    assert (tmp_path / L.LIST_FILE).read_text(encoding="utf-8") == "{not json"
    assert not L.is_registered(str(tmp_path), GAME)


def test_userconfig_dir_and_sibling_exes():
    exe = r"C:\Tools\Luna\LunaTranslator.exe"
    assert L.userconfig_dir(exe, "") == r"C:\Tools\Luna\userconfig"
    assert L.userconfig_dir(exe, "--userconfig cfg2") == r"C:\Tools\Luna\cfg2"
    assert L.userconfig_dir(exe, r'--userconfig "D:\luna cfg"') == r"D:\luna cfg"
    paths = L.luna_exe_paths(exe)
    assert paths[0] == exe
    assert r"C:\Tools\Luna\LunaTranslator_admin.exe" in paths
    assert len(paths) == 2


class LunaBackend:
    def __init__(self, *, running=(), registered=False, image=None, fail=None):
        self.running = {p.lower() for p in running}
        self.registered = registered
        self.image = image
        self.fail = fail
        self.calls: list[tuple] = []
        self.spawned: list[tuple] = []

    def is_windows(self):
        return True

    def file_exists(self, path):
        return True

    def monotonic(self):
        return 0.0

    def probe_api(self, port, timeout=0.3):
        return False

    def is_process_running(self, exe_path):
        return exe_path.lower() in self.running

    def spawn_detached(self, exe_path, args, cwd):
        self.spawned.append((exe_path, args, cwd))
        return 99

    def process_image_path(self, pid):
        return self.image

    def luna_register_game(self, cfg_dir, game_path, title):
        if self.fail:
            raise L.LunaListError(self.fail)
        self.calls.append((cfg_dir, game_path, title))
        return "added"

    def luna_is_registered(self, cfg_dir, game_path):
        return self.registered


LUNA = r"C:\Tools\Luna\LunaTranslator.exe"
CFG = {"enabled": True, "exe_path": LUNA}


def test_launch_registers_real_process_path_before_spawn():
    be = LunaBackend(image=r"C:\Games\My VN\Game.exe")
    out = C.CompanionManager(be).ensure_running(
        C.TranslatorConfig.from_dict(CFG), game=C.GameContext(7, r"c:\games\my vn\game.exe", "", "我的作品")
    )
    assert out.status == "launched" and out.ok
    assert be.calls == [(r"C:\Tools\Luna\userconfig", r"C:\Games\My VN\Game.exe", "我的作品")]
    assert "加进了它的游戏列表" in out.message
    assert be.spawned


def test_no_register_when_other_luna_exe_running_or_disabled_or_custom():
    be = LunaBackend(running=[r"C:\Tools\Luna\LunaTranslator_admin.exe"])
    out = C.CompanionManager(be).ensure_running(
        C.TranslatorConfig.from_dict(CFG), game=C.GameContext(7, GAME, "")
    )
    assert out.status == "launched" and be.calls == []
    assert "没有改它的游戏列表" in out.message

    for extra in ({"luna_register": False}, {"tool": "custom"}):
        be = LunaBackend()
        out = C.CompanionManager(be).ensure_running(
            C.TranslatorConfig.from_dict({**CFG, **extra}), game=C.GameContext(7, GAME, "")
        )
        assert out.status == "launched" and be.calls == []
        assert "游戏列表" not in out.message

    be = LunaBackend()
    out = C.CompanionManager(be).ensure_running(C.TranslatorConfig.from_dict(CFG), force_launch=True)
    assert out.status == "launched" and be.calls == []


def test_register_failure_still_launches():
    be = LunaBackend(fail="坏了")
    out = C.CompanionManager(be).ensure_running(
        C.TranslatorConfig.from_dict(CFG), game=C.GameContext(7, GAME, "")
    )
    assert out.status == "launched" and out.ok
    assert "没能把本作加进它的游戏列表" in out.message and be.spawned


def test_reuse_hints_when_game_not_in_list():
    be = LunaBackend(running=[LUNA], registered=False)
    out = C.CompanionManager(be).ensure_running(
        C.TranslatorConfig.from_dict(CFG), game=C.GameContext(7, GAME, "")
    )
    assert out.status == "reused_process"
    assert "关掉 LunaTranslator 再从这里启动一次" in out.message
    assert be.calls == []

    be = LunaBackend(running=[LUNA], registered=True)
    out = C.CompanionManager(be).ensure_running(
        C.TranslatorConfig.from_dict(CFG), game=C.GameContext(7, GAME, "")
    )
    assert "游戏列表" not in out.message


def test_settings_default_on():
    assert DEFAULT_TRANSLATOR["luna_register"] is True
    assert normalize_translator({})["luna_register"] is True
    assert normalize_translator({"luna_register": False})["luna_register"] is False
    assert C.TranslatorConfig.from_dict({}).luna_register is True
