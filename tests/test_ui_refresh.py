"""Tests for Architecture 1 + Style A UI refresh."""
import json
from pathlib import Path

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton

from galpanel2.core import repository as repo, shelf, store
from galpanel2.ui import library as L
from galpanel2.ui.settings import Settings
from galpanel2.ui.theme import FAMILIES, MEDIA, font, load_fonts, set_active_theme
from test_emby_ui import _make_lib, _opened
from test_ui import app, wait, window  # noqa: F401


def test_style_a_tokens_and_editorial_font(app):
    load_fonts()
    for role in ("frame", "seal", "seal_tint", "card_elev", "line_hi"):
        assert role in MEDIA.roles
    assert MEDIA.roles["on_accent"] == "#14110B"
    set_active_theme("media")
    assert font("title", 20).family() == font("body", 20).family()
    assert font("editorial", 20).family() == FAMILIES["editorial"]


def test_blurred_pixmap_and_cover_cache():
    img = QImage(320, 180, QImage.Format.Format_RGB32)
    img.fill(QColor("#D06040"))
    pix = QPixmap.fromImage(img)
    blurred = L.make_blurred_pixmap(pix, 160, 240)
    assert not blurred.isNull() and (blurred.width(), blurred.height()) == (160, 240)
    assert L.make_blurred_pixmap(QPixmap(), 160, 240).isNull()

    cache = L.CoverCache()
    work = type("W", (), {"id": 7})()
    cache.load([work], {7: img})
    assert cache.get_blurred_card(7).size().toTuple() == (160, 240)
    assert cache.get_blurred_hero(7).size().toTuple() == (480, 220)


def test_aspect_toggle_switches_cards_and_persists(window, app, tmp_path, monkeypatch):
    page = _opened(window, app, _make_lib(tmp_path))
    delegate = page.view.itemDelegate()
    assert delegate.aspect_mode == "portrait"
    portrait_h = delegate.card_height()

    window.screenshot_mode = False
    QTest.mouseClick(page.aspect_toggle.wide_btn, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert delegate.aspect_mode == "wide"
    assert delegate.card_height() < portrait_h
    assert page.aspect_toggle.wide_btn.isChecked()
    assert Settings().data["wall_aspect"] == "wide"

    QTest.mouseClick(page.aspect_toggle.portrait_btn, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert delegate.aspect_mode == "portrait"
    assert delegate.card_height() == portrait_h
    assert Settings().data["wall_aspect"] == "portrait"


def test_quick_play_hover_click_and_archives_guard(window, app, tmp_path, monkeypatch):
    lib_path = _make_lib(tmp_path)
    missing_dir = tmp_path / "missing-game"
    archive_file = tmp_path / "packed-game.zip"
    archive_file.write_bytes(b"PK\x03\x04")
    with store.open_library(str(lib_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,hidden,added_at,updated_at) VALUES(4,'u4','MissingWork',0,'2020-01-01','2020-01-01')"
            )
            c.execute(
                "INSERT INTO copies(work_id,source_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                "VALUES(4,NULL,'folder',?,?, 'game.exe','missing','scan','2020-01-01')",
                (str(missing_dir), str(missing_dir).casefold()),
            )
            c.execute(
                "INSERT INTO works(id,uuid,title,hidden,added_at,updated_at) VALUES(5,'u5','ArchiveWork',0,'2020-01-01','2020-01-01')"
            )
            c.execute(
                "INSERT INTO copies(work_id,source_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                "VALUES(5,NULL,'archive',?,?,NULL,'ok','scan','2020-01-01')",
                (str(archive_file), str(archive_file).casefold()),
            )

    monkeypatch.setattr(window, "check_work_files", lambda *a, **k: False)
    page = _opened(window, app, lib_path)
    started = []
    monkeypatch.setattr(window, "start_game", lambda wid, cid=None: started.append((wid, cid)))

    delegate = page.view.itemDelegate()
    row0 = next(
        r for r in range(page.model.rowCount())
        if page.model.index(r, 0).data(Qt.ItemDataRole.UserRole).id == 1
    )
    idx0 = page.model.index(row0, 0)
    rect0 = page.view.visualRect(idx0)
    work0 = idx0.data(Qt.ItemDataRole.UserRole)
    play = delegate.play_rect(rect0, work0)
    assert play is not None

    # Clicking the play button area while NOT hovered must open detail rather than launch.
    delegate.hover_row = -1
    page.view.viewport().update()
    app.processEvents()
    QTest.mouseClick(page.view.viewport(), Qt.MouseButton.LeftButton, pos=play.center().toPoint())
    assert started == [] and page.detail_open()
    page.close_detail()

    # Hovering row0 explicitly and clicking ▶ launches directly with copy_id=None.
    delegate.hover_row = row0
    page.view.viewport().update()
    app.processEvents()
    QTest.mouseClick(page.view.viewport(), Qt.MouseButton.LeftButton, pos=play.center().toPoint())
    assert started == [(work0.id, None)]
    assert not page.detail_open()

    # Missing and archive-only works expose no quick-play hit target.
    for row in range(page.model.rowCount()):
        idx = page.model.index(row, 0)
        w = idx.data(Qt.ItemDataRole.UserRole)
        if w.id in (4, 5):
            assert delegate.play_rect(page.view.visualRect(idx), w) is None


def test_sidebar_resume_card_tiles_and_detail_button_hierarchy(window, app, tmp_path):
    page = _opened(window, app, _make_lib(tmp_path))
    assert page.resume_card.isVisible() and page.resume_card.work.id == 1
    assert isinstance(page.status_buttons["想玩"], L.StatusTileButton)
    assert isinstance(page.location_buttons["全部"], L.LocationChip)
    assert page.shiori_bookplate.isVisible()

    page.open_detail(1)
    app.processEvents()
    d = page.detail
    assert d.start_button.height() >= 44
    assert d.open_button.height() < d.start_button.height()
    assert d.find_button.height() <= d.open_button.height()
    assert d.findChild(QAbstractButton, "detailMore").isVisible()
