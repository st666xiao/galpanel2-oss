"""Tests for tap-to-page floating PagerBar, PagerManager, settings, and CarouselRow integration."""
from __future__ import annotations

import gc
import json
import weakref

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QScrollArea,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from galpanel2.ui import pager as P
from galpanel2.ui.externaldialogs import SettingsDialog
from galpanel2.ui.home_page import CarouselRow
from galpanel2.ui.metawidgets import MetaPopover
from galpanel2.ui.settings import Settings
from galpanel2.ui.theme import DAY, MEDIA, NIGHT, SAKURA, load_fonts
from galpanel2.ui.window import Window


@pytest.fixture(scope="module")
def app():
    inst = QApplication.instance() or QApplication([])
    load_fonts()
    return inst


@pytest.fixture
def win(app, tmp_path, monkeypatch):
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(tmp_path / "settings"))
    w = Window()
    w.show()
    QTest.qWait(40)
    yield w
    w.close()
    w.deleteLater()
    QTest.qWait(30)


def _make_list(w: int = 500, h: int = 500, n: int = 200) -> QListWidget:
    lw = QListWidget()
    lw.resize(w, h)
    lw.addItems([f"row {i}" for i in range(n)])
    lw.show()
    QTest.qWait(30)
    return lw


def _bar(area, orientation: Qt.Orientation = Qt.Orientation.Vertical) -> P.PagerBar | None:
    bars = [b for b in area.findChildren(P.PagerBar) if b.isVisible() and b.orientation == orientation]
    assert len(bars) <= 1
    return bars[0] if bars else None


def _btn(bar: P.PagerBar, name: str) -> QAbstractButton:
    btn = bar.findChild(QAbstractButton, name)
    assert btn is not None
    return btn


def _shown_names(bar: P.PagerBar | None) -> set[str]:
    if bar is None:
        return set()
    return {b.objectName() for b in bar.findChildren(QAbstractButton) if b.isVisible()}


def test_size_tiers_and_horizontal_overlap(win):
    for h, expected in (
        (400, {"pagerTop", "pagerUp", "pagerDown", "pagerBottom", "pagerFold"}),
        (160, {"pagerUp", "pagerDown"}),
        (70, {"pagerUp", "pagerDown"}),
        (40, set()),
    ):
        lw = _make_list(w=400, h=h)
        win.pager.sync()
        b = _bar(lw)
        assert _shown_names(b) == expected
        if h == 160:
            assert _btn(b, "pagerUp").y() < _btn(b, "pagerDown").y()
        elif h == 70:
            assert _btn(b, "pagerUp").x() < _btn(b, "pagerDown").x()
        lw.close()

    narrow = _make_list(w=40, h=300)
    win.pager.sync()
    assert _bar(narrow) is None
    narrow.close()

    tbl = QTableWidget(120, 20)
    tbl.resize(220, 320)
    tbl.show()
    QTest.qWait(40)
    win.pager.sync()
    vb = _bar(tbl, Qt.Orientation.Vertical)
    hb = _bar(tbl, Qt.Orientation.Horizontal)
    assert vb is not None and hb is not None
    assert _shown_names(hb) == {"pagerLeft", "pagerRight"}
    assert not vb.geometry().intersects(hb.geometry())
    assert hb.geometry().right() < vb.geometry().left()
    tbl.close()


