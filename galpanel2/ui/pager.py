"""Touch/remote-friendly floating tap-to-page buttons for scrollable areas."""
from __future__ import annotations

import weakref

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QApplication,
    QHeaderView,
    QWidget,
)
import shiboken6

from .widgets import rounded

BTN_SIZE = 44
BTN_GAP = 2
BAR_PAD = 2
BAR_MARGIN = 6

BAR_W_1 = BTN_SIZE + 2 * BAR_PAD          # 48
BAR_H_1 = BTN_SIZE + 2 * BAR_PAD          # 48
BAR_H_FULL = 5 * BTN_SIZE + 4 * BTN_GAP + 2 * BAR_PAD  # 232 (5 * 44 + 12)
BAR_H_2V = 2 * BTN_SIZE + BTN_GAP + 2 * BAR_PAD        # 94
BAR_W_2H = 2 * BTN_SIZE + BTN_GAP + 2 * BAR_PAD        # 94

SYNC_INTERVAL_MS = 250
REPEAT_DELAY_MS = 400
REPEAT_INTERVAL_MS = 150


class _PagerButton(QAbstractButton):
    """44x44 vector-drawn paging button with no focus steal and live theme lookup."""

    def __init__(
        self,
        owner,
        icon_kind: str,
        object_name: str,
        label: str,
        *,
        auto_repeat: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.owner = owner
        self._icon_kind = icon_kind
        self.setObjectName(object_name)
        self.setFixedSize(BTN_SIZE, BTN_SIZE)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoFillBackground(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(label)
        self.setAccessibleName(label)
        if auto_repeat:
            self.setAutoRepeat(True)
            self.setAutoRepeatDelay(REPEAT_DELAY_MS)
            self.setAutoRepeatInterval(REPEAT_INTERVAL_MS)

    def set_kind_and_label(self, icon_kind: str, label: str) -> None:
        changed = False
        if self._icon_kind != icon_kind:
            self._icon_kind = icon_kind
            changed = True
        if self.toolTip() != label:
            self.setToolTip(label)
            self.setAccessibleName(label)
            changed = True
        if changed:
            self.update()

    def changeEvent(self, event) -> None:
        if event.type() == event.Type.EnabledChange:
            self.setCursor(
                Qt.CursorShape.PointingHandCursor
                if self.isEnabled()
                else Qt.CursorShape.ArrowCursor
            )
            self.update()
        super().changeEvent(event)

    def enterEvent(self, event) -> None:
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.update()
        super().leaveEvent(event)

    def wheelEvent(self, event) -> None:
        event.ignore()

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        enabled = self.isEnabled()
        if enabled and self.isDown():
            rounded(
                p,
                QRectF(self.rect()).adjusted(2.5, 2.5, -2.5, -2.5),
                t.color("usube", 220),
                9,
                t.color("beni", 200),
                1,
            )
            icon_color = t.color("beni")
        elif enabled and self.underMouse():
            rounded(
                p,
                QRectF(self.rect()).adjusted(2.5, 2.5, -2.5, -2.5),
                t.color("card_elev", 235),
                9,
                t.color("beni", 180),
                1,
            )
            icon_color = t.color("ink")
        elif enabled:
            icon_color = t.color("ink")
        else:
            icon_color = t.color("faint", 110)

        pen = QPen(
            icon_color,
            2.0,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        kind = self._icon_kind

        if kind == "up":
            p.drawLine(QPointF(cx - 6, cy + 3), QPointF(cx, cy - 3))
            p.drawLine(QPointF(cx, cy - 3), QPointF(cx + 6, cy + 3))
        elif kind == "down":
            p.drawLine(QPointF(cx - 6, cy - 3), QPointF(cx, cy + 3))
            p.drawLine(QPointF(cx, cy + 3), QPointF(cx + 6, cy - 3))
        elif kind == "top":
            p.drawLine(QPointF(cx - 6, cy - 6), QPointF(cx + 6, cy - 6))
            p.drawLine(QPointF(cx - 6, cy + 5), QPointF(cx, cy - 1))
            p.drawLine(QPointF(cx, cy - 1), QPointF(cx + 6, cy + 5))
        elif kind == "bottom":
            p.drawLine(QPointF(cx - 6, cy - 5), QPointF(cx, cy + 1))
            p.drawLine(QPointF(cx, cy + 1), QPointF(cx + 6, cy - 5))
            p.drawLine(QPointF(cx - 6, cy + 6), QPointF(cx + 6, cy + 6))
        elif kind == "left":
            p.drawLine(QPointF(cx + 3, cy - 6), QPointF(cx - 3, cy))
            p.drawLine(QPointF(cx - 3, cy), QPointF(cx + 3, cy + 6))
        elif kind == "right":
            p.drawLine(QPointF(cx - 3, cy - 6), QPointF(cx + 3, cy))
            p.drawLine(QPointF(cx + 3, cy), QPointF(cx - 3, cy + 6))
        elif kind == "fold":
            p.drawLine(QPointF(cx - 5, cy - 7), QPointF(cx, cy - 2))
            p.drawLine(QPointF(cx, cy - 2), QPointF(cx + 5, cy - 7))
            p.drawLine(QPointF(cx - 5, cy + 7), QPointF(cx, cy + 2))
            p.drawLine(QPointF(cx, cy + 2), QPointF(cx + 5, cy + 7))
        elif kind == "unfold":
            p.drawLine(QPointF(cx - 5, cy - 2), QPointF(cx, cy - 7))
            p.drawLine(QPointF(cx, cy - 7), QPointF(cx + 5, cy - 2))
            p.drawLine(QPointF(cx - 5, cy + 2), QPointF(cx, cy + 7))
            p.drawLine(QPointF(cx, cy + 7), QPointF(cx + 5, cy + 2))


class PagerBar(QWidget):
    """Floating capsule bar of paging buttons parented to a QAbstractScrollArea."""

    def __init__(self, manager: PagerManager, area: QAbstractScrollArea, orientation: Qt.Orientation):
        super().__init__(area)
        self.setObjectName("pagerBar")
        # Stop ClickFocus propagation before it reaches the parent scroll area;
        # PagerManager immediately restores the previous focus widget if focused.
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

        self._manager_ref = weakref.ref(manager)
        self.owner = manager.owner
        self.orientation = orientation

        self._mode: str | None = None
        self._rect = QRect()
        self._can_prev: bool | None = None
        self._can_next: bool | None = None

        if orientation == Qt.Orientation.Vertical:
            self._btn_top = _PagerButton(self.owner, "top", "pagerTop", "到顶", parent=self)
            self._btn_up = _PagerButton(self.owner, "up", "pagerUp", "上一页", auto_repeat=True, parent=self)
            self._btn_down = _PagerButton(self.owner, "down", "pagerDown", "下一页", auto_repeat=True, parent=self)
            self._btn_bottom = _PagerButton(self.owner, "bottom", "pagerBottom", "到底", parent=self)
            self._btn_fold = _PagerButton(self.owner, "fold", "pagerFold", "收起翻页按钮", parent=self)

            self._btn_top.clicked.connect(self._on_top_clicked)
            self._btn_up.clicked.connect(self._on_up_clicked)
            self._btn_down.clicked.connect(self._on_down_clicked)
            self._btn_bottom.clicked.connect(self._on_bottom_clicked)
            self._btn_fold.clicked.connect(self._on_fold_clicked)
        else:
            self._btn_left = _PagerButton(self.owner, "left", "pagerLeft", "向左", auto_repeat=True, parent=self)
            self._btn_right = _PagerButton(self.owner, "right", "pagerRight", "向右", auto_repeat=True, parent=self)

            self._btn_left.clicked.connect(self._on_up_clicked)
            self._btn_right.clicked.connect(self._on_down_clicked)

        sb = self._scrollbar()
        if sb is not None:
            sb.valueChanged.connect(self._on_sb_changed)
            sb.rangeChanged.connect(self._on_sb_range_changed)

        self.hide()

    @property
    def area(self) -> QAbstractScrollArea | None:
        if not shiboken6.isValid(self):
            return None
        p = self.parentWidget()
        if p is not None and shiboken6.isValid(p) and isinstance(p, QAbstractScrollArea):
            return p
        return None

    def _scrollbar(self):
        a = self.area
        if a is None:
            return None
        sb = (
            a.verticalScrollBar()
            if self.orientation == Qt.Orientation.Vertical
            else a.horizontalScrollBar()
        )
        if sb is not None and shiboken6.isValid(sb):
            return sb
        return None

    @Slot()
    def _on_top_clicked(self) -> None:
        self._scroll_to_edge(-1)

    @Slot()
    def _on_up_clicked(self) -> None:
        self._scroll_page(-1)

    @Slot()
    def _on_down_clicked(self) -> None:
        self._scroll_page(1)

    @Slot()
    def _on_bottom_clicked(self) -> None:
        self._scroll_to_edge(1)

    @Slot()
    def _on_fold_clicked(self) -> None:
        mgr = self._manager_ref()
        if mgr is not None and shiboken6.isValid(mgr):
            mgr.toggle_folded()

    @Slot(int)
    def _on_sb_changed(self, _value: int) -> None:
        if self.isVisible():
            self.sync_enabled_state()

    @Slot(int, int)
    def _on_sb_range_changed(self, _min: int, _max: int) -> None:
        if self.isVisible():
            self.sync_enabled_state()

    def _scroll_page(self, direction: int) -> None:
        sb = self._scrollbar()
        if sb is None:
            return
        step = max(1, round(sb.pageStep() * 0.85))
        target = max(sb.minimum(), min(sb.maximum(), sb.value() + direction * step))
        sb.setValue(target)
        self.sync_enabled_state()

    def _scroll_to_edge(self, direction: int) -> None:
        sb = self._scrollbar()
        if sb is None:
            return
        sb.setValue(sb.minimum() if direction < 0 else sb.maximum())
        self.sync_enabled_state()

    def sync_enabled_state(self) -> None:
        sb = self._scrollbar()
        if sb is None:
            return
        self._apply_enabled(sb.value() > sb.minimum(), sb.value() < sb.maximum())

    def _apply_enabled(self, can_prev: bool, can_next: bool) -> None:
        if can_prev == self._can_prev and can_next == self._can_next:
            return
        self._can_prev = can_prev
        self._can_next = can_next
        if self.orientation == Qt.Orientation.Vertical:
            self._btn_top.setEnabled(can_prev)
            self._btn_up.setEnabled(can_prev)
            self._btn_down.setEnabled(can_next)
            self._btn_bottom.setEnabled(can_next)
        else:
            self._btn_left.setEnabled(can_prev)
            self._btn_right.setEnabled(can_next)

    def apply_state(self, mode: str, rect: QRect, can_prev: bool, can_next: bool) -> None:
        if mode != self._mode:
            if self.orientation == Qt.Orientation.Vertical:
                step = BTN_SIZE + BTN_GAP
                if mode == "full":
                    self._btn_fold.set_kind_and_label("fold", "收起翻页按钮")
                    for idx, b in enumerate((
                        self._btn_top,
                        self._btn_up,
                        self._btn_down,
                        self._btn_bottom,
                        self._btn_fold,
                    )):
                        b.move(BAR_PAD, BAR_PAD + idx * step)
                        b.show()
                elif mode == "folded":
                    for b in (self._btn_top, self._btn_up, self._btn_down, self._btn_bottom):
                        b.hide()
                    self._btn_fold.set_kind_and_label("unfold", "展开翻页按钮")
                    self._btn_fold.move(BAR_PAD, BAR_PAD)
                    self._btn_fold.show()
                elif mode == "compact_v":
                    for b in (self._btn_top, self._btn_bottom, self._btn_fold):
                        b.hide()
                    self._btn_up.move(BAR_PAD, BAR_PAD)
                    self._btn_down.move(BAR_PAD, BAR_PAD + step)
                    self._btn_up.show()
                    self._btn_down.show()
                elif mode == "compact_h":
                    for b in (self._btn_top, self._btn_bottom, self._btn_fold):
                        b.hide()
                    self._btn_up.move(BAR_PAD, BAR_PAD)
                    self._btn_down.move(BAR_PAD + step, BAR_PAD)
                    self._btn_up.show()
                    self._btn_down.show()
            else:
                step = BTN_SIZE + BTN_GAP
                self._btn_left.move(BAR_PAD, BAR_PAD)
                self._btn_right.move(BAR_PAD + step, BAR_PAD)
                self._btn_left.show()
                self._btn_right.show()
            self._mode = mode

        if rect != self._rect or self.geometry() != rect:
            self.setGeometry(rect)
            self._rect = QRect(rect)

        self._apply_enabled(can_prev, can_next)

        if not self.isVisible():
            self.show()
            self.raise_()

    def refresh_theme(self) -> None:
        if not self.isVisible():
            return
        self.update()
        for child in self.findChildren(_PagerButton):
            if child.isVisible():
                child.update()

    def mousePressEvent(self, event) -> None:
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        event.accept()

    def contextMenuEvent(self, event) -> None:
        event.accept()

    def wheelEvent(self, event) -> None:
        event.ignore()

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rounded(
            p,
            QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5),
            t.color("card", 204),
            12,
            t.color("line_hi", 210),
            1,
        )


class PagerManager(QObject):
    """Periodically attaches floating PagerBars to visible overflowing scroll areas."""

    enabled_changed = Signal(bool)

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self._enabled = False
        self._folded = False
        self._focus_hooked = False
        self._bars: dict[tuple[int, Qt.Orientation], weakref.ref[PagerBar]] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(SYNC_INTERVAL_MS)
        self._timer.timeout.connect(self.sync)

    @Slot(object, object)
    def _on_focus_changed(self, old, now) -> None:
        if isinstance(now, PagerBar) and shiboken6.isValid(now) and now._manager_ref() is self:
            if (
                old is not None
                and shiboken6.isValid(old)
                and not isinstance(old, PagerBar)
                and old.window() is now.window()
            ):
                old.setFocus(Qt.FocusReason.OtherFocusReason)
            else:
                now.clearFocus()

    def _set_focus_hook(self, active: bool) -> None:
        app = QApplication.instance()
        if app is None:
            return
        if active and not self._focus_hooked:
            app.focusChanged.connect(self._on_focus_changed)
            self._focus_hooked = True
        elif not active and self._focus_hooked:
            try:
                app.focusChanged.disconnect(self._on_focus_changed)
            except (RuntimeError, TypeError):
                pass
            self._focus_hooked = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def folded(self) -> bool:
        return self._folded

    @folded.setter
    def folded(self, value: bool) -> None:
        self.set_folded(value)

    def set_folded(self, folded: bool) -> None:
        flag = bool(folded)
        if flag == self._folded:
            return
        self._folded = flag
        if self._enabled:
            self.sync()

    def toggle_folded(self) -> None:
        self.set_folded(not self._folded)

    def set_enabled(self, enabled: bool) -> None:
        flag = bool(enabled)
        changed = flag != self._enabled
        self._enabled = flag
        if flag:
            self._set_focus_hook(True)
            if not self._timer.isActive():
                self._timer.start()
            self.sync()
        else:
            self._timer.stop()
            self._set_focus_hook(False)
            for b_ref in list(self._bars.values()):
                b = b_ref()
                if b is not None and shiboken6.isValid(b):
                    b.hide()
                    b.setParent(None)
                    b.deleteLater()
            self._bars.clear()

        if changed:
            self.enabled_changed.emit(flag)
            home = getattr(self.owner, "home_page", None)
            if home is not None and hasattr(home, "on_pager_setting_changed"):
                home.on_pager_setting_changed()

    def stop(self) -> None:
        self.set_enabled(False)

    def refresh_theme(self) -> None:
        for b_ref in list(self._bars.values()):
            b = b_ref()
            if b is not None and shiboken6.isValid(b):
                b.refresh_theme()

    def _get_or_create_bar(
        self, area: QAbstractScrollArea, orientation: Qt.Orientation, cpp_ptr: int
    ) -> PagerBar:
        key = (cpp_ptr, orientation)
        b_ref = self._bars.get(key)
        if b_ref is not None:
            b = b_ref()
            if b is not None and shiboken6.isValid(b):
                p = b.parentWidget()
                if p is not None and shiboken6.isValid(p) and int(shiboken6.getCppPointer(p)[0]) == cpp_ptr:
                    return b
                b.hide()
                b.setParent(None)
                b.deleteLater()
        bar = PagerBar(self, area, orientation)
        self._bars[key] = weakref.ref(bar)
        return bar

    def _visible_viewport_rect(
        self, area: QAbstractScrollArea, vp: QWidget, cpp_ptr: int
    ) -> QRect:
        vp_pos = vp.mapTo(area, QPoint(0, 0))
        vp_geom = QRect(vp_pos, vp.size())
        vis_reg = vp.visibleRegion()

        # Restore any portion of viewport covered by our own PagerBars so bars
        # never shrink the apparent visible region on subsequent sync ticks.
        for orient in (Qt.Orientation.Vertical, Qt.Orientation.Horizontal):
            b_ref = self._bars.get((cpp_ptr, orient))
            if b_ref is None:
                continue
            b = b_ref()
            if b is not None and shiboken6.isValid(b) and b.isVisible():
                p = b.parentWidget()
                if p is None or not shiboken6.isValid(p) or int(shiboken6.getCppPointer(p)[0]) != cpp_ptr:
                    continue
                b_reg = b.visibleRegion()
                if not b_reg.isEmpty():
                    delta = b.pos() - vp_pos
                    vis_reg = vis_reg.united(b_reg.translated(delta).intersected(vp.rect()))

        if vis_reg.isEmpty():
            return QRect()

        vis = vis_reg.boundingRect().translated(vp_pos).intersected(vp_geom)
        if vis.isEmpty():
            return QRect()

        vsb = area.verticalScrollBar()
        if vsb is not None and shiboken6.isValid(vsb) and vsb.isVisible():
            vsb_rect = QRect(vsb.mapTo(area, QPoint(0, 0)), vsb.size())
            if vsb_rect.intersects(vis) and vsb_rect.left() > vis.left():
                vis.setRight(min(vis.right(), vsb_rect.left() - 1))

        hsb = area.horizontalScrollBar()
        if hsb is not None and shiboken6.isValid(hsb) and hsb.isVisible():
            hsb_rect = QRect(hsb.mapTo(area, QPoint(0, 0)), hsb.size())
            if hsb_rect.intersects(vis) and hsb_rect.top() > vis.top():
                vis.setBottom(min(vis.bottom(), hsb_rect.top() - 1))

        return vis

    @Slot()
    def sync(self) -> None:
        if not self._enabled:
            return

        active_keys: set[tuple[int, Qt.Orientation]] = set()
        seen_areas: set[int] = set()
        areas: list[tuple[int, QAbstractScrollArea]] = []

        # Keep top-level wrappers alive for the duration of sync() so Shiboken
        # does not invalidate C++-owned child wrappers (e.g. QComboBox's view).
        tops = QApplication.topLevelWidgets()
        visible_top_ptrs = {
            int(shiboken6.getCppPointer(t)[0])
            for t in tops
            if shiboken6.isValid(t) and t.isVisible() and not t.isMinimized()
        }
        for top in tops:
            if not shiboken6.isValid(top) or not top.isVisible() or top.isMinimized():
                continue
            # Skip popup containers (e.g. QComboBoxPrivateContainer) whose parent's
            # window is already a visible top-level widget; scanning them via
            # findChildren causes Shiboken to invalidate child wrappers when the
            # ephemeral C++-owned container wrapper is released.
            parent_w = top.parentWidget()
            if parent_w is not None and shiboken6.isValid(parent_w):
                parent_win = parent_w.window()
                if (
                    parent_win is not None
                    and shiboken6.isValid(parent_win)
                    and parent_win is not top
                    and int(shiboken6.getCppPointer(parent_win)[0]) in visible_top_ptrs
                ):
                    continue
            if isinstance(top, QAbstractScrollArea):
                t_ptr = int(shiboken6.getCppPointer(top)[0])
                if t_ptr not in seen_areas:
                    seen_areas.add(t_ptr)
                    areas.append((t_ptr, top))
            for child in top.findChildren(QAbstractScrollArea):
                if not shiboken6.isValid(child):
                    continue
                c_ptr = int(shiboken6.getCppPointer(child)[0])
                if c_ptr not in seen_areas:
                    seen_areas.add(c_ptr)
                    areas.append((c_ptr, child))

        for cpp_ptr, area in areas:
            if not shiboken6.isValid(area) or not area.isVisible():
                continue
            if isinstance(area, QHeaderView) or bool(area.property("pagerSkip")):
                continue
            vp = area.viewport()
            if vp is None or not shiboken6.isValid(vp) or not vp.isVisible():
                continue

            vsb = area.verticalScrollBar()
            hsb = area.horizontalScrollBar()
            need_v = vsb is not None and shiboken6.isValid(vsb) and vsb.maximum() > vsb.minimum()
            need_h = hsb is not None and shiboken6.isValid(hsb) and hsb.maximum() > hsb.minimum()
            if not need_v and not need_h:
                continue

            vis = self._visible_viewport_rect(area, vp, cpp_ptr)
            if vis.isEmpty():
                continue

            v_rect: QRect | None = None
            if need_v:
                vh = vis.height()
                if vh >= 5 * BTN_SIZE + 12:
                    if self._folded:
                        mode, bw, bh = "folded", BAR_W_1, BAR_H_1
                    else:
                        mode, bw, bh = "full", BAR_W_1, BAR_H_FULL
                elif vh >= 100:
                    mode, bw, bh = "compact_v", BAR_W_1, BAR_H_2V
                elif vh >= 48:
                    mode, bw, bh = "compact_h", BAR_W_2H, BAR_H_1
                else:
                    mode, bw, bh = None, 0, 0

                if mode is not None and vis.width() >= bw + BAR_MARGIN:
                    bx = vis.left() + vis.width() - bw - BAR_MARGIN
                    by = vis.top() + (vh - bh) // 2
                    v_rect = QRect(bx, by, bw, bh)
                    v_bar = self._get_or_create_bar(area, Qt.Orientation.Vertical, cpp_ptr)
                    v_bar.apply_state(
                        mode,
                        v_rect,
                        vsb.value() > vsb.minimum(),
                        vsb.value() < vsb.maximum(),
                    )
                    active_keys.add((cpp_ptr, Qt.Orientation.Vertical))

            if need_h and vis.width() >= 100 and vis.height() >= 48:
                bw, bh = BAR_W_2H, BAR_H_1
                bx = vis.left() + (vis.width() - bw) // 2
                by = max(vis.top(), vis.top() + vis.height() - bh - BAR_MARGIN)
                h_rect = QRect(bx, by, bw, bh)
                if v_rect is not None and h_rect.intersects(v_rect):
                    shifted_x = v_rect.left() - bw - BAR_MARGIN
                    if shifted_x < vis.left():
                        shifted_x = v_rect.left() - bw - 2
                    if shifted_x >= vis.left():
                        h_rect = QRect(shifted_x, by, bw, bh)
                    else:
                        h_rect = None
                if h_rect is not None:
                    h_bar = self._get_or_create_bar(area, Qt.Orientation.Horizontal, cpp_ptr)
                    h_bar.apply_state(
                        "horiz",
                        h_rect,
                        hsb.value() > hsb.minimum(),
                        hsb.value() < hsb.maximum(),
                    )
                    active_keys.add((cpp_ptr, Qt.Orientation.Horizontal))

        for key, b_ref in list(self._bars.items()):
            b = b_ref()
            if b is None or not shiboken6.isValid(b):
                self._bars.pop(key, None)
            elif b.area is None:
                self._bars.pop(key, None)
                b.hide()
                b.setParent(None)
                b.deleteLater()
            elif key not in active_keys:
                if b.isVisible():
                    b.hide()
