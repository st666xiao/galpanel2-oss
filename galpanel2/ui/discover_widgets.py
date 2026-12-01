"""Shared recommendation cards, async offline thumbnail cache, and detail discover bar."""
from __future__ import annotations

from collections import OrderedDict
import html as html_mod
from pathlib import Path
import queue
import threading

from PySide6.QtCore import Qt, QObject, QPointF, QRectF, QSize, QThread, Signal
from PySide6.QtGui import QColor, QFontMetrics, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton,
    QHBoxLayout,
    QLabel,
    QLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from galpanel2.core import recommend, records
from .metadialogs import MetaDialog
from .metawidgets import FlowLayout
from .theme import font
from .widgets import Button, rounded


def _clear_cards_grid(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.hide()
            w.setParent(None)
            w.deleteLater()


def _draw_cover_poster(p: QPainter, rect: QRectF, pix: QPixmap, radius: float = 8) -> None:
    if pix.isNull():
        return
    p.save()
    from PySide6.QtGui import QLinearGradient, QPainterPath

    clip = QPainterPath()
    clip.addRoundedRect(rect, radius, radius)
    p.setClipPath(clip)
    ratio = pix.width() / max(1, pix.height())
    if 0.55 <= ratio <= 0.85:
        scale = max(rect.width() / pix.width(), rect.height() / pix.height())
        w, h = pix.width() * scale, pix.height() * scale
        p.drawPixmap(QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h), pix, QRectF(pix.rect()))
    else:
        small = pix.scaled(24, 36, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        scale = max(rect.width() / small.width(), rect.height() / small.height())
        w, h = small.width() * scale, small.height() * scale
        p.drawPixmap(QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h), small, QRectF(small.rect()))
        vig = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        vig.setColorAt(0.0, QColor(10, 9, 14, 150))
        vig.setColorAt(0.5, QColor(10, 9, 14, 65))
        vig.setColorAt(1.0, QColor(10, 9, 14, 170))
        p.fillRect(rect, vig)
        inner = rect.adjusted(2, 2, -2, -2)
        scaled = pix.scaled(
            max(1, int(inner.width())),
            max(1, int(inner.height())),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        fg = QRectF(
            rect.center().x() - scaled.width() / 2,
            rect.center().y() - scaled.height() / 2,
            scaled.width(),
            scaled.height(),
        )
        p.drawPixmap(fg, scaled, QRectF(scaled.rect()))
        p.setPen(QPen(QColor(255, 255, 255, 40), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(fg.adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)
    p.restore()


class _ThumbDecodeThread(QThread):
    decoded = Signal(str, object)

    def __init__(self, q: queue.Queue[str | None], parent=None):
        super().__init__(parent)
        self._q = q
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                path = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            if path is None or self._stop.is_set():
                return
            if not Path(path).is_file():
                self.decoded.emit(path, QImage())
                continue
            img = QImage(path)
            if not img.isNull():
                img = img.scaled(
                    220,
                    330,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            self.decoded.emit(path, img)


class ThumbCache(QObject):
    """In-memory LRU cache that decodes local .discover_thumbs files off the UI thread."""

    loaded = Signal(str)

    def __init__(self, parent=None, max_entries: int = 300):
        super().__init__(parent)
        self._max_entries = max_entries
        self._cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._pending: set[str] = set()
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._worker: _ThumbDecodeThread | None = None

    def _ensure_worker(self) -> None:
        if self._worker is None:
            self._worker = _ThumbDecodeThread(self._queue, self)
            self._worker.decoded.connect(self._on_decoded)
            self._worker.start()

    def get(self, path: str | None) -> QPixmap | None:
        if not path:
            return None
        pix = self._cache.get(path)
        if pix is not None:
            self._cache.move_to_end(path)
            return None if pix.isNull() else pix
        if path not in self._pending and Path(path).is_file():
            self._pending.add(path)
            self._ensure_worker()
            self._queue.put(path)
        return None

    def _on_decoded(self, path: str, img: QImage) -> None:
        self._pending.discard(path)
        pix = QPixmap.fromImage(img) if img is not None and not img.isNull() else QPixmap()
        self._cache[path] = pix
        self._cache.move_to_end(path)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)
        if not pix.isNull():
            self.loaded.emit(path)

    def clear(self) -> None:
        self._cache.clear()
        self._pending.clear()

    def shutdown(self) -> None:
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait(1500)
            self._worker = None


class RecCard(QAbstractButton):
    """Compact 2:3 poster card shared by DetailDiscoverSection and BrandsPage."""

    CARD_W = 152
    CARD_H = 278
    activated = Signal(object)

    def __init__(
        self,
        owner,
        item: recommend.RecItem,
        cover_cache=None,
        thumb_cache: ThumbCache | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.owner = owner
        self.item = item
        self.cover_cache = cover_cache
        self.thumb_cache = thumb_cache
        self.setFixedSize(self.CARD_W, self.CARD_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        tip_parts = [item.title]
        if item.translated_title and item.translated_title != item.title:
            tip_parts.append(item.translated_title)
        if item.brand_names:
            tip_parts.append("厂商：" + "、".join(item.brand_names))
        if item.reasons:
            tip_parts.append("理由：" + " · ".join(item.reasons))
        self.setToolTip("\n".join(tip_parts))
        self.setAccessibleName(item.title)
        if thumb_cache is not None and item.thumb_path:
            thumb_cache.loaded.connect(self._on_thumb_loaded)
        self.clicked.connect(lambda: self.activated.emit(self.item))

    def _on_thumb_loaded(self, path: str) -> None:
        if path == self.item.thumb_path:
            self.update()

    def _pixmap(self) -> QPixmap | None:
        item = self.item
        if item.in_library and item.work_id is not None and self.cover_cache is not None:
            if self.cover_cache.has_cover(item.work_id):
                return self.cover_cache.get(item.work_id)
        if item.thumb_path and self.thumb_cache is not None:
            return self.thumb_cache.get(item.thumb_path)
        return None

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        item = self.item
        art = QRectF(4, 4, self.width() - 8, (self.width() - 8) * 1.5)

        pix = self._pixmap()
        if pix is not None and not pix.isNull():
            _draw_cover_poster(p, art, pix, 9)
            if t.name != "media":
                p.setPen(QPen(t.color("line"), 1))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(art, 9, 9)
        else:
            rounded(p, art, t.color("placeholder"), 9, t.color("line"))
            p.setPen(t.color("sub"))
            p.setFont(font("body", 13, True))
            p.drawText(
                art.adjusted(10, 14, -10, -14),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                item.title,
            )

        if self.underMouse():
            p.setPen(QPen(t.color("beni"), 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(art.adjusted(-1, -1, 1, 1), 10, 10)

        # Top-left status badge: 在库 vs 未入库 + 站点
        if item.in_library:
            left_text = "在库"
            left_bg = t.color("wakaba")
            left_fg = t.color("white")
        else:
            site_label = records.SITE_LABEL.get(item.site or "", item.site or "")
            left_text = f"未入库 · {site_label}" if site_label else "未入库"
            left_bg = t.color("poster_badge", 190)
            left_fg = t.color("white")
        p.setFont(font("body", 10, True))
        lfm = p.fontMetrics()
        lw = min(int(art.width() - 14), lfm.horizontalAdvance(left_text) + 12)
        lbadge = QRectF(art.left() + 6, art.top() + 6, lw, 18)
        rounded(p, lbadge, left_bg, 6)
        p.setPen(left_fg)
        p.drawText(lbadge, Qt.AlignmentFlag.AlignCenter, lfm.elidedText(left_text, Qt.TextElideMode.ElideRight, lw - 6))

        # Top-right highlight badge: NEW or ★ 想玩
        right_text = None
        right_bg = None
        right_fg = t.color("on_accent")
        if item.is_new:
            right_text = "NEW"
            right_bg = t.color("beni")
        elif item.feedback == "wishlist":
            right_text = "★ 想玩"
            right_bg = t.color("yamabuki")
            right_fg = QColor("#1A140B")
        if right_text and right_bg is not None:
            rw = lfm.horizontalAdvance(right_text) + 12
            if rw + lw + 16 <= art.width():
                rbadge = QRectF(art.right() - 6 - rw, art.top() + 6, rw, 18)
                rounded(p, rbadge, right_bg, 6)
                p.setPen(right_fg)
                p.drawText(rbadge, Qt.AlignmentFlag.AlignCenter, right_text)

        # Title (1 line)
        text_left = art.left()
        text_w = int(art.width())
        p.setFont(font("body", 12, True))
        p.setPen(t.color("ink"))
        title_text = p.fontMetrics().elidedText(item.title, Qt.TextElideMode.ElideRight, text_w)
        p.drawText(QRectF(text_left, art.bottom() + 6, text_w, 18), Qt.AlignmentFlag.AlignVCenter, title_text)

        # Subtitle (brand · year)
        brand_part = item.brand_names[0] if item.brand_names else ""
        year_part = (item.release_date or "")[:4]
        sub_text = " · ".join(x for x in (brand_part, year_part) if x) or (
            records.SITE_LABEL.get(item.site or "", "") if not item.in_library else "—"
        )
        p.setFont(font("body", 10.5))
        p.setPen(t.color("faint"))
        p.drawText(
            QRectF(text_left, art.bottom() + 24, text_w, 16),
            Qt.AlignmentFlag.AlignVCenter,
            p.fontMetrics().elidedText(sub_text, Qt.TextElideMode.ElideRight, text_w),
        )

        # Reasons line
        reason_text = " · ".join(item.reasons) if item.reasons else ""
        if reason_text:
            p.setFont(font("body", 10))
            p.setPen(t.color("beni"))
            p.drawText(
                QRectF(text_left, art.bottom() + 40, text_w, 15),
                Qt.AlignmentFlag.AlignVCenter,
                p.fontMetrics().elidedText(reason_text, Qt.TextElideMode.ElideRight, text_w),
            )


class CardsGrid(QWidget):
    """Flow-wrapped container whose height tracks its current width accurately."""

    def __init__(self, spacing: int = 12, parent=None):
        super().__init__(parent)
        self.flow = FlowLayout(self, spacing=spacing)
        self.flow.setContentsMargins(0, 0, 0, 0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self.flow.heightForWidth(max(160, width))

    def sizeHint(self) -> QSize:
        w = max(320, self.width() or 640)
        return QSize(w, self.heightForWidth(w))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.updateGeometry()


class _TabPill(QAbstractButton):
    def __init__(self, owner, text: str, callback, name: str = "", small: bool = False):
        super().__init__()
        self.owner = owner
        self.small = small
        self.setObjectName(name)
        self.setText(text)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(callback)
        self._resize()

    def setText(self, text: str) -> None:
        super().setText(text)
        if hasattr(self, "owner"):
            self._resize()

    def _resize(self) -> None:
        sz = 11.5 if self.small else 13
        h = 26 if self.small else 32
        pad = 20 if self.small else 26
        w = QFontMetrics(font("body", sz, True)).horizontalAdvance(self.text()) + pad
        self.setFixedSize(max(44, w), h)

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        sz = 11.5 if self.small else 13
        if self.isChecked():
            bg = t.color("usube")
            border = t.color("beni") if self.small else None
            fg = t.color("beni")
        elif self.underMouse():
            bg = t.color("chip")
            border = None
            fg = t.color("ink")
        else:
            bg = t.color("card") if not self.small else t.color("chip", 0)
            border = t.color("line") if not self.small else None
            fg = t.color("sub")
        rounded(p, QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), bg, self.height() / 2, border)
        p.setFont(font("body", sz, self.isChecked()))
        p.setPen(fg)
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.text())


class DetailDiscoverSection(QWidget):
    """Bottom section in Detail page: Similar Works / Same Brand tabs."""

    def __init__(self, detail):
        super().__init__(detail)
        self.detail = detail
        self.owner = detail.owner
        self.page = detail.library_page
        self.setObjectName("detailDiscoverSection")
        self.active_tab = "similar"
        self.scope = "all"
        self._similar_all: list[recommend.RecItem] = []
        self._same_brand: list[recommend.RecItem] = []
        self._primary_brand_id: int | None = None

        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(0, 28, 0, 8)
        self._outer.setSpacing(12)

        self.divider = QWidget()
        self.divider.setFixedHeight(1)
        self._outer.addWidget(self.divider)

        header = QHBoxLayout()
        header.setContentsMargins(0, 6, 0, 0)
        header.setSpacing(8)
        self.tab_similar = _TabPill(
            self.owner, "相似作品", lambda: self._set_tab("similar"), "detailTabSimilar"
        )
        self.tab_same_brand = _TabPill(
            self.owner, "同厂商", lambda: self._set_tab("brand"), "detailTabSameBrand"
        )
        self.tab_similar.setChecked(True)
        header.addWidget(self.tab_similar)
        header.addWidget(self.tab_same_brand)

        self.scope_holder = QWidget()
        scope_lay = QHBoxLayout(self.scope_holder)
        scope_lay.setContentsMargins(6, 0, 0, 0)
        scope_lay.setSpacing(4)
        self.scope_buttons: dict[str, _TabPill] = {}
        for key, label, obj in (
            ("all", "全部", "recScopeAll"),
            ("local", "仅本地", "recScopeLocal"),
            ("external", "仅站外", "recScopeExternal"),
        ):
            btn = _TabPill(
                self.owner, label, lambda checked=False, k=key: self._set_scope(k), obj, small=True
            )
            btn.setChecked(key == "all")
            self.scope_buttons[key] = btn
            scope_lay.addWidget(btn)
        header.addWidget(self.scope_holder)

        self.brand_actions = QWidget()
        ba_lay = QHBoxLayout(self.brand_actions)
        ba_lay.setContentsMargins(6, 0, 0, 0)
        ba_lay.setSpacing(6)
        self.follow_button = Button(self.owner, "☆ 关注厂商", self._toggle_follow)
        self.follow_button.setObjectName("detailFollowBrand")
        self.follow_button.setFixedHeight(28)
        self.brand_page_button = Button(self.owner, "查看厂商页 →", self._open_brand_page)
        self.brand_page_button.setObjectName("detailOpenBrandPage")
        self.brand_page_button.setFixedHeight(28)
        ba_lay.addWidget(self.follow_button)
        ba_lay.addWidget(self.brand_page_button)
        header.addWidget(self.brand_actions)

        header.addStretch(1)

        self.meta_label = QLabel()
        self.meta_label.setObjectName("detailDiscoverMeta")
        self.meta_label.setFont(font("body", 11))
        header.addWidget(self.meta_label)

        self.refresh_button = Button(self.owner, "刷新推荐", self._refresh_work)
        self.refresh_button.setObjectName("detailRefreshDiscover")
        self.refresh_button.setFixedHeight(28)
        header.addWidget(self.refresh_button)

        self._outer.addLayout(header)

        self.empty_hint = QLabel()
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setFont(font("body", 12))
        self._outer.addWidget(self.empty_hint)

        self.grid = CardsGrid(spacing=12, parent=self)
        self._outer.addWidget(self.grid)
        self.hide()

    def set_right_reserve(self, width: int) -> None:
        margins = self._outer.contentsMargins()
        target = max(0, width)
        if margins.right() != target:
            self._outer.setContentsMargins(0, 28, target, 8)

    def apply_theme(self) -> None:
        t = self.owner.theme
        self.divider.setStyleSheet(f"background:{t.roles['line']}")
        self.meta_label.setStyleSheet(f"color:{t.roles['faint']}; background:transparent")
        self.empty_hint.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        for w in self.findChildren(QWidget):
            w.update()

    def _set_tab(self, tab: str) -> None:
        self.active_tab = tab
        self.tab_similar.setChecked(tab == "similar")
        self.tab_same_brand.setChecked(tab == "brand")
        self._render_cards()

    def _set_scope(self, scope: str) -> None:
        self.scope = scope
        for k, b in self.scope_buttons.items():
            b.setChecked(k == scope)
        self._render_cards()

    def _toggle_follow(self) -> None:
        if self._primary_brand_id is None:
            return
        if hasattr(self.owner, "toggle_brand_follow"):
            self.owner.toggle_brand_follow(self._primary_brand_id)

    def _open_brand_page(self) -> None:
        if self._primary_brand_id is None:
            return
        if hasattr(self.owner, "show_brands"):
            self.owner.show_brands(self._primary_brand_id)

    def _refresh_work(self) -> None:
        work = self.detail.work
        if not work:
            return
        if hasattr(self.owner, "sync_work_discover"):
            self.owner.sync_work_discover(work.id)

    def set_work(self, work) -> None:
        if work is None:
            self._similar_all = []
            self._same_brand = []
            self._primary_brand_id = None
            _clear_cards_grid(self.grid.flow)
            self.hide()
            return

        page = self.page
        snap = getattr(page, "discover", None) or recommend.empty_snapshot()
        wm = page.metas.get(work.id)
        brand_ids = [bid for bid in (wm.brand_ids if wm else ()) if bid in page.brands]
        self._primary_brand_id = brand_ids[0] if brand_ids else None

        rec_index = getattr(page, "rec_index", None)
        self._similar_all = recommend.recommend_for_work(
            work.id,
            page.works,
            page.metas,
            page.brands,
            page.tags,
            page.infos,
            page.links,
            snap,
            scope="all",
            limit=24,
            index=rec_index,
        )
        self._same_brand = recommend.same_brand_works(
            work.id,
            page.works,
            page.metas,
            page.brands,
            page.tags,
            page.infos,
            page.links,
            snap,
            limit=20,
            index=rec_index,
        )

        has_meta = bool(
            (wm and (wm.brand_ids or wm.tag_ids))
            or page.links.get(work.id)
            or snap.work_source_tags.get(work.id)
        )
        if not self._similar_all and not self._same_brand and not has_meta:
            _clear_cards_grid(self.grid.flow)
            self.hide()
            return

        self.tab_same_brand.setText(f"同厂商 ({len(self._same_brand)})")
        self.tab_same_brand.setVisible(self._primary_brand_id is not None or bool(self._same_brand))
        if self.active_tab == "brand" and self.tab_same_brand.isHidden():
            self.active_tab = "similar"
        self.tab_similar.setChecked(self.active_tab == "similar")
        self.tab_same_brand.setChecked(self.active_tab == "brand")

        stats = snap.cache_stats
        if stats is not None and getattr(stats, "item_count", 0):
            synced = (getattr(stats, "last_sync_at", None) or "")[:10]
            msg = f"离线缓存 {stats.item_count} 部" + (f" · 同步于 {synced}" if synced else "")
        else:
            msg = "仅本地匹配（未同步站外缓存）"
        self.meta_label.setText(msg)

        writable = page.writable()
        self.refresh_button.setEnabled(writable)
        self._sync_follow_button(snap)
        self.show()
        self._render_cards()
        self.apply_theme()

    def _sync_follow_button(self, snap: recommend.DiscoverSnapshot) -> None:
        bid = self._primary_brand_id
        if bid is None:
            self.brand_actions.hide()
            return
        followed = bid in snap.follows
        self.follow_button.setText("★ 已关注" if followed else "☆ 关注厂商")
        self.follow_button.selected = followed
        self.follow_button.choice = followed
        self.follow_button.setEnabled(self.page.writable())
        self.follow_button.update()

    def _filtered_similar(self) -> list[recommend.RecItem]:
        if self.scope == "local":
            return [r for r in self._similar_all if r.in_library][:12]
        if self.scope == "external":
            return [r for r in self._similar_all if not r.in_library][:12]
        return self._similar_all[:12]

    def _on_card_activated(self, item: recommend.RecItem) -> None:
        if item.in_library and item.work_id is not None:
            self.page.open_detail(item.work_id, push_history=True)
            return
        if hasattr(self.owner, "open_external_work"):
            self.owner.open_external_work(item)
        elif item.url:
            self.owner.open_external(item.url)

    def _render_cards(self) -> None:
        _clear_cards_grid(self.grid.flow)
        is_similar = self.active_tab == "similar"
        self.scope_holder.setVisible(is_similar)
        self.brand_actions.setVisible(not is_similar and self._primary_brand_id is not None)

        items = self._filtered_similar() if is_similar else self._same_brand
        if not items:
            self.grid.hide()
            if is_similar:
                if self.scope == "external":
                    self.empty_hint.setText("暂无站外相似作品缓存，开代理后可点右上角「刷新推荐」拉取。")
                elif self.scope == "local":
                    self.empty_hint.setText("本地库里还没有共享高区分度标签的其他作品。")
                else:
                    self.empty_hint.setText("暂无离线相似作品，可补充标签或开代理后点「刷新推荐」。")
            else:
                self.empty_hint.setText("暂未发现该厂商的其他作品（已入库或站外缓存）。")
            self.empty_hint.show()
            return

        self.empty_hint.hide()
        self.grid.show()
        thumb_cache = getattr(self.owner, "thumb_cache", None)
        for item in items:
            card = RecCard(self.owner, item, self.page.cache, thumb_cache, self.grid)
            card.activated.connect(self._on_card_activated)
            self.grid.flow.addWidget(card)
            card.show()
        self.grid.updateGeometry()
        self.updateGeometry()


class _ExternalCoverPreview(QWidget):
    def __init__(self, owner, item: recommend.RecItem, thumb_cache: ThumbCache | None, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.item = item
        self.thumb_cache = thumb_cache
        self.setFixedSize(210, 315)
        if thumb_cache is not None and item.thumb_path:
            thumb_cache.loaded.connect(self._on_loaded)

    def _on_loaded(self, path: str) -> None:
        if path == self.item.thumb_path:
            self.update()

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        pix = self.thumb_cache.get(self.item.thumb_path) if (self.thumb_cache and self.item.thumb_path) else None
        if pix is not None and not pix.isNull():
            _draw_cover_poster(p, rect, pix, 10)
            if t.name != "media":
                p.setPen(QPen(t.color("line"), 1))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(rect, 10, 10)
        else:
            rounded(p, rect, t.color("placeholder"), 10, t.color("line"))
            p.setPen(t.color("sub"))
            p.setFont(font("body", 14, True))
            p.drawText(
                rect.adjusted(14, 14, -14, -14),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self.item.title,
            )


class ExternalWorkDialog(MetaDialog):
    """Lightweight offline preview modal for an unowned catalog item."""

    def __init__(self, owner, item: recommend.RecItem):
        super().__init__(owner)
        self.item = item
        self.setWindowTitle(item.title)
        self.setObjectName("externalWorkDialog")
        self.resize(760, 520)

        t = owner.theme
        body = QHBoxLayout()
        body.setSpacing(24)

        thumb_cache = getattr(owner, "thumb_cache", None)
        self.cover = _ExternalCoverPreview(owner, item, thumb_cache, self)
        body.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignTop)

        right = QVBoxLayout()
        right.setSpacing(10)

        self.title_label = QLabel(item.title)
        self.title_label.setFont(font("title", 20, True))
        self.title_label.setWordWrap(True)
        right.addWidget(self.title_label)

        if item.translated_title and item.translated_title != item.title:
            sub = QLabel(item.translated_title)
            sub.setFont(font("body", 13))
            sub.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
            sub.setWordWrap(True)
            right.addWidget(sub)

        meta_parts = []
        if item.site:
            label = records.SITE_LABEL.get(item.site, item.site)
            meta_parts.append(f"{label} {item.site_id or ''}".strip())
        if item.release_date:
            meta_parts.append(f"发售：{item.release_date}")
        if meta_parts:
            meta_lbl = QLabel(" · ".join(meta_parts))
            meta_lbl.setFont(font("body", 12))
            meta_lbl.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
            right.addWidget(meta_lbl)

        # Brands row (clickable if matched to local brand_ids)
        if item.brand_names or item.brand_ids:
            accent = t.roles["ai"] if t.name == "day" else t.roles["beni"]
            if item.brand_ids:
                page = owner.library_page
                parts = [
                    f'<a style="color:{accent};text-decoration:none" href="brand:{bid}">'
                    f'{html_mod.escape(page.brands[bid].name if bid in page.brands else str(bid))}</a>'
                    for bid in item.brand_ids
                ]
                brand_html = "厂商：" + "、".join(parts)
            else:
                brand_html = "厂商：" + "、".join(html_mod.escape(n) for n in item.brand_names)
            self.brand_label = QLabel(brand_html)
            self.brand_label.setTextFormat(Qt.TextFormat.RichText)
            self.brand_label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
            self.brand_label.setOpenExternalLinks(False)
            self.brand_label.linkActivated.connect(self._open_brand)
            self.brand_label.setFont(font("body", 12.5))
            right.addWidget(self.brand_label)

        if item.reasons:
            r_lbl = QLabel("推荐依据：" + " · ".join(item.reasons))
            r_lbl.setFont(font("body", 12, True))
            r_lbl.setStyleSheet(f"color:{t.roles['beni']}; background:transparent")
            r_lbl.setWordWrap(True)
            right.addWidget(r_lbl)

        if item.tags:
            tags_holder = QWidget()
            flow = FlowLayout(tags_holder, spacing=6)
            for tag_text in item.tags[:20]:
                chip = QLabel(tag_text)
                chip.setFont(font("body", 11))
                chip.setStyleSheet(
                    f"background:{t.roles['chip']}; color:{t.roles['sub']}; "
                    f"border-radius:6px; padding:3px 8px;"
                )
                flow.addWidget(chip)
            right.addWidget(tags_holder)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(scroll.Shape.NoFrame)
        summary_lbl = QLabel(item.summary or "暂无简介缓存。")
        summary_lbl.setWordWrap(True)
        summary_lbl.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        summary_lbl.setFont(font("body", 12.5))
        summary_lbl.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        scroll.setWidget(summary_lbl)
        right.addWidget(scroll, 1)

        body.addLayout(right, 1)
        self.layout_box.addLayout(body, 1)
        self.layout_box.addWidget(self.message)

        actions = QHBoxLayout()
        self.open_url_button = Button(owner, "在浏览器打开原页", self._open_url)
        self.open_url_button.setObjectName("extOpenUrl")
        self.open_url_button.setEnabled(bool(item.url))

        is_wish = item.feedback == "wishlist"
        self.wishlist_button = Button(
            owner,
            "★ 已想玩" if is_wish else "☆ 加入想玩",
            self._toggle_wishlist,
            primary=not is_wish,
        )
        self.wishlist_button.setObjectName("extWishlist")

        self.dismiss_button = Button(owner, "不再推荐", self._dismiss)
        self.dismiss_button.setObjectName("extDismiss")

        writable = bool(owner.lib and not owner.lib.readonly)
        self.wishlist_button.setEnabled(writable and bool(item.site and item.site_id))
        self.dismiss_button.setEnabled(writable and bool(item.site and item.site_id))

        actions.addWidget(self.open_url_button)
        actions.addWidget(self.wishlist_button)
        actions.addWidget(self.dismiss_button)
        actions.addStretch(1)
        actions.addWidget(Button(owner, "关闭", self.accept))
        self.layout_box.addLayout(actions)

    def _open_url(self) -> None:
        if self.item.url:
            self.owner.open_external(self.item.url)

    def _open_brand(self, href: str) -> None:
        if href.startswith("brand:"):
            try:
                bid = int(href.split(":", 1)[1])
            except ValueError:
                return
            self.accept()
            if hasattr(self.owner, "show_brands"):
                self.owner.show_brands(bid)

    def _toggle_wishlist(self) -> None:
        if not (self.item.site and self.item.site_id) or not hasattr(self.owner, "set_discover_feedback"):
            return
        next_state = None if self.item.feedback == "wishlist" else "wishlist"
        self.owner.set_discover_feedback(self.item.site, self.item.site_id, next_state)
        self.item = recommend.RecItem(
            **{**self.item.__dict__, "feedback": next_state}
        )
        is_wish = next_state == "wishlist"
        self.wishlist_button.setText("★ 已想玩" if is_wish else "☆ 加入想玩")
        self.wishlist_button.primary = not is_wish
        self.wishlist_button.update()

    def _dismiss(self) -> None:
        if not (self.item.site and self.item.site_id) or not hasattr(self.owner, "set_discover_feedback"):
            return
        self.owner.set_discover_feedback(self.item.site, self.item.site_id, "dismissed")
        self.accept()