def test_scroll_per_item_table_autorepeat_and_always_off(win):
    tbl = QTableWidget(200, 30)
    tbl.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)
    tbl.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)
    tbl.resize(600, 500)
    tbl.show()
    QTest.qWait(40)
    win.pager.sync()

    # QHeaderView must never receive a PagerBar
    assert _bar(tbl.horizontalHeader()) is None
    assert _bar(tbl.verticalHeader()) is None

    vb = _bar(tbl, Qt.Orientation.Vertical)
    hb = _bar(tbl, Qt.Orientation.Horizontal)
    assert vb is not None and hb is not None

    for name in ("pagerUp", "pagerDown"):
        b = _btn(vb, name)
        assert b.autoRepeat()
        assert b.autoRepeatDelay() == 400
        assert b.autoRepeatInterval() == 150
    for name in ("pagerTop", "pagerBottom", "pagerFold"):
        assert not _btn(vb, name).autoRepeat()
    for name in ("pagerLeft", "pagerRight"):
        b = _btn(hb, name)
        assert b.autoRepeat()
        assert b.autoRepeatDelay() == 400
        assert b.autoRepeatInterval() == 150

    vsb = tbl.verticalScrollBar()
    hsb = tbl.horizontalScrollBar()
    assert not _btn(vb, "pagerTop").isEnabled()
    assert not _btn(vb, "pagerUp").isEnabled()

    QTest.mouseClick(_btn(vb, "pagerDown"), Qt.MouseButton.LeftButton)
    expected_v = vsb.minimum() + max(1, round(vsb.pageStep() * 0.85))
    assert vsb.value() == expected_v
    assert _btn(vb, "pagerUp").isEnabled()
    assert _btn(vb, "pagerTop").isEnabled()

    QTest.mouseClick(_btn(hb, "pagerRight"), Qt.MouseButton.LeftButton)
    expected_h = hsb.minimum() + max(1, round(hsb.pageStep() * 0.85))
    assert hsb.value() == expected_h
    assert _btn(hb, "pagerLeft").isEnabled()

    # AlwaysOff scrollbars must still get PagerBars when range > 0
    sa = QScrollArea()
    sa.setStyleSheet("QScrollArea > QWidget > QWidget { background: transparent; }")
    sa.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    inner = QWidget()
    inner.setFixedSize(1000, 1000)
    sa.setWidget(inner)
    sa.resize(300, 300)
    sa.show()
    QTest.qWait(30)
    win.pager.sync()
    assert _bar(sa, Qt.Orientation.Vertical) is not None
    assert _bar(sa, Qt.Orientation.Horizontal) is not None
    sa.close()
    tbl.close()


def test_fold_unfold_across_bars_and_compact_unaffected(win):
    a = _make_list(w=400, h=400)
    b = _make_list(w=400, h=400)
    compact = _make_list(w=400, h=150)
    win.pager.sync()

    bar_a = _bar(a)
    bar_b = _bar(b)
    bar_c = _bar(compact)
    assert bar_a and bar_b and bar_c
    assert _btn(bar_a, "pagerFold").toolTip() == "收起翻页按钮"

    QTest.mouseClick(_btn(bar_a, "pagerFold"), Qt.MouseButton.LeftButton)
    win.pager.sync()
    assert win.pager.folded is True
    assert _shown_names(bar_a) == {"pagerFold"}
    assert _shown_names(bar_b) == {"pagerFold"}
    assert _btn(bar_a, "pagerFold").toolTip() == "展开翻页按钮"
    assert _btn(bar_b, "pagerFold").accessibleName() == "展开翻页按钮"
    assert _shown_names(bar_c) == {"pagerUp", "pagerDown"}

    QTest.mouseClick(_btn(bar_b, "pagerFold"), Qt.MouseButton.LeftButton)
    win.pager.sync()
    assert win.pager.folded is False
    assert len(_shown_names(bar_a)) == 5
    assert len(_shown_names(bar_b)) == 5
    assert _btn(bar_a, "pagerFold").toolTip() == "收起翻页按钮"

    a.close()
    b.close()
    compact.close()


