"""Tests for multiplay (running multiple different works concurrently)."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
import uuid

import pytest

from galpanel2.core import domain as D, launchopts, merge, play, store, translation
from galpanel2.launch import companion as C, process, tracker as T
from galpanel2.ui import tidy as ui_tidy, window as window_module
from galpanel2.ui.settings import DEFAULT_TRANSLATOR
from test_ui import app, wait, window  # noqa: F401


def _seed_works(lib, titles=("作品甲", "作品乙", "作品丙")):
    ids = []
    now = D.utc_now()
    with lib.transaction() as c:
        for i, title in enumerate(titles, 1):
            wid = c.execute(
                "INSERT INTO works(uuid,title,developer,notes,hidden,added_at,updated_at) "
                "VALUES(?,?,?,'',0,?,?)",
                (str(uuid.uuid4()), title, "", now, now),
            ).lastrowid
            path = rf"C:\Games\Game{i}"
            c.execute(
                "INSERT INTO copies(work_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                "VALUES(?,'folder',?,?,'Game.exe','ok','scan',?)",
                (wid, path, D.path_key(path), now),
            )
            ids.append(wid)
    return ids


def _play_indexes(db_path):
    with sqlite3.connect(str(db_path)) as c:
        return {
            r[0]: (r[1] or "")
            for r in c.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='play_sessions'"
            )
        }


def _spin_until(app, pred, timeout=5.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return
        time.sleep(0.01)
    assert pred()


def test_two_works_run_concurrently(lib):
    w1, w2 = _seed_works(lib, ("Alpha", "Beta"))
    s1 = play.start_session(lib, w1, None)
    s2 = play.start_session(lib, w2, None)
    assert s1 != s2
    play.checkpoint_session(lib, s1, 45)
    play.checkpoint_session(lib, s2, 90)
    r1 = play.end_session(lib, s1, 120, "exited")
    r2 = play.end_session(lib, s2, 300, "panel_closed")
    assert r1.seconds == 120 and r1.state == "closed"
    assert r2.seconds == 300 and r2.state == "closed"
    assert play.playtime(lib, w1).total_seconds == 120
    assert play.playtime(lib, w2).total_seconds == 300


def test_same_work_twice_rejected(lib):
    w1, w2 = _seed_works(lib, ("Alpha", "Beta"))
    s1 = play.start_session(lib, w1, None)
    s2 = play.start_session(lib, w2, None)
    with pytest.raises(D.SessionActive):
        play.start_session(lib, w1, None)
    play.end_session(lib, s1, 10, "exited")
    play.end_session(lib, s2, 20, "exited")
    s1_again = play.start_session(lib, w1, None)
    assert s1_again != s1


def test_old_library_index_migrated(tmp_path):
    db_path = tmp_path / "old.galdb"
    with store.create_library(str(db_path)) as lib:
        w1, w2 = _seed_works(lib, ("OldA", "OldB"))

    c = sqlite3.connect(str(db_path))
    try:
        c.execute(f"DROP INDEX IF EXISTS {play.NEW_RUNNING_INDEX}")
        c.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {play.OLD_RUNNING_INDEX} "
            "ON play_sessions(state) WHERE state = 'running'"
        )
        c.commit()
    finally:
        c.close()

    before = db_path.read_bytes()
    with store.open_library(str(db_path), readonly=True):
        pass
    assert db_path.read_bytes() == before
    assert play.OLD_RUNNING_INDEX in _play_indexes(db_path)

    with store.open_library(str(db_path)) as lib:
        idx = _play_indexes(db_path)
        assert play.OLD_RUNNING_INDEX not in idx
        assert play.NEW_RUNNING_INDEX in idx
        s1 = play.start_session(lib, w1, None)
        s2 = play.start_session(lib, w2, None)
        play.end_session(lib, s1, 5, "exited")
        play.end_session(lib, s2, 8, "exited")

    # Idempotent second open and duplicate-running cleanup before index creation.
    with sqlite3.connect(str(db_path)) as c:
        c.execute(f"DROP INDEX IF EXISTS {play.NEW_RUNNING_INDEX}")
        now = D.utc_now()
        c.execute(
            "INSERT INTO play_sessions(work_id,copy_id,kind,state,local_day,started_at,last_beat_at,seconds) "
            "VALUES(?,NULL,'tracked','running','2026-01-01',?,?,11)",
            (w1, now, now),
        )
        c.execute(
            "INSERT INTO play_sessions(work_id,copy_id,kind,state,local_day,started_at,last_beat_at,seconds) "
            "VALUES(?,NULL,'tracked','running','2026-01-01',?,?,22)",
            (w1, now, now),
        )
        c.commit()

    with store.open_library(str(db_path)) as lib:
        assert play.NEW_RUNNING_INDEX in _play_indexes(db_path)
        with lib.connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM play_sessions WHERE state='running'").fetchone()[0] == 0


def _open_two_work_window(window, app, tmp_path, monkeypatch, *, companion_mode="off"):
    db_path = tmp_path / "win.galdb"
    with store.create_library(str(db_path)) as lib:
        w1, w2 = _seed_works(lib, ("千恋万花", "魔女的夜宴"))
        with lib.connection() as c:
            c1 = c.execute("SELECT id FROM copies WHERE work_id=?", (w1,)).fetchone()[0]
            c2 = c.execute("SELECT id FROM copies WHERE work_id=?", (w2,)).fetchone()[0]
        if companion_mode != "off":
            translation.set_copy_translation(lib, c1, companion_mode, "")
            translation.set_copy_translation(lib, c2, companion_mode, "")

    specs = {
        w1: launchopts.LaunchSpec(w1, c1, rf"C:\Games\Game1\Game.exe", "", r"C:\Games\Game1"),
        w2: launchopts.LaunchSpec(w2, c2, rf"C:\Games\Game2\Game.exe", "", r"C:\Games\Game2"),
    }
    copy_map = {w1: c1, w2: c2}
    monkeypatch.setattr(window_module.launchopts, "default_copy", lambda _lib, wid: copy_map[wid])
    monkeypatch.setattr(window_module.launchopts, "resolve_launch", lambda _lib, cid: specs[w1 if cid == c1 else w2])
    window.open_library_path(str(db_path), select=w1)
    wait(app, window)
    return db_path, (w1, w2), (c1, c2)


def _install_fake_tracker(monkeypatch):
    created = {}

    class FakeTracker:
        def __init__(self, lib, spec, *, on_tick=None, on_end=None):
            self.lib = lib
            self.spec = spec
            self.work_id = spec.work_id
            self.copy_id = spec.copy_id
            self.on_tick = on_tick
            self.on_end = on_end
            self.seconds = 0
            self.alive = True
            self.stop_calls = 0
            self.title = ""
            self.process = SimpleNamespace(pid=1000 + self.work_id)
            self._thread = SimpleNamespace(is_alive=lambda: self.alive)
            created[self.work_id] = self

        def start(self):
            pass

        def tick(self, seconds):
            self.seconds = seconds
            self.on_tick(seconds)

        def stop(self):
            self.stop_calls += 1

        def join(self, timeout=None):
            if self.stop_calls > 0 and self.alive:
                self.finish(self.seconds)

        def finish(self, seconds=None, *, reason="exited"):
            if seconds is not None:
                self.seconds = seconds
            self.alive = False
            self.on_end(SimpleNamespace(seconds=self.seconds, end_reason=reason))

    monkeypatch.setattr(window_module, "Tracker", FakeTracker)
    return created


def test_window_starts_second_game(window, app, tmp_path, monkeypatch):
    try:
        _db_path, (w1, w2), _ = _open_two_work_window(window, app, tmp_path, monkeypatch)
        created = _install_fake_tracker(monkeypatch)

        window.start_game(w1)
        wait(app, window)
        assert len(window.trackers) == 1
        assert window.library_page.detail.start_button.text() == "游戏中"
        assert not window.library_page.detail.start_button.isEnabled()

        window.library_page.select_work(w2)
        assert window.library_page.detail.start_button.text() == "▶ 开始游戏"
        assert window.library_page.detail.start_button.isEnabled()

        window.start_game(w2)
        wait(app, window)
        assert set(window.trackers) == {w1, w2}
        assert window.tracker is created[w2]
        assert not window.library_page.detail.start_button.isEnabled()

        window.start_game(w1)
        app.processEvents()
        assert len(window.trackers) == 2
        assert "已经在运行了" in window.last_message
    finally:
        window.trackers.clear()


def test_window_end_one_keeps_other(window, app, tmp_path, monkeypatch):
    try:
        _db_path, (w1, w2), _ = _open_two_work_window(window, app, tmp_path, monkeypatch)
        created = _install_fake_tracker(monkeypatch)

        window.start_game(w1)
        wait(app, window)
        window.start_game(w2)
        wait(app, window)

        created[w1].tick(65)
        created[w2].tick(125)
        _spin_until(app, lambda: "2 部" in window.status.playing.text())
        assert "千恋万花" in window.status.playing.toolTip()
        assert "魔女的夜宴" in window.status.playing.toolTip()

        created[w1].finish(65)
        _spin_until(app, lambda: list(window.trackers) == [w2])
        wait(app, window)
        assert window.tracker is created[w2]
        assert window.status.playing.isVisible()
        assert "魔女的夜宴" in window.status.playing.text()
        assert "千恋万花" in window.last_message
    finally:
        window.trackers.clear()


def test_window_close_stops_all(window, app, tmp_path, monkeypatch):
    try:
        db_path, (w1, w2), (c1, c2) = _open_two_work_window(window, app, tmp_path, monkeypatch)

        class FakeProc:
            def __init__(self, pid):
                self.pid = pid

            def alive(self):
                return True

            def release(self):
                pass

        monkeypatch.setattr(T, "TICK_SECONDS", 0.02)
        monkeypatch.setattr(process, "launch", lambda spec: FakeProc(2000 + spec.work_id))

        window.start_game(w1, c1)
        wait(app, window)
        window.start_game(w2, c2)
        wait(app, window)
        assert set(window.trackers) == {w1, w2}
        sids = [t.session_id for t in window.trackers.values()]
        assert all(sid is not None for sid in sids)

        confirms = []
        monkeypatch.setattr(window, "confirm_stop_tracking", lambda title, action: confirms.append((title, action)) or True)
        assert window._stop_tracking("close")
        assert len(confirms) == 1
        assert "千恋万花" in confirms[0][0] and "魔女的夜宴" in confirms[0][0]
        assert confirms[0][1] == "close"
        assert window.trackers == {}
        assert not window.status.playing.isVisible()

        with store.open_library(str(db_path), readonly=True) as ro:
            for sid in sids:
                assert play.get_session(ro, sid).state == "closed"
    finally:
        monkeypatch.setattr(window, "confirm_stop_tracking", lambda *a: True)
        window._stop_tracking("close")


def test_companion_kept_while_other_game_runs(window, app, tmp_path, monkeypatch):
    try:
        _db_path, (w1, w2), (c1, c2) = _open_two_work_window(
            window, app, tmp_path, monkeypatch, companion_mode="companion"
        )

        class MultiBackend:
            def __init__(self):
                self.spawned = []
                self.terminated = []
                self.running = False
                self.now = 100.0

            def is_windows(self):
                return True

            def file_exists(self, path):
                return True

            def monotonic(self):
                return self.now

            def probe_api(self, port, timeout=0.3):
                return False

            def is_process_running(self, exe_path):
                return self.running

            def spawn_detached(self, exe_path, args, cwd):
                self.spawned.append((exe_path, args, cwd))
                self.running = True
                return 4321

            def process_image_path(self, pid):
                return r"C:\Tools\Luna.exe"

            def luna_register_game(self, cfg_dir, game_path, title):
                return "added"

            def luna_is_registered(self, cfg_dir, game_path):
                return True

            def terminate_pid(self, pid):
                self.terminated.append(pid)
                self.running = False
                return True

        backend = MultiBackend()
        window.companion = C.CompanionManager(backend=backend)
        window.settings.data["translator"] = {
            **DEFAULT_TRANSLATOR,
            "enabled": True,
            "exe_path": r"C:\Tools\Luna.exe",
            "args": "",
            "close_with_game": True,
        }

        created = _install_fake_tracker(monkeypatch)
        window.start_game(w1, c1)
        _spin_until(app, lambda: len(backend.spawned) == 1 and w1 in window.trackers and created[w1] in window._launched_companion)

        window.start_game(w2, c2)
        _spin_until(app, lambda: w2 in window.trackers and created[w2] in window._launched_companion)
        assert len(backend.spawned) == 1

        created[w1].finish(30)
        _spin_until(app, lambda: w1 not in window.trackers)
        wait(app, window)
        app.processEvents()
        assert backend.terminated == []

        created[w2].finish(45)
        _spin_until(app, lambda: w2 not in window.trackers and backend.terminated == [4321])
        wait(app, window)
    finally:
        window.trackers.clear()


def test_merge_library_per_work_running(tmp_path):
    dst_path = tmp_path / "dst.galdb"
    src_path = tmp_path / "src.galdb"
    now = D.utc_now()
    with store.create_library(str(dst_path)) as dst, store.create_library(str(src_path)) as src:
        with dst.transaction() as c:
            c.execute("INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(1,?,'DstGame',?,?)",
                      (str(uuid.uuid4()), now, now))
            c.execute("INSERT INTO external_links(work_id,site,site_id,bound_at) VALUES(1,'vndb','v100',?)", (now,))
        with src.transaction() as c:
            c.execute("INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(1,?,'SrcSame',?,?)",
                      (str(uuid.uuid4()), now, now))
            c.execute("INSERT INTO external_links(work_id,site,site_id,bound_at) VALUES(1,'vndb','v100',?)", (now,))
            c.execute("INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(2,?,'SrcOther',?,?)",
                      (str(uuid.uuid4()), now, now))
        play.start_session(dst, 1, None)
        play.start_session(src, 1, None)
        play.start_session(src, 2, None)

        res = merge.merge_library(dst, str(src_path))
        assert res.works_created == 1
        with dst.connection() as c:
            states = c.execute(
                "SELECT work_id, state FROM play_sessions ORDER BY id"
            ).fetchall()
        assert [(r[0], r[1]) for r in states] == [(1, "running"), (1, "recovered"), (2, "running")]


def test_tidy_someone_playing_per_work(lib):
    w1, w2 = _seed_works(lib, ("Playing", "Idle"))
    play.start_session(lib, w1, None)
    assert ui_tidy._someone_playing(lib, [w1])
    assert ui_tidy._someone_playing(lib, [w1, w2])
    assert not ui_tidy._someone_playing(lib, [w2])
    assert ui_tidy._someone_playing(lib)
    assert "Playing" in ui_tidy._playing_error(lib, [w1])


def test_remove_work_blocks_only_playing_work(window, app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    try:
        _db_path, (w1, w2), _ = _open_two_work_window(window, app, tmp_path, monkeypatch)
        _install_fake_tracker(monkeypatch)
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

        window.start_game(w1)
        wait(app, window)

        window.remove_work(w1)
        assert "正在游玩" in window.last_message
        assert w1 in window.library_page.details

        window.remove_work(w2)
        wait(app, window)
        assert w2 not in window.library_page.details
    finally:
        window.trackers.clear()
