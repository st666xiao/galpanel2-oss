"""Tests for archive copies, passwords/notes, wall filtering, and ArchivesPage."""
from __future__ import annotations

import sqlite3
import uuid

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from galpanel2.core import archives, domain as D, merge, store
from galpanel2.ui import library as L
from test_ui import app, wait, window  # noqa: F401


def _seed_archive_library(lib):
    """Seed:
    - work 1 (乙作品): archive-only (copy 10)
    - work 2 (甲作品): folder (copy 20) + archive (copy 21)
    - work 3 (丙作品): folder-only (copy 30)
    """
    now = D.utc_now()
    with lib.transaction() as c:
        for wid, title in ((1, "乙作品"), (2, "甲作品"), (3, "丙作品")):
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at) "
                "VALUES(?,?,?,'','',0,?,?)",
                (wid, str(uuid.uuid4()), title, now, now),
            )
        copies = (
            (10, 1, "archive", r"G:\Gal整理\乙\乙.rar", None, 3 * 1024 ** 3),
            (20, 2, "folder", r"G:\Gal整理\甲\甲", "Game.exe", None),
            (21, 2, "archive", r"G:\Gal整理\甲\甲.7z", None, 1024 ** 3),
            (30, 3, "folder", r"G:\Gal整理\丙\丙", "Game.exe", None),
        )
        for cid, wid, kind, path, exe, size in copies:
            c.execute(
                "INSERT INTO copies(id,work_id,kind,path,path_key,exe_relpath,size_bytes,availability,origin,added_at) "
                "VALUES(?,?,?,?,?,?,?,'ok','scan',?)",
                (cid, wid, kind, path, D.path_key(path), exe, size, now),
            )


def test_list_archives_flags_packed_only(lib):
    _seed_archive_library(lib)
    rows = archives.list_archives(lib)
    assert [(r.copy_id, r.work_id, r.packed_only) for r in rows] == [
        (21, 2, False),
        (10, 1, True),
    ]
    assert rows[0].title == "甲作品" and rows[1].title == "乙作品"
    assert rows[1].password is None and rows[1].password_source is None and rows[1].note == ""

    with lib.transaction() as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS copy_storage("
            "copy_id INTEGER PRIMARY KEY REFERENCES copies(id) ON DELETE CASCADE, "
            "state TEXT NOT NULL CHECK(state IN ('冷藏','已删除')), "
            "home_path TEXT, updated_at TEXT NOT NULL)"
        )
        c.execute(
            "INSERT INTO copy_storage(copy_id,state,home_path,updated_at) VALUES(21,'已删除',NULL,?)",
            (D.utc_now(),),
        )
    assert [r.copy_id for r in archives.list_archives(lib)] == [10]


def test_list_archives_readonly_no_table(tmp_path):
    db_path = tmp_path / "ro.galdb"
    with store.create_library(str(db_path)) as lib:
        _seed_archive_library(lib)

    before = db_path.read_bytes()
    with store.open_library(str(db_path), readonly=True) as ro:
        rows = archives.list_archives(ro)
        assert len(rows) == 2
        assert archives.get_info(ro, 10) is None
        with pytest.raises(ValueError):
            archives.set_password(ro, 10, "pw")

    assert db_path.read_bytes() == before
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='copy_archive_info'"
        ).fetchone()
        assert tbl is None


def test_set_password_sources(lib):
    _seed_archive_library(lib)

    archives.set_password(lib, 10, "paradox", source="guess")
    archives.set_password(lib, 21, "ignored", source="none")
    by_id = {r.copy_id: r for r in archives.list_archives(lib)}
    assert (by_id[10].password, by_id[10].password_source) == ("paradox", "guess")
    assert (by_id[21].password, by_id[21].password_source) == (None, "none")

    archives.set_password(lib, 10, "忧郁的弟弟")
    assert archives.get_info(lib, 10) == ("忧郁的弟弟", "user", "")

    archives.set_note(lib, 10, "  外层 zip 里还套一层  ")
    assert archives.get_info(lib, 10) == ("忧郁的弟弟", "user", "外层 zip 里还套一层")

    archives.set_password(lib, 10, None)
    assert archives.get_info(lib, 10) == (None, "user", "外层 zip 里还套一层")

    archives.set_note(lib, 10, "   ")
    assert archives.get_info(lib, 10) is None

    archives.set_password(lib, 10, "temp")
    assert archives.get_info(lib, 10) is not None
    archives.set_password(lib, 10, "")
    assert archives.get_info(lib, 10) is None

    with pytest.raises(ValueError):
        archives.set_password(lib, 10, "x", source="maybe")
    with pytest.raises(KeyError):
        archives.set_password(lib, 999, "x")


def test_set_password_rejects_folder_copy(lib):
    _seed_archive_library(lib)
    with pytest.raises(ValueError):
        archives.set_password(lib, 20, "pw")
    with pytest.raises(ValueError):
        archives.set_note(lib, 20, "note")


def test_password_cascade_on_copy_delete(lib):
    _seed_archive_library(lib)
    archives.set_password(lib, 10, "qingju")
    assert archives.get_info(lib, 10) is not None

    with lib.transaction() as c:
        c.execute("DELETE FROM copies WHERE id=10")
        remaining = c.execute(
            "SELECT COUNT(*) FROM copy_archive_info WHERE copy_id=10"
        ).fetchone()[0]
    assert remaining == 0
    assert archives.get_info(lib, 10) is None