def test_settings_dialog_persist_and_screenshot_mode(app, tmp_path, monkeypatch):
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(tmp_path / "settings"))
    w = Window()
    w.show()
    QTest.qWait(40)
    lw = _make_list()
    w.pager.sync()
    assert _bar(lw) is not None

    dlg = SettingsDialog(w)
    box = dlg.findChild(QWidget, "settingsPageButtons")
    assert box is not None and box.isChecked()
    dlg.show()
    QTest.qWait(40)
    w.pager.sync()
    assert any(_bar(sa) is not None for sa in dlg.findChildren(QScrollArea))

    box.setChecked(False)
    dlg.save()
    QTest.qWait(30)
    assert w.pager.enabled is False
    assert _bar(lw) is None

    saved = json.loads(Settings().path.read_text(encoding="utf-8"))
    assert saved["page_buttons"] is False
    dlg.close()

    w2 = Window()
    assert w2.pager.enabled is False
    w2.close()
    w2.deleteLater()

    # screenshot_mode stays disabled even if setting is True
    s = Settings()
    s.data["page_buttons"] = True
    s.save()
    w3 = Window(screenshot_mode=True)
    assert w3.pager.enabled is False
    w3.close()
    w3.deleteLater()

    lw.close()
    w.close()
    w.deleteLater()


def test_meta_popover_stays_open_and_nested_no_drift(win):
    # MetaPopover scrolling should keep the popover open
    class _DummyBrand:
        def __init__(self, i: int):
            self.id = i
            self.name = f"Brand {i}"
            self.aliases = ()

    class _DummyPage(QWidget):
        def __init__(self, owner):
            super().__init__(owner)
            self.owner = owner
            self.brands = {i: _DummyBrand(i) for i in range(1, 80)}
            self.tags = {}
            self.groups = []
            self.brand_button = QWidget(self)
            self.tag_button = QWidget(self)
            self.tag_popover = type("_Noop", (), {"hide": lambda self: None})()

        def meta_state(self, kind, item_id):
            return 0

        def cycle_meta(self, kind, item_id):
            pass

        def meta_context(self, kind, item, pos):
            pass

    host_page = _DummyPage(win)
    host_page.setGeometry(0, 0, 700, 600)
    host_page.show()
    pop = MetaPopover(host_page, "brand")
    host_page.brand_popover = pop
    pop.show_for_button()
    QTest.qWait(40)
    win.pager.sync()

    pbar = _bar(pop.scroll)
    assert pbar is not None
    QTest.mouseClick(_btn(pbar, "pagerDown"), Qt.MouseButton.LeftButton)
    QTest.qWait(20)
    assert pop.isVisible()
    assert pop.scroll.verticalScrollBar().value() > 0
    pop.hide()
    host_page.hide()
    host_page.deleteLater()

    # Nested scroll area stays clipped to outer viewport and never drifts across sync()
    outer = QScrollArea()
    outer.setWidgetResizable(True)
    host = QWidget()
    lay = QVBoxLayout(host)
    inner = QTableWidget(150, 5)
    inner.setFixedHeight(900)
    lay.addWidget(inner)
    lay.addWidget(QLabel("bottom"))
    outer.setWidget(host)
    outer.resize(620, 480)
    outer.show()
    QTest.qWait(40)

    win.pager.sync()
    ibar = _bar(inner)
    assert ibar is not None
    first_geom = ibar.geometry()
    mapped = first_geom.translated(inner.mapTo(outer, QPoint(0, 0)))
    assert outer.viewport().geometry().contains(mapped)
    for _ in range(5):
        win.pager.sync()
        assert ibar.geometry() == first_geom
    outer.close()


def test_deleted_scroll_area_safe_and_no_strong_ref(win):
    lw = _make_list()
    ref = weakref.ref(lw)
    win.pager.sync()
    assert _bar(lw) is not None

    lw.deleteLater()
    QTest.qWait(40)
    win.pager.sync()

    del lw
    gc.collect()
    assert ref() is None


