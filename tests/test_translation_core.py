"""Core & launch tests for engine detection, copy_translation, and CompanionManager."""
import os
from pathlib import Path
import socket
import sqlite3
import time
import uuid

import pytest

from galpanel2.core import domain as D, engines, launchopts, merge, play, store, translation
from galpanel2.launch import companion, process, tracker as T


def _seed_work(lib, folder: Path, work_id: int = 1, copy_id: int = 1, kind: str = "folder"):
    with lib.transaction() as c:
        c.execute(
            "INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(?,?,?,?,?)",
            (work_id, str(uuid.uuid4()), f"Work {work_id}", D.utc_now(), D.utc_now()),
        )
        c.execute(
            "INSERT INTO copies(id,work_id,kind,path,path_key,exe_relpath,origin,added_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                copy_id,
                work_id,
                kind,
                str(folder),
                D.path_key(str(folder)),
                "Game.exe" if kind == "folder" else None,
                "scan",
                D.utc_now(),
            ),
        )


def test_engine_detection_and_readonly_guarantee(tmp_path):
    assert engines.detect_engine(None).key == "unknown"
    assert engines.detect_engine(tmp_path / "does_not_exist").key == "unknown"

    empty = tmp_path / "empty"
    empty.mkdir()
    assert engines.detect_engine(empty).key == "unknown"

    # Unity Mono
    mono = tmp_path / "mono_game"
    (mono / "MyGame_Data" / "Managed").mkdir(parents=True)
    (mono / "UnityPlayer.dll").write_bytes(b"u")
    (mono / "MyGame_Data" / "Managed" / "Assembly-CSharp.dll").write_bytes(b"m")
    before = sorted(p.relative_to(mono).as_posix() for p in mono.rglob("*"))
    info = engines.detect_engine(mono)
    assert info.key == "unity_mono"
    assert info.recommended_mode == "guide"
    assert sorted(p.relative_to(mono).as_posix() for p in mono.rglob("*")) == before

    # Unity IL2CPP
    il2cpp = tmp_path / "il2cpp_game"
    (il2cpp / "Game_Data" / "il2cpp_data").mkdir(parents=True)
    (il2cpp / "UnityPlayer.dll").write_bytes(b"u")
    (il2cpp / "GameAssembly.dll").write_bytes(b"i")
    assert engines.detect_engine(il2cpp).key == "unity_il2cpp"

    # Ren'Py
    renpy = tmp_path / "renpy_game"
    (renpy / "game").mkdir(parents=True)
    (renpy / "game" / "archive.rpa").write_bytes(b"r")
    assert engines.detect_engine(renpy).key == "renpy"

    # KiriKiri
    krkr = tmp_path / "krkr_game"
    krkr.mkdir()
    (krkr / "data.xp3").write_bytes(b"k")
    info_kr = engines.detect_engine(krkr)
    assert info_kr.key == "kirikiri"
    assert info_kr.recommended_mode == "companion"

    # RPG Maker MV / MZ / VX Ace
    mv = tmp_path / "mv_game"
    (mv / "www" / "js").mkdir(parents=True)
    (mv / "www" / "js" / "rpg_core.js").write_text("mv", encoding="utf-8")
    assert engines.detect_engine(mv).key == "rpgm_mv"

    mz = tmp_path / "mz_game"
    (mz / "js").mkdir(parents=True)
    (mz / "js" / "rmmz_core.js").write_text("mz", encoding="utf-8")
    assert engines.detect_engine(mz).key == "rpgm_mz"

    ace = tmp_path / "ace_game"
    ace.mkdir()
    (ace / "Game.rgss3a").write_bytes(b"a")
    assert engines.detect_engine(ace).key == "rpgm_ace"

    # Artemis, BGI, CatSystem2, YU-RIS, WOLF, Tyrano
    art = tmp_path / "art"
    art.mkdir()
    (art / "root.pfs").write_bytes(b"p")
    assert engines.detect_engine(art).key == "artemis"

    bgi = tmp_path / "bgi"
    bgi.mkdir()
    (bgi / "BGI.exe").write_bytes(b"b")
    assert engines.detect_engine(bgi).key == "bgi"

    cs2 = tmp_path / "cs2"
    cs2.mkdir()
    (cs2 / "config.int").write_bytes(b"c")
    assert engines.detect_engine(cs2).key == "catsystem2"

    yuris = tmp_path / "yuris"
    yuris.mkdir()
    (yuris / "pac.ypf").write_bytes(b"y")
    assert engines.detect_engine(yuris).key == "yuris"

    wolf = tmp_path / "wolf"
    (wolf / "Data").mkdir(parents=True)
    (wolf / "Data" / "data.wolf").write_bytes(b"w")
    assert engines.detect_engine(wolf).key == "wolf"

    tyrano = tmp_path / "tyrano"
    (tyrano / "resources" / "app" / "tyrano").mkdir(parents=True)
    assert engines.detect_engine(tyrano).key == "tyrano"


