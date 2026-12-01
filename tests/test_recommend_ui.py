"""Phase 1 UI tests: TagChip navigation, clickable Detail subtitle, discover bar, history stack."""
import uuid

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton

from galpanel2.core import meta as M, recommend as REC, store
from galpanel2.ui.discover_widgets import RecCard
from galpanel2.ui.library import TagChip
from test_ui import app, wait, window  # noqa: F401


@pytest.fixture
def rec_library(tmp_path):
    path = tmp_path / "rec_ui.galdb"
    with store.create_library(str(path)) as lib:
        with lib.transaction() as c:
            for wid, title in (
                (1, "Alpha Target"),
                (2, "Bravo Similar"),
                (3, "Charlie BrandSibling"),
                (4, "Delta Plain"),
            ):
                c.execute(
                    "INSERT INTO works(id,uuid,title,developer,hidden,added_at,updated_at) "
                    "VALUES(?,?,?,'',0,'2024-01-01T00:00:00Z','2024-01-01T00:00:00Z')",
                    (wid, str(uuid.uuid4()), title),
                )
        b1 = M.create_brand(lib, "Atelier One")
        b2 = M.create_brand(lib, "Atelier Two")
        t_ntr = M.create_tag(lib, "NTR", 4)
        t_wife = M.create_tag(lib, "人妻", 4)
        t_adv = M.create_tag(lib, "ADV", 3)
        M.set_work_meta(lib, 1, 1, [b1], [t_ntr, t_wife, t_adv])
        M.set_work_meta(lib, 2, 1, [b2], [t_ntr, t_wife, t_adv])
        M.set_work_meta(lib, 3, 1, [b1], [t_adv])
        # Work 4 deliberately has no brands or tags.
    return path, b1, b2, t_ntr, t_wife, t_adv


def _open(window, app, path):
    window.open_library_path(str(path))
    wait(app, window)
    window.resize(1440, 860)
    app.processEvents()
    return window.library_page


def test_tag_chip_closes_detail_and_filters_even_when_already_selected(window, app, rec_library):
    path, b1, b2, t_ntr, t_wife, t_adv = rec_library
    page = _open(window, app, path)

    page.open_detail(1)
    app.processEvents()
    assert page.detail_open()

    chip = next(c for c in page.detail.facts.findChildren(TagChip) if c.text() == "NTR")
    QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert not page.detail_open()
    assert page.meta_filter.tags_in == {t_ntr}
    assert sorted(page.visible_work_ids()) == [1, 2]

    # Clicking the same TagChip again while already filtered must still close detail.
    page.open_detail(1)
    app.processEvents()
    assert page.detail_open()
    chip2 = next(c for c in page.detail.facts.findChildren(TagChip) if c.text() == "NTR")
    QTest.mouseClick(chip2, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert not page.detail_open()
    assert page.meta_filter.tags_in == {t_ntr}


def test_subtitle_brand_link_preserves_byline_and_navigates(window, app, rec_library):
    path, b1, b2, *_ = rec_library
    page = _open(window, app, path)
    page.open_detail(1)
    app.processEvents()

    d = page.detail
    assert d.byline_text() == "Atelier One"
    assert f'href="brandpage:{b1}"' in d.subtitle.text()

    d.activate_link(f"brandpage:{b1}")
    app.processEvents()
    assert window.screen == "brands"
    assert window.brands_page.selected_brand_id == b1

    QTest.mouseClick(window.brands_page.filter_lib_btn, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert window.screen == "library"
    assert not page.detail_open()
    assert page.meta_filter.brands_in == {b1}
    assert sorted(page.visible_work_ids()) == [1, 3]


def test_discover_section_tabs_cards_follow_and_history_stack(window, app, rec_library):
    path, b1, b2, *_ = rec_library
    page = _open(window, app, path)

    # Work 4 has no brands/tags/links -> discover section stays hidden.
    page.open_detail(4)
    app.processEvents()
    assert page.detail.discover_section.isHidden()

    # Work 1 has both similar works and same-brand works.
    page.open_detail(1)
    app.processEvents()
    sec = page.detail.discover_section
    assert not sec.isHidden()
    assert "同厂商 (1)" in sec.tab_same_brand.text()
    cards = sec.grid.findChildren(RecCard)
    assert [c.item.work_id for c in cards][:2] == [2, 3]

    # Switch to external scope -> empty hint shown cleanly.
    QTest.mouseClick(sec.scope_buttons["external"], Qt.MouseButton.LeftButton)
    app.processEvents()
    assert sec.empty_hint.isVisible() and sec.grid.isHidden()

    # Switch to same-brand tab -> follow brand + see Charlie.
    QTest.mouseClick(sec.tab_same_brand, Qt.MouseButton.LeftButton)
    app.processEvents()
    sb_cards = sec.grid.findChildren(RecCard)
    assert [c.item.work_id for c in sb_cards] == [3]
    assert sec.follow_button.isVisible()
    QTest.mouseClick(sec.follow_button, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert b1 in REC.list_brand_follows(window.lib)
    assert "已关注" in sec.follow_button.text()

    # Re-query cards after snapshot refresh rebuilt the grid, then navigate via card.
    sb_cards = sec.grid.findChildren(RecCard)
    QTest.mouseClick(sb_cards[0], Qt.MouseButton.LeftButton)
    app.processEvents()
    assert page.detail.work.id == 3
    assert "返回" in page.detail.back_button.text() and "上一部" in page.detail.back_button.text()

    QTest.mouseClick(page.detail.back_button, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert page.detail_open() and page.detail.work.id == 1
    assert page.detail.back_button.text() == "← 返回"

    QTest.mouseClick(page.detail.back_button, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert not page.detail_open()