def test_combo_popup_swallows_clicks_and_passes_wheel(win):
    d = QDialog()
    lay = QVBoxLayout(d)
    edit = QLineEdit()
    lay.addWidget(edit)
    lw = QListWidget()
    lw.addItems([f"item {i}" for i in range(250)])
    lay.addWidget(lw)
    d.resize(500, 600)
    d.show()
    edit.setFocus()
    QTest.qWait(50)
    win.pager.sync()

    b = _bar(lw)
    assert b is not None
    # Double-click on bar gap and disabled button must not select items or steal focus
    QTest.mouseDClick(b, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(b.width() // 2, 1))
    up = _btn(b, "pagerUp")
    QTest.mouseClick(d.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, up.mapTo(d, up.rect().center()))
    assert not lw.selectedItems()
    assert lw.currentRow() == -1
    assert d.focusWidget() is edit

    # Wheel events on PagerBar and its buttons are ignored so the scroll area handles them
    vsb = lw.verticalScrollBar()
    before_wheel = vsb.value()
    ev = QWheelEvent(
        QPointF(b.rect().center()),
        QPointF(b.mapToGlobal(b.rect().center())),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(b, ev)
    assert not ev.isAccepted()

    down_btn = _btn(b, "pagerDown")
    ev_btn = QWheelEvent(
        QPointF(down_btn.rect().center()),
        QPointF(down_btn.mapToGlobal(down_btn.rect().center())),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(down_btn, ev_btn)
    assert not ev_btn.isAccepted()

    ev_vp = QWheelEvent(
        QPointF(lw.viewport().rect().center()),
        QPointF(lw.viewport().mapToGlobal(lw.viewport().rect().center())),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(lw.viewport(), ev_vp)
    assert ev_vp.isAccepted()
    assert vsb.value() > before_wheel
    d.close()

    # QComboBox popup keeps open and does not change selection when pager clicked
    combo = QComboBox()
    combo.addItems([f"opt {i}" for i in range(80)])
    combo.setMaxVisibleItems(10)
    combo.resize(260, 30)
    combo.show()
    QTest.qWait(30)
    try:
        combo.showPopup()
        QTest.qWait(80)
        win.pager.sync()
        view = combo.view()
        vbar = _bar(view)
        assert vbar is not None
        QTest.mouseClick(_btn(vbar, "pagerDown"), Qt.MouseButton.LeftButton)
        QTest.qWait(30)
        assert view.isVisible()
        assert combo.currentIndex() == 0
        assert view.verticalScrollBar().value() > 0
    finally:
        combo.hidePopup()
        combo.close()


def test_carousel_row_arrows_and_setting_toggle(win, monkeypatch):
    cards = []
    for _ in range(20):
        c = QWidget()
        c.setFixedSize(150, 200)
        cards.append(c)
    row = CarouselRow(win, "title", "sub", cards)
    monkeypatch.setattr(row, "underMouse", lambda: False)
    row.resize(780, 280)
    row.show()
    QTest.qWait(60)
    win.pager.sync()

    assert row._scroll.property("pagerSkip") is True
    assert _bar(row._scroll, Qt.Orientation.Horizontal) is None
    assert row._right_btn.isVisible()
    assert not row._left_btn.isVisible()
    assert row._right_btn.width() == 44 and row._right_btn.height() == 44

    # Leave event must not hide arrows while page_buttons is enabled
    row.leaveEvent(QEvent(QEvent.Type.Leave))
    QTest.qWait(20)
    assert row._right_btn.isVisible()

    sb = row._scroll.horizontalScrollBar()
    row._right_btn.click()
    QTest.qWait(20)
    assert sb.value() == max(1, round(sb.pageStep() * 0.85))
    assert row._left_btn.isVisible()

    # Turning setting off immediately reverts to hover-only 36x36 chevrons with 480px step
    win.pager.set_enabled(False)
    QTest.qWait(30)
    assert row._right_btn.width() == 36 and row._right_btn.height() == 36
    assert not row._right_btn.isVisible()
    assert not row._left_btn.isVisible()

    prev = sb.value()
    row._right_btn.click()
    assert sb.value() == min(sb.maximum(), prev + 480)
    row.close()


def test_theme_switch_repaints_cleanly(win):
    lw = _make_list()
    win.pager.sync()
    b = _bar(lw)
    assert b is not None
    for th in (DAY, NIGHT, MEDIA, SAKURA):
        win.theme = th
        win.apply_theme()
        b.repaint()
        for child in b.findChildren(QAbstractButton):
            child.repaint()
    lw.close()