def test_library_merge_keeps_passwords(tmp_path):
    src_path = tmp_path / "src.galdb"
    dst_path = tmp_path / "dst.galdb"
    with store.create_library(str(src_path)) as src_lib:
        _seed_archive_library(src_lib)
        archives.set_password(src_lib, 10, "paradox", source="guess")
        archives.set_note(src_lib, 10, "推测密码")
        archives.set_password(src_lib, 21, "ignored", source="none")
        archives.set_note(src_lib, 21, "无密码")

    with store.create_library(str(dst_path)) as dst_lib:
        merge.merge_library(dst_lib, str(src_path))
        merged = {r.path: r for r in archives.list_archives(dst_lib)}

    assert len(merged) == 2
    r1 = merged[r"G:\Gal整理\乙\乙.rar"]
    assert (r1.password, r1.password_source, r1.note) == ("paradox", "guess", "推测密码")
    r2 = merged[r"G:\Gal整理\甲\甲.7z"]
    assert (r2.password, r2.password_source, r2.note) == (None, "none", "无密码")


def test_wall_hides_packed_only(window, app, tmp_path):
    db_path = tmp_path / "wall.galdb"
    with store.create_library(str(db_path)) as lib:
        _seed_archive_library(lib)

    window.open_library_path(str(db_path))
    wait(app, window)
    page = window.library_page
    wall_ids = [w.id for w in page.model.works]
    assert 1 not in wall_ids
    assert set(wall_ids) == {2, 3}
    assert page.segment_counts["全部"] == 2
    assert "压缩包" not in L.FILTERS
    assert all("压缩包" not in label for label, _ in L.STATE_CHIPS)


def test_search_hint_jumps_to_archives(window, app, tmp_path):
    db_path = tmp_path / "hint.galdb"
    with store.create_library(str(db_path)) as lib:
        _seed_archive_library(lib)

    window.open_library_path(str(db_path))
    wait(app, window)
    page = window.library_page
    assert page.archive_hint.isHidden()

    page.search.setText("乙作品")
    app.processEvents()
    assert page.model.rowCount() == 0
    assert page.archive_hint.isVisible()
    assert "还有 1 部只有压缩包，在「压缩包」页" in page.archive_hint.text()

    page.archive_hint.click()
    app.processEvents()
    assert window.screen == "archives"
    assert window.header.navArchives.selected
    assert window.archives_page.active_segment == "packed_only"
    assert window.archives_page.search.text() == "乙作品"
    assert window.archives_page.model.rowCount() == 1
    assert window.archives_page.model.row_at(0).work_id == 1


def test_archives_page_rows_and_copy_password(window, app, tmp_path):
    db_path = tmp_path / "page.galdb"
    with store.create_library(str(db_path)) as lib:
        _seed_archive_library(lib)
        now = D.utc_now()
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO copies(id,work_id,kind,path,path_key,exe_relpath,size_bytes,availability,origin,added_at) "
                "VALUES(31,3,'archive',?,?,NULL,512,'ok','scan',?)",
                (r"G:\Gal整理\丙\丙.zip", D.path_key(r"G:\Gal整理\丙\丙.zip"), now),
            )
        archives.set_password(lib, 10, "paradox", source="guess")
        archives.set_note(lib, 10, "备忘")
        archives.set_password(lib, 21, "secret123", source="user")
        archives.set_password(lib, 31, None, source="none")

    window.open_library_path(str(db_path))
    wait(app, window)
    window.show_archives()
    app.processEvents()

    ap = window.archives_page
    assert window.screen == "archives"
    assert ap.active_segment == "packed_only"
    assert ap.model.rowCount() == 1
    assert "(1)" in ap.tab_packed.text()
    assert "(2)" in ap.tab_unpacked.text()

    pw_idx = ap.model.index(0, 4)
    pw_text = ap.model.data(pw_idx, Qt.ItemDataRole.DisplayRole)
    assert "paradox" in pw_text and "推测" in pw_text

    row0 = ap.model.row_at(0)
    assert ap.copy_password(row0) is True
    assert QApplication.clipboard().text() == "paradox"
    assert "已复制密码" in window.status.message.text()

    ap.set_segment("unpacked")
    app.processEvents()
    assert ap.model.rowCount() == 2
    pw_cells = [
        ap.model.data(ap.model.index(r, 4), Qt.ItemDataRole.DisplayRole)
        for r in range(ap.model.rowCount())
    ]
    assert "secret123" in pw_cells
    assert "不需要" in pw_cells

    # Detail page displays archive password and supports copy button.
    QApplication.clipboard().clear()
    ap.view_work(row0)
    app.processEvents()
    detail = window.library_page.detail
    assert window.screen == "library"
    assert window.library_page.detail_open()
    assert detail.archive_pw_row.isVisible()
    assert "解压密码：paradox" in detail.archive_pw_label.text()
    assert "推测" in detail.archive_pw_label.text()
    detail.archive_pw_copy.click()
    app.processEvents()
    assert QApplication.clipboard().text() == "paradox"
