"""UI regression tests for gal-5f-fix-1 (T1, T3, T10)."""
from __future__ import annotations

import json
from pathlib import Path
import uuid

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel

from galpanel2.core import launchopts, proposals, store, translation
from galpanel2.ui.proposals_dialog import ProposalsDialog
from test_emby_ui import _make_lib, _opened
from test_ui import app, wait, window  # noqa: F401


def _make_multi_copy_lib(tmp_path: Path, *, archive_first: bool = False):
    path = tmp_path / "copies.galdb"
    arch = tmp_path / "game-pack.zip"
    arch.write_bytes(b"PK\x03\x04")
    dir_a = tmp_path / "game-a"
    dir_b = tmp_path / "game-b"
    dir_a.mkdir(exist_ok=True)
    dir_b.mkdir(exist_ok=True)
    (dir_a / "game.exe").write_bytes(b"MZ")
    (dir_b / "game.exe").write_bytes(b"MZ")
    with store.create_library(str(path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,hidden,added_at,updated_at) VALUES(1,?,'MultiCopy',0,'2020-01-01','2020-01-01')",
                (str(uuid.uuid4()),),
            )
            if archive_first:
                c.execute(
                    "INSERT INTO copies(id,work_id,source_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                    "VALUES(10,1,NULL,'archive',?,?,NULL,'ok','scan','2020-01-01')",
                    (str(arch), str(arch).casefold()),
                )
                c.execute(
                    "INSERT INTO copies(id,work_id,source_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                    "VALUES(11,1,NULL,'folder',?,?,'game.exe','ok','scan','2020-01-01')",
                    (str(dir_a), str(dir_a).casefold()),
                )
            else:
                c.execute(
                    "INSERT INTO copies(id,work_id,source_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                    "VALUES(10,1,NULL,'folder',?,?,'game.exe','ok','scan','2020-01-01')",
                    (str(dir_a), str(dir_a).casefold()),
                )
                c.execute(
                    "INSERT INTO copies(id,work_id,source_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                    "VALUES(11,1,NULL,'folder',?,?,'game.exe','ok','scan','2020-01-01')",
                    (str(dir_b), str(dir_b).casefold()),
                )
    return path


def test_quick_play_release_only_no_modifiers(window, app, tmp_path, monkeypatch):
    page = _opened(window, app, _make_lib(tmp_path))
    started = []
    monkeypatch.setattr(window, "start_game", lambda wid, cid=None: started.append((wid, cid)))

    delegate = page.view.itemDelegate()
    vp = page.view.viewport()
    idx0 = page.model.index(0, 0)
    rect0 = page.view.visualRect(idx0)
    work0 = idx0.data(Qt.ItemDataRole.UserRole)
    play0 = delegate.play_rect(rect0, work0)
    assert play0 is not None
    pt0 = play0.center().toPoint()

    # 1. Press on ▶ without modifiers does NOT launch; release on ▶ DOES launch.
    delegate.hover_row = 0
    vp.update()
    app.processEvents()
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt0)
    app.processEvents()
    assert started == []
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt0)
    app.processEvents()
    assert started == [(work0.id, None)]
    assert not page.detail_open()

    # 2. Press on ▶, drag off, release elsewhere: neither launches nor changes selection.
    page.view.clearSelection()
    idx1 = page.model.index(1, 0)
    page.view.setCurrentIndex(idx1)
    assert [i.row() for i in page.view.selectionModel().selectedIndexes()] == [1]

    delegate.hover_row = 0
    vp.update()
    app.processEvents()
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt0)
    outside = QPoint(int(rect0.left() + 12), int(rect0.top() + 12))
    QTest.mouseMove(vp, outside)
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, outside)
    app.processEvents()
    assert len(started) == 1
    assert not page.detail_open()
    assert [i.row() for i in page.view.selectionModel().selectedIndexes()] == [1]

    # 3. Ctrl+click on ▶ does NOT launch and selects both rows (count == 2).
    delegate.hover_row = 0
    vp.update()
    app.processEvents()
    QTest.mouseClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, pt0)
    app.processEvents()
    assert len(started) == 1
    assert not page.detail_open()
    assert len(page.view.selectionModel().selectedIndexes()) == 2

    # 4. Shift+click on ▶ does NOT launch and selects range.
    page.view.clearSelection()
    page.view.setCurrentIndex(page.model.index(2, 0))
    delegate.hover_row = 0
    vp.update()
    app.processEvents()
    QTest.mouseClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pt0)
    app.processEvents()
    assert len(started) == 1
    assert not page.detail_open()
    assert len(page.view.selectionModel().selectedIndexes()) == 3

    # 5. Double-click on ▶ launches at most once (full Qt press/release/dblclick/release sequence).
    started.clear()
    delegate.hover_row = 0
    vp.update()
    app.processEvents()
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt0)
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt0)
    QTest.mouseDClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt0)
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt0)
    app.processEvents()
    assert len(started) == 1
    assert not page.detail_open()

    # And Window.start_game's own tracker guard blocks duplicate launches if tracker is active.
    monkeypatch.undo()
    job_calls = []
    monkeypatch.setattr(window, "run_job", lambda *a, **k: job_calls.append(a))
    monkeypatch.setattr(window, "notify", lambda *a, **k: None)
    window.trackers[work0.id] = object()
    try:
        page.quick_play_work(work0.id)
        assert job_calls == []
    finally:
        window.trackers.pop(work0.id, None)


