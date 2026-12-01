"""Tests for T1-T5: sakura theme, home_model, LaunchPage, HomePage, and timer lifecycle."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import random
import time
import uuid

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from galpanel2.core import domain as D, repository as repo, shelf, store
from galpanel2.core.domain import WorkSummary
from galpanel2.core.play import Playtime
from galpanel2.core.shelf import Shelf
from galpanel2.ui import home_model as H, launch_page as L
from galpanel2.ui.settings import Settings
from galpanel2.ui.theme import THEMES, load_fonts
from galpanel2.ui.window import Window


@pytest.fixture(scope="session")
def app():
    inst = QApplication.instance() or QApplication([])
    load_fonts()
    return inst


def _pump(app, sec: float = 0.15) -> None:
    end = time.monotonic() + sec
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def _wait(app, win: Window, limit: float = 20.0) -> None:
    end = time.monotonic() + limit
    while win.pending_jobs and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    _pump(app, 0.15)
    assert win.pending_jobs == 0
    assert win.fatal_error is None, win.fatal_error


def _make_cover(path, w: int, h: int, color: str = "#C04868") -> None:
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    p = QPainter(img)
    p.fillRect(10, 10, max(1, w // 3), max(1, h // 3), QColor("#F59AAE"))
    p.end()
    assert img.save(str(path), "JPG", 90)


def _make_library(tmp_path, *, big_cover: bool = True, count: int = 4) -> str:
    lib_path = tmp_path / "home_test.galdb"
    stamp = D.utc_now()
    with store.create_library(str(lib_path)) as lib:
        titles = ["大封面作品", "测试作品A", "测试作品B", "无封面作品"]
        for i in range(4, count):
            titles.append(f"扩展作品{i:02d}")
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
            if w.title == "无封面作品":
                continue
            img_path = tmp_path / f"cover_{w.id}.jpg"
            if w.title == "大封面作品" and big_cover:
                _make_cover(img_path, 2400, 1350)
            else:
                _make_cover(img_path, 560, 420 if idx % 2 else 780)
            repo.set_cover(lib, w.id, repo.get_work(lib, w.id).revision, str(img_path))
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
    return str(lib_path)


def _new_window(app, tmp_path, monkeypatch, settings_dict: dict, *, screenshot: bool = False) -> Window:
    sdir = tmp_path / f"settings_{uuid.uuid4().hex[:8]}"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "settings.json").write_text(json.dumps(settings_dict, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(sdir))
    w = Window(screenshot_mode=screenshot)
    w.notify = lambda text, kind="info": setattr(w, "last_message", text)
    w.resize(1280, 800)
    w.show()
    _pump(app, 0.1)
    return w


# ------------------------------------------------------------------ T1
def test_sakura_theme_roles(tmp_path, monkeypatch):
    sakura = THEMES["sakura"]
    expected = {
        "beni": "#EF7590",
        "paper": "#17161E",
        "ink": "#F4EEF1",
        "primary_top": "#F59AAE",
        "primary_bottom": "#D4506C",
        "on_accent": "#FFFFFF",
    }
    for k, v in expected.items():
        assert sakura.roles[k].upper() == v

    sdir = tmp_path / "settings"
    sdir.mkdir()
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(sdir))
    s = Settings()
    assert s.data["theme"] == "sakura"
    s.data["theme"] = "sakura"
    s.save()
    assert json.loads((sdir / "settings.json").read_text(encoding="utf-8"))["theme"] == "sakura"
    assert Settings().data["theme"] == "sakura"


# ------------------------------------------------------------------ T2
def test_build_home_rules():
    now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
    works = []
    playtimes = {}
    shelves = {}
    # 1: hidden, 2: no cover, 3: archive-only, 4..18: valid E
    for wid in range(1, 19):
        hidden = wid == 1
        has_cover = wid != 2
        kinds = ("archive",) if wid == 3 else (("archive", "folder") if wid == 4 else ("folder",))
        added = now - timedelta(days=wid * 2)
        if wid == 17:
            added = now - timedelta(days=2)  # < 7 days -> new_ids
        works.append(WorkSummary(wid, f"W{wid}", "", hidden, added.isoformat(), has_cover, 1, kinds, "ok"))

    # Playtimes on 1 (hidden), 3 (archive-only), 4..13 (10 eligible played -> capped at 8)
    for wid in [1, 3] + list(range(4, 14)):
        dt = now - timedelta(days=wid)
        s = dt.replace(tzinfo=None).isoformat() if wid == 13 else dt.isoformat()
        playtimes[wid] = Playtime(wid, 0, 1200, 1200, 1, s, "session")

    # Categories: leave "同人" empty to verify skipping
    shelves[4] = Shelf("日系", None)
    shelves[5] = Shelf("欧美", None)
    shelves[6] = Shelf("其他", None)
    shelves[1] = Shelf("同人", None)  # hidden -> excluded from E

    snap1 = H.build_home(works, playtimes, shelves, ["s1", "s2"], now=now, seed=123)
    snap2 = H.build_home(works, playtimes, shelves, ["s1", "s2"], now=now, seed=123)
    assert snap1 == snap2

    # E excludes 1 (hidden), 2 (no cover), 3 (archive-only)
    for forbidden in (1, 2, 3):
        assert forbidden not in snap1.continue_ids
        assert forbidden not in snap1.recent_ids
        assert all(forbidden != item.work_id for item in snap1.hero)

    assert list(snap1.continue_ids) == list(range(4, 12))
    assert len(snap1.continue_ids) == 8
    assert snap1.recent_ids[0] == 17
    assert 17 in snap1.new_ids
    assert 4 not in snap1.new_ids
    assert [c for c, _, _ in snap1.category_rows] == ["日系", "欧美", "其他"]
    assert snap1.stats.works == 17
    assert snap1.stats.folders == 2
    assert snap1.stats.no_cover == 1
    assert snap1.stats.recent_played == 10


def test_hero_order_and_kickers():
    now = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
    works = [
        WorkSummary(i, f"W{i}", "", False, (now - timedelta(days=10 - i)).isoformat(), True, 1, ("folder",), "ok")
        for i in range(1, 8)
    ]
    # W7 is newest added; W1, W2 are recently played
    t1 = now - timedelta(hours=3)
    t2 = now - timedelta(days=1)
    playtimes = {
        1: Playtime(1, 0, 600, 600, 1, t1.isoformat(), "session"),
        2: Playtime(2, 0, 600, 600, 1, t2.isoformat(), "session"),
    }
    snap = H.build_home(works, playtimes, {}, [], now=now, seed=55)
    assert len(snap.hero) == 5
    # c0=1, r0=7, c1=2, r1=6, then random from {3,4,5}
    assert [h.work_id for h in snap.hero[:4]] == [1, 7, 2, 6]
    assert snap.hero[0].kicker == f"继续游戏 · 上次 {t1.astimezone().strftime('%m-%d')}"
    assert snap.hero[1].kicker == "最近加入"
    assert snap.hero[2].kicker == f"继续游戏 · 上次 {t2.astimezone().strftime('%m-%d')}"
    assert snap.hero[3].kicker == "最近加入"
    assert snap.hero[4].kicker == "随便看看"
    assert len({h.work_id for h in snap.hero}) == 5

    # Overlap between c0 and r0 skips duplicates cleanly; fewer than 5 works returns len(E)
    small = works[-3:]  # ids 5, 6, 7 (7 is both r0 and c0)
    playtimes_overlap = {7: Playtime(7, 0, 600, 600, 1, t1.isoformat(), "session")}
    snap_small = H.build_home(small, playtimes_overlap, {}, [], now=now, seed=9)
    assert len(snap_small.hero) == 3
    assert len({h.work_id for h in snap_small.hero}) == 3
    assert snap_small.hero[0].work_id == 7
    assert snap_small.hero[0].kicker.startswith("继续游戏 · 上次 ")


def test_pick_launch_cover():
    # Tier 1: w >= 1200 and w/h >= 1.3 -> random choice among sorted tier1
    cands = [(10, 1920, 1080), (4, 1400, 900), (8, 800, 450), (2, 800, 1200)]
    t1 = [4, 10]
    for s in (0, 7, 42):
        assert H.pick_launch_cover(cands, s) == random.Random(s).choice(t1)
    # Tier 2: w/h >= 1.3 -> widest (tie-break smallest id)
    assert H.pick_launch_cover([(5, 900, 600), (2, 1000, 600), (1, 1000, 600), (9, 1500, 2000)], 1) == 1
    # Tier 3: widest overall (tie-break smallest id)
    assert H.pick_launch_cover([(3, 600, 900), (7, 800, 1000), (4, 800, 1100)], 1) == 4
    # Empty
    assert H.pick_launch_cover([], 1) is None


# ------------------------------------------------------------------ T3 / T4 / T5 UI
def test_home_page_shows_after_launch(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": True, "theme": "sakura"})
    try:
        w.auto_open()
        _wait(app, w)
        assert w.screen == "launch"
        assert w.header.navHome.text().strip() == "首页"
        assert not w.header.isVisible()
        assert w.launch_page.enter_button.isEnabled()
        w.launch_page.enter_button.click()
        _pump(app, 0.25)
        assert w.screen == "home"
        assert w.header.isVisible()
        assert w.header.navHome.selected
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()

    w2 = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": False, "theme": "sakura"})
    try:
        w2.auto_open()
        _wait(app, w2)
        assert w2.screen == "home"
        assert w2.header.isVisible()
    finally:
        _wait(app, w2)
        w2.close()
        app.processEvents()


def test_manual_open_still_goes_to_library(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [], "theme": "sakura"})
    try:
        w.open_library_path(lib_path)
        _wait(app, w)
        assert w.screen == "library"
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_hero_uses_full_resolution_cover(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path, big_cover=True)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": False, "theme": "sakura"})
    try:
        w.auto_open()
        _wait(app, w)
        hp = w.home_page
        assert hp.snapshot.hero[0].work_id == 1
        hp.hero.show_index(0)
        end = time.monotonic() + 5.0
        while time.monotonic() < end and (hp.hero.source_size is None or hp.hero.source_size.width() != 2400):
            _pump(app, 0.05)
        sz = hp.hero.source_size
        assert sz is not None and (sz.width(), sz.height()) == (2400, 1350)
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_timers_stop_when_hidden(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": True, "theme": "sakura"})
    try:
        w.auto_open()
        _wait(app, w)
        assert w.launch_page.embers_timer.isActive()
        w.launch_page.enter_button.click()
        _pump(app, 0.25)
        assert not w.launch_page.embers_timer.isActive()
        assert w.home_page.hero.timer.isActive()
        w.show_library()
        _pump(app, 0.15)
        assert not w.home_page.hero.timer.isActive()
        w.show_home()
        _pump(app, 0.15)
        assert w.home_page.hero.timer.isActive()
        # Minimizing stops active timers too.
        w.showMinimized()
        _pump(app, 0.15)
        assert not w.home_page.hero.timer.isActive()
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_view_all_category_jumps_to_library(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": False, "theme": "sakura"})
    try:
        w.auto_open()
        _wait(app, w)
        cats = [c for c, *_ in w.home_page.snapshot.category_rows]
        assert set(cats) == set(w.home_page.view_all_buttons)
        target_cat = cats[0]
        w.home_page.view_all_buttons[target_cat].click()
        _pump(app, 0.2)
        assert w.screen == "library"
        assert w.library_page.category_name == target_cat
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_home_wishlist_toggle_and_readonly_guard(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": False, "theme": "sakura"})
    try:
        w.auto_open()
        _wait(app, w)
        hero = w.home_page.hero
        wid = hero.current_work_id
        assert hero._wish_btn.isEnabled()
        assert hero._wish_btn.text() == "☆ 想玩"
        hero._wish_btn.click()
        _pump(app, 0.1)
        assert hero._wish_btn.text() == "★ 想玩"
        assert w.library_page.shelves[wid].status == "想玩"
        hero._wish_btn.click()
        _pump(app, 0.1)
        assert hero._wish_btn.text() == "☆ 想玩"
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()

    # Readonly (screenshot_mode=True) disables wishlist button
    w_ro = _new_window(
        app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": False, "theme": "sakura"}, screenshot=True
    )
    try:
        w_ro.auto_open()
        _wait(app, w_ro)
        assert not w_ro.home_page.hero._wish_btn.isEnabled()
    finally:
        _wait(app, w_ro)
        w_ro.close()
        app.processEvents()


def test_settings_dialog_show_launch_persistence(app, tmp_path, monkeypatch):
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [], "theme": "sakura", "show_launch": True})
    try:
        dlg = w.make_settings_dialog()
        assert dlg.show_launch.isChecked()
        dlg.show_launch.setChecked(False)
        dlg.save()
        assert w.settings.data["show_launch"] is False
        assert Settings().data["show_launch"] is False
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_home_and_launch_render_all_themes(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": True, "theme": "sakura"})
    try:
        w.auto_open()
        _wait(app, w)
        for name in ("sakura", "media", "day", "night"):
            w.theme = THEMES[name]
            w.apply_theme()
            _pump(app, 0.05)
            shot = w.launch_page.grab()
            assert not shot.isNull() and shot.width() > 0
        w.launch_page.enter_button.click()
        _pump(app, 0.2)
        assert w.screen == "home"
        for name in ("sakura", "media", "day", "night"):
            w.theme = THEMES[name]
            w.apply_theme()
            _pump(app, 0.05)
            shot = w.home_page.grab()
            assert not shot.isNull() and shot.width() > 0
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


# ------------------------------------------------------------------ fix-1
def test_launch_enter_key(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": True, "theme": "sakura"})
    try:
        # Before library finishes loading, Return should do nothing.
        w.launch_page.prepare_loading(lib_path, None)
        w._set_page("launch", w.launch_page)
        _pump(app, 0.05)
        w.activateWindow()
        QTest.keyClick(w, Qt.Key.Key_Return)
        _pump(app, 0.05)
        assert w.screen == "launch"

        w.auto_open()
        _wait(app, w)
        _pump(app, 0.2)
        assert w.screen == "launch"
        w.activateWindow()
        QTest.keyClick(w, Qt.Key.Key_Return)
        _pump(app, 0.2)
        assert w.screen == "home"
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_launch_reads_sizes_off_main_thread(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path, count=12)  # 11 covers
    real = L.read_cover_size
    calls: list[str] = []

    def slow(path: str):
        calls.append(path)
        time.sleep(0.05)
        return real(path)

    monkeypatch.setattr(L, "read_cover_size", slow)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": True, "theme": "sakura"})
    try:
        lp = w.launch_page
        orig = lp.on_library_loaded
        spent: list[float] = []

        def timed(*a, **k):
            t0 = time.perf_counter()
            r = orig(*a, **k)
            spent.append(time.perf_counter() - t0)
            return r

        monkeypatch.setattr(lp, "on_library_loaded", timed)
        w.auto_open()
        _wait(app, w)
        end = time.monotonic() + 8.0
        while time.monotonic() < end and (lp.background_work_id is None or len(calls) < 11):
            _pump(app, 0.05)
        assert spent and max(spent) < 0.05
        assert len(calls) >= 11
        assert lp.background_work_id is not None

        n = len(calls)
        w.reload_library()
        _wait(app, w)
        _pump(app, 0.4)
        assert len(calls) == n
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_hero_keeps_index_on_refresh(app, tmp_path, monkeypatch):
    lib_path = _make_library(tmp_path, count=6)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": False, "theme": "sakura"})
    try:
        w.auto_open()
        _wait(app, w)
        hp = w.home_page
        assert len(hp.snapshot.hero) >= 3
        hp.hero.show_index(2)
        _pump(app, 0.1)
        cur = hp.hero.current_work_id
        hp.refresh()
        _pump(app, 0.1)
        assert hp.hero.current_work_id == cur
        w.show_library()
        w.show_home()
        _pump(app, 0.1)
        assert hp.hero.current_work_id == cur
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_last_opened_capped(app, tmp_path, monkeypatch):
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [], "theme": "sakura"})
    try:
        paths = [f"C:\\libs\\l{i:02d}.galdb" for i in range(20)]
        for p in paths:
            assert w._record_last_opened(p) is None
        lo = w.settings.data["last_opened"]
        assert len(lo) == 16
        assert set(lo) == set(paths[-16:])
        prev = w._record_last_opened(paths[-1])
        assert prev is not None
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()


def test_hero_hover_pauses_slide_only_and_continue_blur_cache(app, tmp_path, monkeypatch):
    from galpanel2.ui.home_page import ContinueCard

    lib_path = _make_library(tmp_path, count=6)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [lib_path], "show_launch": False, "theme": "sakura"})
    try:
        w.auto_open()
        _wait(app, w)
        hero = w.home_page.hero
        assert hero.timer.isActive()
        assert hero._anim_timer.isActive()
        hero._hovered = True
        hero._sync_timers()
        assert not hero.timer.isActive()
        assert hero._anim_timer.isActive()
        hero._hovered = False
        hero._sync_timers()
        assert hero.timer.isActive()

        cards = w.home_page.findChildren(ContinueCard)
        assert cards
        card = cards[0]
        card.grab()
        assert len(card._blur_cache) == 1
        w.theme = THEMES["night"]
        w.apply_theme()
        assert len(card._blur_cache) == 0
    finally:
        _wait(app, w)
        w.close()
        app.processEvents()
