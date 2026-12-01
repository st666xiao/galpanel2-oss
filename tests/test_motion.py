"""Tests for dynamic motion poster playback, layout math, settings, and library operations."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import random
import shutil
import time
import uuid

import pytest
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from galpanel2.core import domain as D, legacy, merge, repository as repo, shelf, store, tidy
from galpanel2.ui import home_model as H, motion as M
from galpanel2.ui.settings import Settings
from galpanel2.ui.theme import load_fonts
from galpanel2.ui.window import Window

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "motion"


@pytest.fixture(scope="session")
def app():
    inst = QApplication.instance() or QApplication([])
    load_fonts()
    return inst


def _pump(app, sec: float = 0.05) -> None:
    end = time.monotonic() + sec
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def _wait_until(app, fn, limit: float = 5.0) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if fn():
            return True
        _pump(app, 0.03)
    return bool(fn())


def _wait_jobs(app, win: Window, limit: float = 20.0) -> None:
    end = time.monotonic() + limit
    while win.pending_jobs and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    _pump(app, 0.1)
    assert win.pending_jobs == 0
    assert win.fatal_error is None, win.fatal_error


def _put_motion(lib_path: Path, wid: int, kind: str = "ok") -> Path:
    dst = Path(str(lib_path) + ".motion") / str(wid)
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(FIXTURES / kind, dst)
    return dst


def _make_cover(path: Path, w: int, h: int, color: str = "#C04868") -> None:
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "JPG", 90)


def _make_library(tmp_path: Path, motion_kinds: dict[int, str] | None = None) -> tuple[Path, dict[str, int]]:
    lib_path = tmp_path / f"motion_{uuid.uuid4().hex[:6]}.galdb"
    stamp = D.utc_now()
    titles = ["大图作品", "作品01", "作品02", "作品03"]
    with store.create_library(str(lib_path)) as lib:
        with lib.transaction() as c:
            for wid, title in enumerate(titles, start=1):
                c.execute(
                    "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at) "
                    "VALUES(?,?,?,'BrandX','',0,?,?)",
                    (wid, str(uuid.uuid4()), title, stamp, stamp),
                )
                path = f"G:\\Games\\{title}"
                c.execute(
                    "INSERT INTO copies(id,work_id,kind,path,path_key,exe_relpath,size_bytes,availability,origin,added_at) "
                    "VALUES(?,?,'folder',?,?,'game.exe',1024,'ok','scan',?)",
                    (wid * 10, wid, path, D.path_key(path), stamp),
                )
        for idx, w in enumerate(repo.list_works(lib)):
            cpath = tmp_path / f"cover_{lib_path.stem}_{w.id}.jpg"
            _make_cover(cpath, 1600, 900)
            repo.set_cover(lib, w.id, repo.get_work(lib, w.id).revision, str(cpath))
            shelf.set_category(lib, w.id, ("日系", "同人", "欧美")[idx % 3])
        now = datetime.now(timezone.utc)
        with lib.transaction() as c:
            end = now - timedelta(hours=1)
            start = end - timedelta(minutes=30)
            c.execute(
                "INSERT INTO play_sessions(work_id,kind,state,local_day,started_at,last_beat_at,ended_at,seconds,end_reason) "
                "VALUES(1,'tracked','closed',?,?,?,?,1800,'exited')",
                (end.astimezone().date().isoformat(), start.isoformat(), end.isoformat(), end.isoformat()),
            )
        ids = {w.title: w.id for w in repo.list_works(lib)}
    for wid, kind in (motion_kinds or {}).items():
        _put_motion(lib_path, wid, kind)
    return lib_path, ids


def _new_window(app, tmp_path: Path, monkeypatch, settings_dict: dict) -> Window:
    sdir = tmp_path / f"settings_{uuid.uuid4().hex[:8]}"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "settings.json").write_text(json.dumps(settings_dict, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(sdir))
    win = Window()
    win.notify = lambda text, kind="info": setattr(win, "last_message", text)
    win.resize(1440, 860)
    win.show()
    _pump(app, 0.1)
    return win


def _close_window(app, win: Window) -> None:
    try:
        _wait_jobs(app, win, limit=10.0)
    finally:
        win.close()
        _pump(app, 0.1)


def _insert_work(lib, wid: int, title: str) -> None:
    with lib.transaction() as c:
        c.execute(
            "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at,revision) "
            "VALUES(?,?,?,'','',0,?,?,1)",
            (wid, str(uuid.uuid4()), title, "2020-01-01T00:00:00Z", "2020-01-01T00:00:00Z"),
        )


def _insert_link(lib, wid: int, site: str, sid: str) -> None:
    with lib.transaction() as c:
        c.execute(
            "INSERT INTO external_links(work_id,site,site_id,bound_at) VALUES(?,?,?,?)",
            (wid, site, sid, "2020"),
        )


# ------------------------------------------------------------------ pure tests
def test_find_motion_rules(tmp_path):
    lib = tmp_path / "lib.galdb"
    assert M.motion_root(str(lib)) == str(lib) + ".motion"
    assert M.find_motion(str(lib), 1) is None

    _put_motion(lib, 1, "ok")
    a = M.find_motion(str(lib), 1)
    assert a is not None
    assert a.work_id == 1
    assert Path(a.loop).name == "loop.mp4"
    assert Path(a.poster).name == "poster.jpg"
    assert a.intro is None
    assert a.place == "banner"
    assert a.focus == pytest.approx((0.7, 0.4))
    assert a.title == pytest.approx((0.06, 0.45, 0.7, 0.97))

    p_missing = _put_motion(lib, 2, "ok")
    (p_missing / "poster.jpg").unlink()
    assert M.find_motion(str(lib), 2) is None

    p_bad_json = _put_motion(lib, 3, "ok")
    (p_bad_json / "meta.json").write_text("{bad json", encoding="utf-8")
    b = M.find_motion(str(lib), 3)
    assert b is not None
    assert b.focus == M.DEFAULT_FOCUS
    assert b.place is None
    assert b.title is None

    p_clamp = _put_motion(lib, 4, "ok")
    (p_clamp / "meta.json").write_text(
        json.dumps({"focus": [-0.3, 1.8], "title": [0.1, 0.2], "auto": {"place": 123}}),
        encoding="utf-8",
    )
    c = M.find_motion(str(lib), 4)
    assert c is not None
    assert c.focus == (0.0, 1.0)
    assert c.title is None
    assert c.place is None

    _put_motion(lib, 5, "intro")
    d = M.find_motion(str(lib), 5)
    assert d is not None
    assert d.intro is not None and Path(d.intro).name == "intro.mp4"
    assert d.place == "right"


def test_title_in_frame_places():
    r_banner = M.title_in_frame("banner", (0.1, 0.5, 0.6, 1.0), 2000, 600)
    assert r_banner == pytest.approx((0.1, (252 + 288) / 1080, 0.6, (252 + 576) / 1080), abs=1e-4)

    r_right = M.title_in_frame("right", (0.0, 0.1, 0.5, 0.3), 600, 900)
    assert r_right == pytest.approx((1200 / 1920, 0.1, 1560 / 1920, 0.3), abs=1e-4)

    s = max(1920 / 1600, 1080 / 860)
    sw, sh = 1600 * s, 860 * s
    r_cover = M.title_in_frame("cover", (0.2, 0.0, 0.5, 0.4), 1600, 860)
    assert r_cover == pytest.approx(
        ((0.2 * sw - (sw - 1920)) / 1920, 0.0, (0.5 * sw - (sw - 1920)) / 1920, (0.4 * sh - (sh - 1080) / 2) / 1080),
        abs=1e-4,
    )

    assert M.title_in_frame("official", (0.1, 0.1, 0.2, 0.2), 800, 600) is None
    assert M.title_in_frame("banner", None, 800, 600) is None
    assert M.title_in_frame("banner", (0.1, 0.1, 0.2, 0.2), 0, 600) is None


def test_fit_video_rect():
    assert M.fit_video_rect(1920, 1080, mode="fill") == pytest.approx((0, 0, 1920, 1080), abs=1e-6)
    assert M.fit_video_rect(1440, 1080, mode="fill", focus=(0.65, 0.45)) == pytest.approx(
        (-312, 0, 1920, 1080), abs=1e-3
    )
    rw = 500 * 16 / 9
    assert M.fit_video_rect(1440, 500, mode="right") == pytest.approx((1440 - rw, 0, rw, 500), abs=1e-2)

    # Avoid title
    need = (1920 - 432) / (1 - 0.06)
    assert M.fit_video_rect(1920, 1080, mode="fill", title=(0.06, 0.45, 0.7, 0.97), safe_left=432) == pytest.approx(
        (1920 - need, (1080 - need / (16 / 9)) / 2, need, need / (16 / 9)), abs=1e-2
    )
    # Clamped by min_scale=0.7 -> 1920 * 0.7 = 1344
    assert M.fit_video_rect(1920, 1080, mode="fill", title=(0.0, 0.0, 0.5, 1.0), safe_left=900) == pytest.approx(
        (1920 - 1344, (1080 - 756) / 2, 1344, 756), abs=1e-2
    )


def test_pick_launch_cover_prefers_motion():
    cands = [(1, 2400, 1350), (2, 420, 600), (3, 560, 420), (4, 300, 400)]
    assert H.pick_launch_cover(cands, 7) == 1
    for seed in range(15):
        assert H.pick_launch_cover(cands, seed, motion_ids={2, 4, 99}) in (2, 4)
    assert H.pick_launch_cover(cands, 3, motion_ids={99}) == 1


# ------------------------------------------------------------------ UI tests
def test_motion_layer_intro_and_pause_resume(app, tmp_path):
    lib = tmp_path / "intro.galdb"
    _put_motion(lib, 1, "intro")
    asset = M.find_motion(str(lib), 1)
    assert asset is not None
    layer = M.MotionLayer(asset, play_intro=True)
    phases = []
    try:
        layer.start()
        end = time.monotonic() + 4.0
        while time.monotonic() < end:
            if not phases or phases[-1] != layer.phase:
                phases.append(layer.phase)
            _pump(app, 0.03)
        assert phases[0] == "intro" and phases[-1] == "loop"
        assert layer.has_frame and layer.current_image() is not None
        layer.pause()
        _pump(app, 0.15)
        assert not layer.is_playing
        layer.resume()
        _pump(app, 0.15)
        assert layer.is_playing
    finally:
        layer.release()
        layer.release()
    _pump(app, 0.1)
    assert M.live_player_count() == 0


def test_launch_plays_motion_and_falls_back(app, tmp_path, monkeypatch):
    # 1. Valid motion plays and enters video state
    lib_ok, _ = _make_library(tmp_path, {1: "ok"})
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [str(lib_ok)], "show_launch": True, "theme": "sakura"})
    try:
        w.auto_open()
        _wait_jobs(app, w)
        lp = w.launch_page
        assert _wait_until(app, lambda: lp.motion_state == "video", limit=5.0)
        assert 1 <= M.live_player_count() <= 2
    finally:
        _close_window(app, w)
    assert M.live_player_count() == 0

    # 2. Corrupt video falls back to static and logs a warning
    handler_lines: list[str] = []

    class Catch(logging.Handler):
        def emit(self, record):
            handler_lines.append(record.getMessage())

    catcher = Catch(logging.WARNING)
    logger = logging.getLogger("galpanel2.motion")
    logger.addHandler(catcher)
    try:
        lib_bad, _ = _make_library(tmp_path, {1: "corrupt"})
        w = _new_window(app, tmp_path, monkeypatch, {"recent": [str(lib_bad)], "show_launch": True, "theme": "sakura"})
        try:
            w.auto_open()
            _wait_jobs(app, w)
            lp = w.launch_page
            assert _wait_until(app, lambda: lp.motion_state == "static" and M.live_player_count() == 0, limit=5.0)
        finally:
            _close_window(app, w)
        assert any("1" in msg for msg in handler_lines)
    finally:
        logger.removeHandler(catcher)

    # 3. Timeout falls back to static
    old_timeout = M.FIRST_FRAME_TIMEOUT_MS
    M.FIRST_FRAME_TIMEOUT_MS = 1
    try:
        lib_to, _ = _make_library(tmp_path, {1: "ok"})
        w = _new_window(app, tmp_path, monkeypatch, {"recent": [str(lib_to)], "show_launch": True, "theme": "sakura"})
        try:
            w.auto_open()
            _wait_jobs(app, w)
            assert _wait_until(app, lambda: w.launch_page.motion_state == "static" and M.live_player_count() == 0, limit=4.0)
        finally:
            _close_window(app, w)
    finally:
        M.FIRST_FRAME_TIMEOUT_MS = old_timeout

    # 4. No .motion folder -> static and 0 players
    lib_none, _ = _make_library(tmp_path, {})
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [str(lib_none)], "show_launch": True, "theme": "sakura"})
    try:
        w.auto_open()
        _wait_jobs(app, w)
        _pump(app, 0.3)
        assert w.launch_page.motion_state == "static"
        assert w.launch_page.motion_asset is None
        assert M.live_player_count() == 0
    finally:
        _close_window(app, w)


def test_launch_swap_crossfade_limits_players(app, tmp_path, monkeypatch):
    lib_path, ids = _make_library(tmp_path, {1: "ok", 2: "ok", 3: "ok", 4: "ok"})
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [str(lib_path)], "show_launch": True, "theme": "sakura"})
    try:
        w.auto_open()
        _wait_jobs(app, w)
        lp = w.launch_page
        assert _wait_until(app, lambda: lp.motion_state == "video", limit=5.0)
        first_id = lp.background_work_id
        peak = M.live_player_count()
        lp._swap_btn.click()
        end = time.monotonic() + 2.0
        while time.monotonic() < end:
            peak = max(peak, M.live_player_count())
            _pump(app, 0.03)
        assert lp.background_work_id != first_id and lp.background_work_id in ids.values()
        assert peak <= 2
        assert _wait_until(app, lambda: M.live_player_count() == 1 and lp.motion_state == "video", limit=4.0)
    finally:
        _close_window(app, w)


def test_hero_plays_motion_and_releases(app, tmp_path, monkeypatch):
    lib_path, ids = _make_library(tmp_path, {ids_val: "ok" for ids_val in (1,)})
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [str(lib_path)], "show_launch": True, "theme": "sakura"})
    try:
        w.auto_open()
        _wait_jobs(app, w)
        w.launch_page.enter_button.click()
        _pump(app, 0.2)
        assert w.screen == "home"
        hero = w.home_page.hero
        assert hero.current_work_id == ids["大图作品"]
        assert _wait_until(app, lambda: hero.motion_state == "video", limit=5.0)
        assert 1 <= M.live_player_count() <= 2
        w.show_library()
        _pump(app, 0.2)
        assert _wait_until(app, lambda: M.live_player_count() == 0, limit=2.0)
        w.show_home()
        assert _wait_until(app, lambda: hero.motion_state == "video", limit=5.0)
    finally:
        _close_window(app, w)


def test_motion_setting_off(app, tmp_path, monkeypatch):
    lib_path, _ = _make_library(tmp_path, {1: "ok", 2: "ok"})
    w = _new_window(
        app,
        tmp_path,
        monkeypatch,
        {"recent": [str(lib_path)], "show_launch": True, "theme": "sakura", "motion_posters": False},
    )
    try:
        assert w.settings.data.get("motion_posters") is False
        w.auto_open()
        _wait_jobs(app, w)
        _pump(app, 0.5)
        assert w.launch_page.motion_state == "static"
        assert M.live_player_count() == 0
        w.launch_page.enter_button.click()
        _pump(app, 0.5)
        assert w.screen == "home"
        assert w.home_page.hero.motion_state == "static"
        assert M.live_player_count() == 0
    finally:
        _close_window(app, w)

    fresh_sdir = tmp_path / "fresh_settings"
    fresh_sdir.mkdir()
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(fresh_sdir))
    assert Settings().data.get("motion_posters") is True


# ------------------------------------------------------------------ core tests
def test_merge_copies_motion(tmp_path):
    dst = store.create_library(str(tmp_path / "dst.galdb"))
    src = store.create_library(str(tmp_path / "src.galdb"))
    try:
        _insert_work(dst, 1, "已有无海报")
        _insert_work(dst, 2, "已有有海报")
        _insert_link(dst, 1, "dlsite", "RJ1")
        _insert_link(dst, 2, "dlsite", "RJ2")
        _put_motion(Path(dst.path), 2, "intro")

        _insert_work(src, 10, "新建有海报")
        _insert_work(src, 11, "新建无海报")
        _insert_work(src, 12, "新建残缺海报")
        _insert_work(src, 13, "并入无海报")
        _insert_work(src, 14, "并入有海报")
        _insert_link(src, 13, "dlsite", "RJ1")
        _insert_link(src, 14, "dlsite", "RJ2")
        _put_motion(Path(src.path), 10, "ok")
        bad = _put_motion(Path(src.path), 12, "ok")
        (bad / "loop.mp4").unlink()
        _put_motion(Path(src.path), 13, "ok")
        _put_motion(Path(src.path), 14, "ok")

        plan = merge.plan_merge(dst, src.path)
        assert plan.motion_copied == 2
        res = merge.merge_library(dst, src.path)
        assert res.motion_copied == 2

        with dst.connection() as c:
            new10 = c.execute("SELECT id FROM works WHERE title='新建有海报'").fetchone()[0]
            new11 = c.execute("SELECT id FROM works WHERE title='新建无海报'").fetchone()[0]
            new12 = c.execute("SELECT id FROM works WHERE title='新建残缺海报'").fetchone()[0]

        root = Path(dst.path + ".motion")
        assert (root / str(new10) / "loop.mp4").is_file()
        assert (root / str(new10) / "poster.jpg").is_file()
        assert not (root / str(new11)).exists()
        assert not (root / str(new12)).exists()
        assert (root / "1" / "loop.mp4").is_file()
        assert (root / "2" / "intro.mp4").is_file()
    finally:
        dst.close()
        src.close()


def test_tidy_merge_moves_motion(tmp_path):
    lib = store.create_library(str(tmp_path / "tidy.galdb"))
    try:
        _insert_work(lib, 1, "保留")
        _insert_work(lib, 2, "被并小")
        _insert_work(lib, 3, "被并大")
        _put_motion(Path(lib.path), 3, "intro")
        _put_motion(Path(lib.path), 2, "ok")

        tidy.merge_works(lib, 1, 1, {2: 1, 3: 1})
        root = Path(lib.path + ".motion")
        assert (root / "1" / "loop.mp4").is_file()
        assert not (root / "1" / "intro.mp4").exists()
        assert not (root / "2").exists()
        assert not (root / "3").exists()  # id 3 can be reused, so its clip is set aside
        assert [p.name for p in (root / "_removed").iterdir()]
        assert len(list((root / "_removed").glob("*/loop.mp4"))) == 1
    finally:
        lib.close()


def test_legacy_refuses_stale_motion(tmp_path):
    target = tmp_path / "imported.galdb"
    (tmp_path / "imported.galdb.motion").mkdir()
    with pytest.raises(legacy.TargetExists) as exc_info:
        legacy.import_legacy(str(tmp_path / "missing.db"), str(target))
    assert ".motion" in str(exc_info.value)