def test_engine_detection_skips_symlinks(tmp_path):
    target = tmp_path / "external_krkr"
    target.mkdir()
    (target / "data.xp3").write_bytes(b"x")
    game_dir = tmp_path / "safe_dir"
    game_dir.mkdir()
    try:
        os.symlink(target, game_dir / "linked", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks require privilege on this Windows host")
    assert engines.detect_engine(game_dir).key == "unknown"


def test_copy_translation_crud_readonly_and_merge(tmp_path):
    db_path = tmp_path / "src.galdb"
    game_dir = tmp_path / "Games" / "Alpha"
    game_dir.mkdir(parents=True)
    (game_dir / "Game.exe").write_bytes(b"MZ")
    archive_file = tmp_path / "Games" / "Beta.zip"
    archive_file.write_bytes(b"PK")

    with store.create_library(str(db_path)) as lib:
        _seed_work(lib, game_dir, work_id=1, copy_id=1, kind="folder")
        _seed_work(lib, archive_file, work_id=2, copy_id=2, kind="archive")
        assert translation.list_copy_translations(lib) == {}
        assert translation.get_copy_translation(lib, 1) == translation.CopyTranslation(1, "off", "")

    # Read-only open on DB without copy_translation table must NOT modify bytes.
    before = db_path.read_bytes()
    with store.open_library(str(db_path), readonly=True) as ro:
        assert ro.schema_version == 6
        assert translation.list_copy_translations(ro) == {}
        assert translation.get_copy_translation(ro, 1) == translation.CopyTranslation(1, "off", "")
    assert db_path.read_bytes() == before

    with store.open_library(str(db_path)) as lib:
        with pytest.raises(KeyError):
            translation.get_copy_translation(lib, 999)
        with pytest.raises(ValueError):
            translation.set_copy_translation(lib, 1, "bad_mode", "")
        with pytest.raises(ValueError):
            translation.set_copy_translation(lib, 1, "companion", "a\0b")
        with pytest.raises(ValueError):
            translation.set_copy_translation(lib, 1, "companion", "x" * 501)
        with pytest.raises(ValueError):
            translation.set_copy_translation(lib, 2, "companion", "")

        saved = translation.set_copy_translation(lib, 1, "companion", "  /HS12  ")
        assert saved == translation.CopyTranslation(1, "companion", "/HS12")
        assert translation.get_copy_translation(lib, 1) == saved
        assert translation.list_copy_translations(lib) == {1: saved}
        with lib.connection() as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 6

    # Merge preserves copy_translation onto new copies.
    dst_path = tmp_path / "dst.galdb"
    with store.create_library(str(dst_path)) as dst:
        res = merge.merge_library(dst, str(db_path))
        assert res.works_created == 2
        merged_map = translation.list_copy_translations(dst)
        assert len(merged_map) == 1
        row = next(iter(merged_map.values()))
        assert (row.mode, row.note) == ("companion", "/HS12")

    # Resetting back to off with empty note removes the row cleanly.
    with store.open_library(str(db_path)) as lib:
        cleared = translation.set_copy_translation(lib, 1, "off", "  ")
        assert cleared == translation.CopyTranslation(1, "off", "")
        assert translation.list_copy_translations(lib) == {}


class _FakeBackend:
    def __init__(self, *, windows=True, exists=True, running=False, api_ok=False):
        self.windows = windows
        self.exists = exists
        self.running = running
        self.api_ok = api_ok
        self.now = 100.0
        self.spawn_calls = []
        self.uac_calls = []
        self.spawn_exc = None
        self.uac_exc = None

    def is_windows(self):
        return self.windows

    def file_exists(self, path):
        return self.exists

    def monotonic(self):
        return self.now

    def probe_api(self, port, timeout=0.3):
        return self.api_ok

    def is_process_running(self, exe_path):
        return self.running

    def spawn_detached(self, exe_path, args, cwd):
        if self.spawn_exc is not None:
            raise self.spawn_exc
        self.spawn_calls.append((exe_path, args, cwd))
        return 4321

    def spawn_elevated(self, exe_path, args, cwd):
        if self.uac_exc is not None:
            raise self.uac_exc
        self.uac_calls.append((exe_path, args, cwd))
        return True


def test_companion_manager_reuse_cooldown_and_uac():
    cfg = companion.TranslatorConfig(
        enabled=True,
        tool="luna",
        exe_path=r"C:\Tools\LunaTranslator\LunaTranslator.exe",
        args="--silent",
        auto_launch=True,
        api_check=True,
        api_port=2333,
        allow_uac_prompt=False,
    )

    # Disabled
    be = _FakeBackend()
    mgr = companion.CompanionManager(be, cooldown_seconds=3.0)
    assert mgr.ensure_running(companion.TranslatorConfig(enabled=False)).status == "disabled"
    assert mgr.ensure_running(companion.TranslatorConfig(enabled=True, exe_path="")).status == "unconfigured"

    # Missing exe / non-Windows
    be.exists = False
    assert mgr.ensure_running(cfg).status == "missing_exe"
    be.exists = True
    be.windows = False
    assert mgr.ensure_running(cfg).status == "unsupported_os"

    # API reuse
    be.windows = True
    be.api_ok = True
    out = mgr.ensure_running(cfg)
    assert out.status == "reused_api" and out.ok and not be.spawn_calls

    # Process reuse
    be.api_ok = False
    be.running = True
    out = mgr.ensure_running(cfg)
    assert out.status == "reused_process" and out.ok and not be.spawn_calls

    # Fresh launch + cooldown deduplication
    be.running = False
    out1 = mgr.ensure_running(cfg)
    assert out1.status == "launched" and out1.pid == 4321 and len(be.spawn_calls) == 1
    out2 = mgr.ensure_running(cfg)
    assert out2.status == "reused_cooldown" and len(be.spawn_calls) == 1
    be.now += 5.0
    out3 = mgr.ensure_running(cfg)
    assert out3.status == "launched" and len(be.spawn_calls) == 2

    # Elevation 740 refused vs UAC prompt vs UAC cancelled
    be.now += 5.0
    err740 = OSError("elevation required")
    err740.winerror = 740
    be.spawn_exc = err740
    out_refused = mgr.ensure_running(cfg)
    assert out_refused.status == "elevation_required" and not out_refused.ok and not be.uac_calls

    cfg_uac = companion.TranslatorConfig(
        enabled=True,
        exe_path=cfg.exe_path,
        auto_launch=True,
        allow_uac_prompt=True,
    )
    out_uac = mgr.ensure_running(cfg_uac)
    assert out_uac.status == "launched_uac" and out_uac.ok and len(be.uac_calls) == 1

    be.now += 5.0
    be.uac_exc = companion.ElevationCancelled("cancelled")
    out_cancel = mgr.ensure_running(cfg_uac)
    assert out_cancel.status == "uac_cancelled" and not out_cancel.ok


def test_system_backend_probe_api_loopback():
    be = companion.SystemCompanionBackend()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert be.probe_api(port, timeout=0.5) is True
    finally:
        srv.close()
    assert be.probe_api(port, timeout=0.2) is False


def test_tracker_isolation_from_companion(lib, tmp_path, monkeypatch):
    folder = tmp_path / "Game"
    folder.mkdir()
    (folder / "Game.exe").write_bytes(b"MZ")
    _seed_work(lib, folder, work_id=1, copy_id=1, kind="folder")
    translation.set_copy_translation(lib, 1, "companion", "")
    spec = launchopts.resolve_launch(lib, 1)

    class FakeProc:
        pid = 9001

        def alive(self):
            return True

        def release(self):
            pass

    monkeypatch.setattr(process, "launch", lambda s: FakeProc())
    monkeypatch.setattr(T, "TICK_SECONDS", 0.02)
    ended = []
    tr = T.Tracker(lib, spec, on_end=ended.append)
    tr.start()
    time.sleep(0.08)
    tr.stop()
    tr.join(3)
    assert ended and ended[0].end_reason == "panel_closed"
    assert play.playtime(lib, 1).total_seconds == ended[0].seconds