def test_quick_play_bottom_right_and_default_copy(window, app, tmp_path, monkeypatch):
    lib_path = _make_multi_copy_lib(tmp_path, archive_first=True)
    page = _opened(window, app, lib_path)
    started = []
    monkeypatch.setattr(window, "start_game", lambda wid, cid=None: started.append((wid, cid)))

    delegate = page.view.itemDelegate()
    idx0 = page.model.index(0, 0)
    rect0 = page.view.visualRect(idx0)
    work0 = idx0.data(Qt.ItemDataRole.UserRole)

    art = delegate._art_rect(rect0)
    find = delegate.find_rect(rect0, work0)
    play = delegate.play_rect(rect0, work0)
    assert find is not None and play is not None
    assert play.width() == 30 and play.height() == 30
    assert play.center().x() >= art.left() + art.width() * (2.0 / 3.0)
    assert play.center().y() >= art.top() + art.height() * (2.0 / 3.0)
    assert not play.intersects(find)
    assert abs(play.right() - find.right()) < 0.01
    assert abs((find.top() - play.bottom()) - 6.0) < 0.01

    # Wide card mode also uses 30px and never overlaps find_rect.
    page.set_wall_aspect("wide")
    app.processEvents()
    rect_w = page.view.visualRect(page.model.index(0, 0))
    play_w = delegate.play_rect(rect_w, work0)
    find_w = delegate.find_rect(rect_w, work0)
    assert play_w is not None and find_w is not None
    assert play_w.width() == 30 and play_w.height() == 30
    assert not play_w.intersects(find_w)

    # First copy is archive, second is folder -> quick_play_work delegates copy choice (None) to start_game.
    page.quick_play_work(work0.id)
    assert started == [(work0.id, None)]


def test_proposals_dialog_stale_tier3_and_payload_preview(window, app, tmp_path):
    lib_path = _make_lib(tmp_path)
    page = _opened(window, app, lib_path)
    pstore = proposals.ProposalStore(window.lib.path, window.lib.uuid)

    p_stale = pstore.add(
        "retitle",
        [1],
        {"1": 1},
        "过期改标题",
        "版本已变化",
        {"items": [{"work_id": 1, "new_title": "NewAlpha"}]},
    )["proposal"]
    pstore.mark_status(p_stale["id"], "stale", {"conflicts": ["作品 1 版本已变更"]})

    planned = [
        {"copy_id": i + 100, "src": f"D:\\Games\\G{i}", "dst": f"G:\\冷藏\\Games\\G{i}"}
        for i in range(10)
    ]
    p_tier3 = pstore.add(
        "storage_move",
        [1],
        {"1": 1},
        "搬盘到冷藏",
        "释放空间",
        {"action": "cold", "copy_ids": [1], "cold_root": "G:\\冷藏\\Games", "planned_moves": planned},
    )["proposal"]

    p_tier1 = pstore.add(
        "shelf_update",
        [2],
        {"2": 1},
        "更新书架状态",
        "标为在玩",
        {"work_id": 2, "status": "在玩"},
    )["proposal"]

    # Tamper sidecar prop["work_ids"] on tier1 to verify preview renders payload work_ids, not prop["work_ids"].
    sidecar = json.loads(Path(pstore.path).read_text(encoding="utf-8"))
    for it in sidecar["proposals"]:
        if it["id"] == p_tier1["id"]:
            it["work_ids"] = [999]
    Path(pstore.path).write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")

    dlg = ProposalsDialog(window)
    rows = {prop["id"]: (chk, prop) for chk, prop in dlg._rows}
    chk_stale, _ = rows[p_stale["id"]]
    chk_tier3, _ = rows[p_tier3["id"]]
    chk_tier1, _ = rows[p_tier1["id"]]

    assert not chk_stale.isEnabled()
    assert not chk_stale.isChecked()
    assert "【已过期】" in chk_stale.text()

    assert chk_tier3.isEnabled()
    assert not chk_tier3.isChecked()

    assert chk_tier1.isEnabled()
    assert chk_tier1.isChecked()

    # Clicking "全选" must keep stale unchecked while checking tier3 and tier1.
    dlg.select_all_btn.click()
    app.processEvents()
    assert not chk_stale.isChecked()
    assert chk_tier3.isChecked()
    assert chk_tier1.isChecked()

    all_label_texts = "\n".join(lbl.text() for lbl in dlg.findChildren(QLabel))
    assert "只能拒绝，请让 AI 重新提交" in all_label_texts
    assert "涉及作品 ID：2" in all_label_texts
    assert "999" not in all_label_texts
    assert "涉及副本 ID：1" in all_label_texts
    assert "…另有 2 条" in all_label_texts
    dlg.close()


def test_launch_dialog_saves_all_changed_copies(window, app, tmp_path, monkeypatch):
    lib_path = _make_multi_copy_lib(tmp_path, archive_first=False)
    window.open_library_path(str(lib_path), select=1)
    wait(app, window)

    window.launch_settings(1, 10)
    wait(app, window)
    dlg = window.launch_dialog
    assert dlg.isVisible()

    # Copy A (10): set translation mode to companion
    dlg.trans_mode.setCurrentIndex(dlg.trans_mode.findData("companion"))
    # Switch to Copy B (11) and set launch args
    dlg.copy_box.setCurrentIndex(dlg.copy_box.findData(11))
    dlg.args.setText("--fast")

    dlg.save()
    wait(app, window)
    assert not dlg.isVisible()

    with store.open_library(str(lib_path), readonly=True) as ro:
        assert translation.get_copy_translation(ro, 10).mode == "companion"
        assert launchopts.get_launch_options(ro, 11).args == "--fast"

    # Opening and saving without edits closes directly without spawning a DB job.
    window.launch_settings(1, 10)
    wait(app, window)
    dlg2 = window.launch_dialog
    job_calls = []
    monkeypatch.setattr(window, "run_job", lambda *a, **k: job_calls.append(a))
    dlg2.save()
    app.processEvents()
    assert job_calls == []
    assert not dlg2.isVisible()
