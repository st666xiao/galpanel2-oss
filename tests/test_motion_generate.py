"""Generated motion posters: drawing, encoding, file swaps, the queue and the buttons."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import textwrap
import uuid

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMessageBox

from galpanel2.core import motion_files as MF, repository as repo, store, tidy
from galpanel2.ui import motion as M, motion_encode as E, motion_queue as Q, motion_render as R
from galpanel2.ui.motion_dialog import MotionDialog
from galpanel2.ui.theme import load_fonts

from test_motion import (FIXTURES, _close_window, _insert_work, _make_cover, _make_library, _new_window, _pump,
                         _put_motion, _wait_jobs, _wait_until)


@pytest.fixture(scope="session")
def app():
    inst = QApplication.instance() or QApplication([])
    load_fonts()
    return inst


def _photo(path: Path, w: int, h: int) -> str:
    """A cover with detail in it and a red frame, so cropping can be seen."""
    img = QImage(w, h, QImage.Format.Format_RGB32)
    for y in range(h):
        for x in range(w):
            edge = min(x, y, w - 1 - x, h - 1 - y) < 6
            img.setPixel(x, y, 0xFFFF0000 if edge else 0xFF000000 | ((x * 2 % 256) << 8) | (y % 256))
    assert img.save(str(path), "PNG")
    return str(path)


def _fill(folder: Path, kind: str = "ok", source: str | None = None) -> Path:
    for name in ("loop.mp4", "poster.jpg"):
        src = FIXTURES / kind / name
        if src.exists():
            shutil.copy(src, folder / name)
        else:
            (folder / name).write_bytes(b"x")
    if source is not None:
        (folder / "meta.json").write_text(json.dumps({"version": 1, "source": source}), encoding="utf-8")
    return folder


# ------------------------------------------------------------------ drawing
@pytest.mark.parametrize("size,place", [((300, 420), "right"), ((300, 300), "right"), ((480, 270), "right"),
                                        ((480, 200), "banner"), ((60, 600), "right"), ((600, 60), "banner")])
def test_canvas_shows_the_whole_cover(app, tmp_path, size, place):
    cover = R.load_cover(_photo(tmp_path / "c.png", *size))
    assert R.pick_look(cover).place == place
    canvas = R.build_canvas(cover, place)
    assert (canvas.width(), canvas.height()) == (R.WIDTH, R.HEIGHT)
    w, h = size
    if place == "right":
        points = [(R.WIDTH - 2, R.HEIGHT // 2), (R.WIDTH - round(w * R.HEIGHT / h) // 2, 1),
                  (R.WIDTH - round(w * R.HEIGHT / h) // 2, R.HEIGHT - 2)]
    else:
        points = [(2, R.HEIGHT // 2), (R.WIDTH - 2, R.HEIGHT // 2)]
    for x, y in points:  # the red frame is still there on every edge that is not faded
        c = canvas.pixelColor(x, y)
        assert c.red() > 150 and c.green() < 90, (x, y, c.getRgb())


def test_loop_closes_and_moves(app, tmp_path):
    scene = R.MotionScene(R.load_cover(_photo(tmp_path / "c.png", 300, 420)), seed=5)
    first = scene.render(0)
    assert scene.render(R.FRAMES) == first
    assert E.image_distance(first, scene.render(R.FRAMES // 2)) > 0.5
    step = max(E.image_distance(scene.render(i), scene.render(i + 1)) for i in (0, 60, 119, 180))
    assert E.image_distance(scene.render(R.FRAMES - 1), first) <= step * 1.5 + 0.05


def test_camera_never_shows_an_edge():
    import math
    for anchor, span in ((R.WIDTH * 0.75, R.WIDTH), (R.WIDTH * 0.5, R.WIDTH)):
        for i in range(R.FRAMES):
            a = 2 * math.pi * i / R.FRAMES
            s = R.OVERSCAN + R.PUSH * (0.5 - 0.5 * math.cos(a))
            dx, dy = R.DRIFT_X * math.sin(a), R.DRIFT_Y * math.sin(2 * a + 0.6)
            assert anchor + dx - anchor * s <= 0.0
            assert anchor + dx + (span - anchor) * s >= span
            assert R.HEIGHT / 2 + dy - R.HEIGHT / 2 * s <= 0.0
            assert R.HEIGHT / 2 + dy + R.HEIGHT / 2 * s >= R.HEIGHT


def test_cover_errors(app, tmp_path):
    with pytest.raises(R.CoverError) as e:
        R.load_cover(str(tmp_path / "nope.jpg"))
    assert e.value.code == "cover_missing"
    (tmp_path / "bad.jpg").write_bytes(b"not a picture")
    with pytest.raises(R.CoverError) as e:
        R.load_cover(str(tmp_path / "bad.jpg"))
    assert e.value.code == "cover_bad"
    _make_cover(tmp_path / "tiny.jpg", 8, 8)
    with pytest.raises(R.CoverError) as e:
        R.load_cover(str(tmp_path / "tiny.jpg"))
    assert e.value.code == "cover_small"
    assert set(Q.REASONS) >= {"cover_missing", "cover_bad", "cover_small"}


# ------------------------------------------------------------------ mp4 checks
def test_probe_mp4(tmp_path):
    info = E.probe_mp4(FIXTURES / "ok" / "loop.mp4")
    assert len(info["video"]) == 1 and info["video"][0]["frames"] > 0 and info["other"] == 0
    data = (FIXTURES / "ok" / "loop.mp4").read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(data.replace(b"moov", b"junk"))
    with pytest.raises(ValueError):
        E.probe_mp4(cut)
    cut.write_bytes(b"")
    with pytest.raises(ValueError):
        E.probe_mp4(cut)
    with pytest.raises(E.GenerateError) as e:
        E.check_mp4(FIXTURES / "corrupt" / "loop.mp4")
    assert e.value.code == "verify_failed"
    with pytest.raises(E.GenerateError):  # a fine clip, but not the one asked for
        E.check_mp4(FIXTURES / "ok" / "loop.mp4", frames=1)


# ------------------------------------------------------------------ files
def test_clip_kind_and_install(tmp_path):
    lib = tmp_path / "a.galdb"
    assert MF.clip_kind(lib, 1) == "none"
    tmp = _fill(MF.make_temp(lib, 1), source=MF.GENERATED_SOURCE)
    assert MF.install(lib, 1, tmp) is True
    assert MF.clip_kind(lib, 1) == "generated" and not tmp.exists()
    assert M.find_motion(str(lib), 1) is not None

    again = _fill(MF.make_temp(lib, 1), source=MF.GENERATED_SOURCE)
    assert MF.install(lib, 1, again) is False and again.exists()
    assert MF.install(lib, 1, again, replace=True) is True
    root = MF.motion_root(lib)
    assert [p.name for p in root.iterdir()] == ["1"]  # our own old clip is not hoarded

    (root / "2").mkdir()
    _fill(root / "2", source="parallax")
    assert MF.clip_kind(lib, 2) == "custom"
    new = _fill(MF.make_temp(lib, 2), source=MF.GENERATED_SOURCE)
    assert MF.install(lib, 2, new, replace=True) is True
    kept = list((root / MF.REPLACED_DIR).iterdir())
    assert len(kept) == 1 and json.loads((kept[0] / "meta.json").read_text())["source"] == "parallax"
    assert MF.clip_kind(lib, 2) == "generated"
    # a generated clip someone added an intro to counts as theirs
    (root / "2" / "intro.mp4").write_bytes(b"x")
    assert MF.clip_kind(lib, 2) == "custom"


def test_install_rolls_back(tmp_path, monkeypatch):
    lib = tmp_path / "a.galdb"
    MF.install(lib, 1, _fill(MF.make_temp(lib, 1), source="parallax"))
    new = _fill(MF.make_temp(lib, 1), source=MF.GENERATED_SOURCE)
    real = os.rename

    def flaky(src, dst):
        if Path(src) == new:
            raise PermissionError("locked")
        return real(src, dst)

    monkeypatch.setattr(MF.os, "rename", flaky)
    monkeypatch.setattr(MF, "RENAME_WAIT", 0)
    with pytest.raises(OSError):
        MF.install(lib, 1, new, replace=True)
    assert MF.clip_kind(lib, 1) == "custom"
    with pytest.raises(OSError):
        MF.install(lib, 9, MF.make_temp(lib, 9))  # nothing in it
    assert not MF.work_dir(lib, 9).exists()
    MF.clean_temps(lib)
    assert not [p for p in MF.motion_root(lib).iterdir() if p.name.startswith(".tmp-")]
    assert MF.clip_kind(lib, 1) == "custom"


def test_removed_work_parks_clip_and_id_reuse_is_safe(tmp_path):
    with store.create_library(str(tmp_path / "t.galdb")) as lib:
        _insert_work(lib, 1, "甲")
        _insert_work(lib, 2, "乙")
        _put_motion(Path(lib.path), 2, "ok")
        uid = repo.get_work(lib, 2).uuid
        repo.remove_work(lib, 2, 1)
        root = MF.motion_root(lib.path)
        assert not (root / "2").exists()
        assert (root / MF.REMOVED_DIR / uid / "loop.mp4").is_file()
        _insert_work(lib, 2, "新来的")  # same row id, different work
        assert M.find_motion(lib.path, 2) is None
        # the new work does not get it, the old one does when it is back
        assert MF.restore_removed(lib.path, {repo.get_work(lib, 2).uuid: 2}) == []
        assert MF.restore_removed(lib.path, {uid: 2}) == [2]
        assert (root / "2" / "loop.mp4").is_file()
        # never overwrite what is there
        (root / MF.REMOVED_DIR / uid).mkdir()
        assert MF.restore_removed(lib.path, {uid: 2}) == []
        tidy.remove_works(lib, {2: repo.get_work(lib, 2).revision})
        assert not (root / "2").exists()
        repo.remove_work(lib, 1, 1)  # no clip: nothing to do, nothing breaks


def test_remove_failure_keeps_clip(tmp_path):
    with store.create_library(str(tmp_path / "t.galdb")) as lib:
        _insert_work(lib, 1, "甲")
        _put_motion(Path(lib.path), 1, "ok")
        with pytest.raises(Exception):
            repo.remove_work(lib, 1, 99)
        assert (MF.work_dir(lib.path, 1) / "loop.mp4").is_file()


# ------------------------------------------------------------------ queue, with a scripted worker
FAKE = textwrap.dedent("""
    import json, pathlib, shutil, sys, time
    cover, folder, mode = sys.argv[1], pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[1]).stem
    if mode == "slow": time.sleep(30)
    if mode == "crash": sys.exit(9)
    if mode in ("no_encoder", "cover_bad"):
        (folder / "result.json").write_text(json.dumps({"ok": False, "code": mode})); sys.exit(1)
    (folder / "loop.mp4").write_bytes(b"v"); (folder / "poster.jpg").write_bytes(b"p")
    (folder / "meta.json").write_text(json.dumps({"version": 1, "source": "cover"}))
    if mode == "half": (folder / "poster.jpg").unlink()
    (folder / "result.json").write_text(json.dumps({"ok": True}))
""")


@pytest.fixture
def fake_queue(app, tmp_path):
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE, encoding="utf-8")
    queues = []

    def make(**kw):
        q = Q.MotionQueue(command=lambda cover, folder, wid: (sys.executable, [str(script), cover, folder]), **kw)
        queues.append(q)
        return q

    yield make
    for q in queues:
        q.stop()


def _items(tmp_path, *modes, replace=False):
    out = []
    for i, mode in enumerate(modes, start=1):
        cover = None
        if mode:
            cover = tmp_path / f"c{i}" / f"{mode}.jpg"
            cover.parent.mkdir(exist_ok=True)
            cover.write_bytes(b"x")
        out.append(Q.Item(i, str(uuid.uuid4()), f"作品{i}", str(cover) if cover else None, replace))
    return out


def test_queue_runs_all_and_reports(app, tmp_path, fake_queue):
    lib = tmp_path / "q.galdb"
    q = fake_queue()
    seen, ends = [], []
    q.installed.connect(seen.append)
    q.finished.connect(ends.append)
    items = _items(tmp_path, "ok", None, "cover_bad", "crash", "ok", "half", "ok")
    os.remove(items[4].cover)
    assert q.add(str(lib), items) == 7
    assert q.add(str(lib), items) == 0  # already queued
    assert _wait_until(app, lambda: not q.active, 30)
    assert seen == [1] and len(ends) == 1
    assert [(w, c) for w, _, c in q.tally.failed] == [
        (2, "no_cover"), (3, "cover_bad"), (4, "crashed"), (5, "cover_missing"), (6, "write_failed")]
    assert q.tally.cancelled == 1  # a folder that cannot be written stops the rest
    assert [p.name for p in MF.motion_root(lib).iterdir()] == ["1"]


def test_queue_skips_existing_unless_told(app, tmp_path, fake_queue):
    lib = tmp_path / "q.galdb"
    MF.install(lib, 1, _fill(MF.make_temp(lib, 1), source="parallax"))
    q = fake_queue()
    q.add(str(lib), _items(tmp_path, "ok"))
    assert _wait_until(app, lambda: not q.active, 20)
    assert q.tally.skipped == 1 and MF.clip_kind(lib, 1) == "custom"
    q.add(str(lib), _items(tmp_path, "ok", replace=True))
    assert _wait_until(app, lambda: not q.active, 20)
    assert q.tally.done == 1 and MF.clip_kind(lib, 1) == "generated"
    assert not Q.worth_queueing(str(lib), 1, Q.MISSING)
    assert Q.worth_queueing(str(lib), 1, Q.GENERATED) and Q.worth_queueing(str(lib), 2, Q.MISSING)


def test_queue_no_encoder_stops_everything(app, tmp_path, fake_queue):
    q = fake_queue()
    q.add(str(tmp_path / "q.galdb"), _items(tmp_path, "no_encoder", "ok", "ok"))
    assert _wait_until(app, lambda: not q.active, 20)
    assert [c for _, _, c in q.tally.failed] == ["no_encoder"] and q.tally.cancelled == 2 and q.tally.done == 0


def test_queue_pause_resume_cancel_timeout(app, tmp_path, fake_queue, monkeypatch):
    lib = tmp_path / "q.galdb"
    q = fake_queue()
    q.add(str(lib), _items(tmp_path, "ok", "ok"))
    q.pause()
    _pump(app, 0.3)
    assert q.state == "paused" and q.current is None and not MF.work_dir(lib, 1).exists()
    q.resume()
    assert _wait_until(app, lambda: not q.active, 20) and q.tally.done == 2

    q.add(str(lib), [Q.Item(7, "u", "慢", _items(tmp_path, "slow")[0].cover), Q.Item(8, "v", "后", None)])
    assert _wait_until(app, lambda: q.current is not None, 10)
    q.pause()
    assert q.state == "pausing"
    q.cancel()
    assert q.state == "idle" and q.tally.cancelled == 2
    assert not [p for p in MF.motion_root(lib).iterdir() if p.name.startswith(".tmp-")]

    monkeypatch.setattr(Q, "JOB_LIMIT_MS", 300)
    q.add(str(lib), [Q.Item(9, "w", "慢", _items(tmp_path, "slow")[0].cover)])
    assert _wait_until(app, lambda: not q.active, 15)
    assert q.tally.failed[0][2] == "timeout" and not MF.work_dir(lib, 9).exists()


def test_queue_work_removed_meanwhile(app, tmp_path, fake_queue):
    answers = iter([True, False])
    q = fake_queue(still_there=lambda item: next(answers))
    lib = tmp_path / "q.galdb"
    q.add(str(lib), _items(tmp_path, "ok"))
    assert _wait_until(app, lambda: not q.active, 20)
    assert q.tally.failed[0][2] == "gone" and list(MF.motion_root(lib).iterdir()) == []


def test_queue_retries_a_locked_clip(app, tmp_path, fake_queue, monkeypatch):
    lib = tmp_path / "q.galdb"
    MF.install(lib, 1, _fill(MF.make_temp(lib, 1), source=MF.GENERATED_SOURCE))
    real, left = os.rename, [3]

    def locked(src, dst):
        if Path(src) == MF.work_dir(lib, 1) and left[0]:
            left[0] -= 1
            raise PermissionError("locked")
        return real(src, dst)

    monkeypatch.setattr(MF.os, "rename", locked)
    q = fake_queue()
    q._retry.setInterval(20)
    q.add(str(lib), _items(tmp_path, "ok", replace=True))
    assert _wait_until(app, lambda: not q.active, 20)
    assert q.tally.done == 1 and left == [0]
    left[0] = 10 ** 6
    q.add(str(lib), _items(tmp_path, "ok", replace=True))
    assert _wait_until(app, lambda: not q.active, 20)
    assert q.tally.failed[0][2] == "busy_file" and MF.clip_kind(lib, 1) == "generated"
    assert [p.name for p in MF.motion_root(lib).iterdir()] == ["1"]


# ------------------------------------------------------------------ the real encoder
def _has_encoder() -> bool:
    return E.h264_available()


def test_real_generation_and_playback(app, tmp_path):
    """Whole path with the real worker process; also what CI runs on Windows."""
    if not _has_encoder():
        pytest.skip("no H.264 encoder on this machine")
    lib = tmp_path / "真.galdb"
    cover = _photo(tmp_path / "封面.png", 300, 420)
    q = Q.MotionQueue()
    q.add(str(lib), [Q.Item(3, "u", "作品", cover)])
    assert _wait_until(app, lambda: not q.active, 120)
    assert q.tally.done == 1, (q.tally.failed, q.last_error)
    folder = MF.work_dir(lib, 3)
    assert sorted(p.name for p in folder.iterdir()) == ["loop.mp4", "meta.json", "poster.jpg"]
    info = E.check_mp4(folder / "loop.mp4")
    assert info["frames"] == 240 and info["ms"] == 8000
    poster = QImage(str(folder / "poster.jpg"))
    assert (poster.width(), poster.height()) == (1920, 1080)
    assert MF.clip_kind(lib, 3) == "generated"
    asset = M.find_motion(str(lib), 3)
    layer = M.MotionLayer(asset)
    layer.start()
    try:
        assert _wait_until(app, lambda: layer.has_frame, 5)
    finally:
        layer.release()


# ------------------------------------------------------------------ window and dialog
def _open(app, tmp_path, monkeypatch, kinds=None):
    lib_path, ids = _make_library(tmp_path, kinds)
    w = _new_window(app, tmp_path, monkeypatch, {"recent": [str(lib_path)], "show_launch": False, "theme": "sakura"})
    w.open_library_path(str(lib_path))
    _wait_jobs(app, w)
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE, encoding="utf-8")
    w.motion_queue._command = lambda cover, folder, wid: (sys.executable, [str(script), cover, folder])
    return w, lib_path


def test_window_single_generate(app, tmp_path, monkeypatch):
    w, lib = _open(app, tmp_path, monkeypatch, {1: "ok"})
    try:
        asked = []
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No)
        w.generate_motion(1)  # the fixture clip is not ours
        assert "_replaced" in asked[0] and not w.motion_queue.active
        w.generate_motion(2)
        assert w.motion_queue.active
        assert not w.status.motion_button.isHidden()
        assert _wait_until(app, lambda: not w.motion_queue.active, 20)
        assert MF.clip_kind(lib, 2) == "generated" and w.status.motion_button.isHidden()
        w.generate_motion(2)
        assert "重新生成" in asked[1] and not w.motion_queue.active
        with w.lib.transaction() as c:
            c.execute("DELETE FROM covers WHERE work_id=3")
        w.reload_library()
        _wait_jobs(app, w)
        w.generate_motion(3)
        assert "没有封面" in w.last_message
        w.library_page.detail.set_work(w.library_page.details[2])
        w.library_page.detail._rebuild_more_menu()
        action = next(a for a in w.library_page.detail.more_menu.actions() if "动态海报" in a.text())
        assert action.isEnabled()
        w.lib.readonly = True
        try:
            w.generate_motion(4)
            assert "只读" in w.last_message and w.queue_motion([4]) == 0
            w.library_page.detail._rebuild_more_menu()
            action = next(a for a in w.library_page.detail.more_menu.actions() if "动态海报" in a.text())
            assert not action.isEnabled()
        finally:
            w.lib.readonly = False
    finally:
        _close_window(app, w)


def test_dialog_defaults_and_batch(app, tmp_path, monkeypatch):
    w, lib = _open(app, tmp_path, monkeypatch, {1: "ok"})
    try:
        d = MotionDialog(w)
        d.show()
        assert d.chosen_scope() == Q.MISSING and "1 部已有" in d.counts.text() and "这次要做 3 部" in d.counts.text()
        before = (MF.work_dir(lib, 1) / "loop.mp4").read_bytes()
        d.start()
        assert d.pause_button.isEnabled() and not d.start_button.isEnabled()
        assert _wait_until(app, lambda: not w.motion_queue.active, 30)
        _pump(app, 0.1)
        assert [MF.clip_kind(lib, i) for i in (1, 2, 3, 4)] == ["custom", "generated", "generated", "generated"]
        assert (MF.work_dir(lib, 1) / "loop.mp4").read_bytes() == before
        assert "生成了 3 部" in d.state.text() and not d.start_button.isEnabled()
        d.scope_buttons[Q.GENERATED].setChecked(True)
        assert "这次要做 3 部" in d.counts.text()
        d.scope_buttons[Q.ALL].setChecked(True)
        assert "这次要做 4 部" in d.counts.text()
        monkeypatch.setattr(w, "confirm_replace_motion", lambda n: False)
        d.start()
        assert not w.motion_queue.active
        d.accept()
    finally:
        _close_window(app, w)


def test_settings_button(app, tmp_path, monkeypatch):
    w, _ = _open(app, tmp_path, monkeypatch)
    try:
        s = w.make_settings_dialog()
        assert s.motion_button.isEnabled()
        opened = []
        monkeypatch.setattr(MotionDialog, "exec", lambda self: opened.append(1))
        s.motion_button.click()
        assert opened == [1]
    finally:
        _close_window(app, w)


def test_close_and_switch_stop_the_queue(app, tmp_path, monkeypatch):
    w, lib = _open(app, tmp_path, monkeypatch)
    slow = _items(tmp_path, "slow")[0].cover
    uid = repo.get_work(w.lib, 2).uuid
    w.motion_queue.add(w.lib.path, [Q.Item(2, uid, "慢", slow)])
    assert _wait_until(app, lambda: w.motion_queue.current is not None, 10)
    w.open_library_path(str(lib))
    assert not w.motion_queue.active
    _wait_jobs(app, w)
    w.motion_queue.add(w.lib.path, [Q.Item(2, uid, "慢", slow)])
    assert _wait_until(app, lambda: w.motion_queue.current is not None, 10)
    _close_window(app, w)
    assert not w.isVisible() and not w.motion_queue.active
    assert [p.name for p in MF.motion_root(lib).iterdir()] == []


def test_new_clip_shows_on_home_and_replacing_lets_go(app, tmp_path, monkeypatch):
    w, lib = _open(app, tmp_path, monkeypatch, {1: "ok"})
    try:
        w.show_home()
        hero = w.home_page.hero
        assert _wait_until(app, lambda: hero.motion_state == "video", 5)
        w.release_motion(99)
        assert hero.motion_state == "video"
        new = MF.make_temp(lib, 1)
        shutil.copytree(FIXTURES / "ok", new, dirs_exist_ok=True)
        (new / "poster.jpg").write_bytes((FIXTURES / "ok" / "poster.jpg").read_bytes())
        w.release_motion(1)
        assert hero.motion_state == "static"

        def moved():
            try:
                return MF.install(lib, 1, new, replace=True, tries=1)
            except PermissionError:
                return False  # Windows: the old player is not gone yet

        assert E._wait(moved, 5)  # a real event loop, which the deferred delete needs
        w._motion_installed(1)
        assert _wait_until(app, lambda: hero.motion_state == "video", 5)
    finally:
        _close_window(app, w)
