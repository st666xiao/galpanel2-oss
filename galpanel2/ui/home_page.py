"""Home page: hero banner, library summary stats, continue/recent/category carousels."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import math
import queue
import threading
import time

from PySide6.QtCore import Qt, QObject, QPointF, QRect, QRectF, QSize, QThread, QTimer, Signal, Slot, QEvent
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from galpanel2.core import shelf
from .home_model import HomeSnapshot, build_home, daily_seed
from .library import is_packed_only, make_blurred_pixmap
from .metawidgets import FlowLayout
from .motion import MotionAsset, MotionLayer, find_motion, fit_video_rect, title_in_frame
from .theme import font
from .widgets import rounded


def _fmt_hours(seconds: int) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} 小时"
    return f"{max(1, round(seconds / 60))} 分钟"


def _fmt_short_date(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    text = iso_str.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return iso_str[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%m-%d")


def _wrap_elide_lines(text: str, fm: QFontMetrics, width: int, max_lines: int) -> list[str]:
    """Break ``text`` into at most ``max_lines`` wrapped lines, eliding the last."""
    clean = " ".join((text or "").split())
    if not clean or width <= 20 or max_lines <= 0:
        return []
    lines: list[str] = []
    pos = 0
    n = len(clean)
    while pos < n and len(lines) < max_lines:
        if len(lines) == max_lines - 1:
            lines.append(fm.elidedText(clean[pos:].lstrip(), Qt.TextElideMode.ElideRight, width))
            break
        cur = ""
        last_space = -1
        while pos < n:
            ch = clean[pos]
            cand = cur + ch
            if cur and fm.horizontalAdvance(cand) > width:
                break
            cur = cand
            if ch == " ":
                last_space = len(cur) - 1
            pos += 1
        if pos < n and last_space > 0 and clean[pos] != " ":
            # Backtrack to word boundary when wrapping Latin/spaced words.
            back = len(cur) - last_space - 1
            if back < len(cur) // 2:
                cur = cur[:last_space]
                pos -= back
        lines.append(cur.strip())
        while pos < n and clean[pos] == " ":
            pos += 1
    return [line for line in lines if line]


class _CoverDecodeThread(QThread):
    decoded = Signal(int, str, object)

    def __init__(self, q: queue.Queue[tuple[int, str] | None], parent=None):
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
                item = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None or self._stop.is_set():
                return
            work_id, path = item
            reader = QImageReader(path)
            reader.setAutoTransform(True)
            img = reader.read()
            if not self._stop.is_set():
                self.decoded.emit(work_id, path, img)
            del reader, img  # an idle reader keeps the file open, which blocks replacing it on Windows


class _CoverLoader(QObject):
    """Single-QThread background full-resolution cover decoder with small LRU cache."""

    decoded = Signal(int, str, object)

    def __init__(self, parent=None, max_entries: int = 4):
        super().__init__(parent)
        self._max_entries = max_entries
        self._orig_cache: OrderedDict[str, QImage] = OrderedDict()
        self._inflight: set[tuple[int, str]] = set()
        self._queue: queue.Queue[tuple[int, str] | None] = queue.Queue()
        self._worker: _CoverDecodeThread | None = None
        self._shutting_down = False

    def _ensure_worker(self) -> None:
        if self._worker is None and not self._shutting_down:
            self._worker = _CoverDecodeThread(self._queue, self)
            self._worker.decoded.connect(self._on_decoded)
            self._worker.start()

    def get_cached(self, path: str | None) -> QImage | None:
        if not path:
            return None
        img = self._orig_cache.get(path)
        if img is not None:
            self._orig_cache.move_to_end(path)
        return img

    def request(self, work_id: int, path: str | None) -> None:
        if self._shutting_down or not path:
            return
        if path in self._orig_cache:
            self._orig_cache.move_to_end(path)
            return
        key = (work_id, path)
        if key in self._inflight:
            return
        self._inflight.add(key)
        self._ensure_worker()
        self._queue.put(key)

    def _on_decoded(self, work_id: int, path: str, img: QImage) -> None:
        self._inflight.discard((work_id, path))
        if self._shutting_down or img is None or img.isNull():
            return
        self._orig_cache[path] = img
        self._orig_cache.move_to_end(path)
        while len(self._orig_cache) > self._max_entries:
            self._orig_cache.popitem(last=False)
        self.decoded.emit(work_id, path, img)

    def forget(self, path: str) -> None:
        """Drop a cached picture whose file was replaced."""
        self._orig_cache.pop(path, None)

    def shutdown(self) -> None:
        self._shutting_down = True
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait(1500)
            self._worker = None


class _WrappedElidedText(QWidget):
    """Multi-line label clamped to ``max_lines`` with right ellipsis."""

    def __init__(self, max_lines: int, line_mult: float = 1.2, parent=None):
        super().__init__(parent)
        self.max_lines = max_lines
        self.line_mult = line_mult
        self._text = ""
        self._color = QColor("#FFFFFF")
        self._font = font("body", 14)
        self._shadow = False
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def configure(self, text: str, qfont: QFont, color: QColor, shadow: bool = False) -> None:
        self._text = text or ""
        self._font = qfont
        self._color = color
        self._shadow = shadow
        self.updateGeometry()
        self.update()

    def _line_height(self) -> int:
        fm = QFontMetrics(self._font)
        px = self._font.pixelSize()
        return max(fm.height(), int(round((px if px > 0 else fm.height()) * self.line_mult)))

    def _lines_for(self, width: int) -> list[str]:
        return _wrap_elide_lines(self._text, QFontMetrics(self._font), max(40, width), self.max_lines)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        lines = self._lines_for(max(120, width))
        lh = self._line_height()
        return max(lh, len(lines) * lh)

    def sizeHint(self) -> QSize:
        w = 520
        return QSize(w, self.heightForWidth(w))

    def minimumSizeHint(self) -> QSize:
        return QSize(120, self._line_height())

    def paintEvent(self, event) -> None:
        lines = self._lines_for(self.width())
        if not lines:
            return
        p = QPainter(self)
        p.setFont(self._font)
        lh = self._line_height()
        for idx, line in enumerate(lines):
            r = QRectF(0, idx * lh, self.width(), lh)
            if self._shadow:
                p.setPen(QColor(0, 0, 0, 145))
                p.drawText(r.translated(0, 2), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, line)
            p.setPen(self._color)
            p.drawText(r, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, line)


class _HeroButton(QAbstractButton):
    """Hero action button (primary gradient or translucent ghost)."""

    def __init__(self, owner, text: str, callback, *, primary: bool = False, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.primary = primary
        self.active_highlight = False
        self.setText(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedHeight(46)
        self.clicked.connect(callback)
        self._sync_width()

    def setText(self, text: str) -> None:
        super().setText(text)
        if hasattr(self, "owner"):
            self._sync_width()

    def _sync_width(self) -> None:
        fm = QFontMetrics(font("body", 15 if self.primary else 14, self.primary))
        pad = 52 if self.primary else 44
        self.setFixedWidth(max(86, fm.horizontalAdvance(self.text()) + pad))

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(1.0 if self.isEnabled() else 0.42)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        hover = self.underMouse() and self.isEnabled()
        if self.primary:
            g = QLinearGradient(0, 0, 0, self.height())
            g.setColorAt(0, t.color("primary_top"))
            g.setColorAt(1, t.color("primary_bottom"))
            rounded(p, rect, QBrush(g), 9)
            p.setPen(QPen(QColor(255, 255, 255, 70 if hover else 42), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)
            p.setPen(t.color("on_accent"))
            p.setFont(font("body", 15, True))
        else:
            if self.active_highlight:
                fill = t.color("usube", 220 if hover else 190)
                border = t.color("beni")
                fg = t.color("beni")
            else:
                fill = t.color("ink", 40 if hover else 26)
                border = t.color("ink", 72 if hover else 46)
                fg = t.color("ink")
            rounded(p, rect, fill, 9, border, 1)
            p.setPen(fg)
            p.setFont(font("body", 14, self.active_highlight))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.text())


class _HeroThumb(QAbstractButton):
    """110x62 thumbnail tile in HeroBanner bottom-right strip."""

    def __init__(self, owner, index: int, callback, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.index = index
        self.selected = False
        self.progress = 0.0
        self._pix = QPixmap()
        self.setFixedSize(110, 62)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clicked.connect(lambda: callback(self.index))

    def set_data(self, pix: QPixmap, selected: bool, progress: float = 0.0) -> None:
        self._pix = pix
        self.selected = selected
        self.progress = progress
        self.update()

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setOpacity(1.0 if (self.selected or self.underMouse()) else 0.58)
        rect = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(rect, 7, 7)
        p.save()
        p.setClipPath(clip)
        p.fillRect(rect, t.color("card"))
        if not self._pix.isNull():
            ratio = max(rect.width() / self._pix.width(), rect.height() / self._pix.height())
            w, h = self._pix.width() * ratio, self._pix.height() * ratio
            p.drawPixmap(QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h),
                         self._pix, QRectF(self._pix.rect()))
        if self.selected and self.progress > 0:
            bar_w = rect.width() * max(0.0, min(1.0, self.progress))
            p.fillRect(QRectF(0, rect.height() - 3, bar_w, 3), t.color("primary_top"))
        p.restore()
        if self.selected:
            p.setPen(QPen(t.color("beni"), 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 7, 7)


class HeroBanner(QWidget):
    """Full-width 500px hero banner with full-res cover, Ken Burns, and 7s switcher."""

    SLIDE_MS = 7000
    KB_HALF_CYCLE_SEC = 18.0
    FADE_SEC = 0.60
    CROSSFADE_SEC = 0.80

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.setFixedHeight(500)
        self.setMouseTracking(True)
        self._items = []
        self._index = 0
        self.current_work_id: int | None = None
        self.motion_state: str = "static"
        self.motion_asset: MotionAsset | None = None
        self._active = False
        self._hovered = False
        self._elapsed_ms = 0
        self._last_tick = time.monotonic()
        self._kb_phase = 0.0
        self._motion_layer: MotionLayer | None = None
        self._motion_video_alpha: float = 0.0
        self._prev_layer: MotionLayer | None = None
        self._prev_asset: MotionAsset | None = None
        self._prev_work_id: int | None = None
        self._prev_video_alpha: float = 1.0
        self._crossfade_alpha: float = 1.0

        self._loader = _CoverLoader(self, max_entries=8)
        self._loader.decoded.connect(self._on_full_cover_decoded)
        self._bg_cache: OrderedDict[tuple[str, int, int], QPixmap] = OrderedDict()
        self._art_cache: OrderedDict[tuple[str, int, int], QPixmap] = OrderedDict()

        self.timer = QTimer(self)
        self.timer.setInterval(self.SLIDE_MS)
        self.timer.timeout.connect(self._advance)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._tick_anim)

        # Left text overlay block (placed at left=56, top=110, width=520).
        self._txt_box = QWidget(self)
        self._txt_box.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        tlay = QVBoxLayout(self._txt_box)
        tlay.setContentsMargins(0, 0, 0, 0)
        tlay.setSpacing(0)

        self._kicker_lbl = QLabel(self._txt_box)
        tlay.addWidget(self._kicker_lbl)
        tlay.addSpacing(12)

        self._title_lbl = _WrappedElidedText(2, 1.18, self._txt_box)
        tlay.addWidget(self._title_lbl)
        tlay.addSpacing(12)

        self._meta_host = QWidget(self._txt_box)
        self._meta_flow = FlowLayout(self._meta_host, spacing=8)
        tlay.addWidget(self._meta_host)
        tlay.addSpacing(14)

        self._summary_lbl = _WrappedElidedText(3, 1.6, self._txt_box)
        tlay.addWidget(self._summary_lbl)
        tlay.addSpacing(22)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        self._play_btn = _HeroButton(owner, "▶  开始游戏", self._play_current, primary=True, parent=self._txt_box)
        self._detail_btn = _HeroButton(owner, "详情", self._open_detail_current, parent=self._txt_box)
        self._wish_btn = _HeroButton(owner, "☆ 想玩", self._toggle_wishlist, parent=self._txt_box)
        btn_row.addWidget(self._play_btn)
        btn_row.addWidget(self._detail_btn)
        btn_row.addWidget(self._wish_btn)
        btn_row.addStretch(1)
        tlay.addLayout(btn_row)
        tlay.addStretch(1)

        # Bottom-right thumbnail strip.
        self._thumbs_host = QWidget(self)
        self._thumbs_lay = QHBoxLayout(self._thumbs_host)
        self._thumbs_lay.setContentsMargins(0, 0, 0, 0)
        self._thumbs_lay.setSpacing(10)
        self._thumb_widgets: list[_HeroThumb] = []

        self._layout_overlays()
        self.apply_theme()

    @property
    def source_size(self) -> QSize | None:
        wid = self.current_work_id
        if wid is None:
            return None
        detail = self.owner.library_page.details.get(wid)
        path = detail.cover_path if detail is not None else None
        if not path:
            return None
        img = self._loader.get_cached(path)
        if img is not None and not img.isNull():
            return img.size()
        return None

    def _motion_enabled(self) -> bool:
        return self.owner.settings.data.get("motion_posters", True) is not False

    def _release_prev_motion(self) -> None:
        if self._prev_layer is not None:
            self._prev_layer.release()
            self._prev_layer = None
        self._prev_asset = None
        self._prev_work_id = None
        self._prev_video_alpha = 1.0
        self._crossfade_alpha = 1.0

    def _release_current_motion(self) -> None:
        if self._motion_layer is not None:
            self._motion_layer.release()
            self._motion_layer = None
        self._motion_video_alpha = 0.0

    def _release_all_motion(self) -> None:
        self._release_prev_motion()
        self._release_current_motion()

    def _start_layer_for(self, asset: MotionAsset) -> None:
        layer = MotionLayer(asset, play_intro=False, parent=self)
        layer.frameReady.connect(lambda l=layer: self._on_motion_frame(l))
        layer.firstFrame.connect(lambda l=layer: self._on_motion_first_frame(l))
        layer.failed.connect(lambda reason, l=layer: self._on_motion_failed(l, reason))
        self._motion_layer = layer
        layer.start()

    def _on_motion_frame(self, layer: MotionLayer) -> None:
        if layer is self._motion_layer or layer is self._prev_layer:
            self.update()

    def _on_motion_first_frame(self, layer: MotionLayer) -> None:
        if layer is not self._motion_layer:
            return
        self.motion_state = "video"
        self._motion_video_alpha = 0.0
        self.update()

    def _on_motion_failed(self, layer: MotionLayer, reason: str) -> None:
        if layer is self._prev_layer:
            self._release_prev_motion()
            self.update()
            return
        if layer is not self._motion_layer:
            return
        self._motion_layer = None
        self._release_prev_motion()
        self.motion_state = "static"
        self.motion_asset = None
        self.update()

    def set_items(self, items) -> None:
        self._items = list(items)
        self._rebuild_thumbs()
        if self._items:
            self.show_index(0)
        else:
            self._release_all_motion()
            self.current_work_id = None
            self.motion_state = "static"
            self.motion_asset = None
            self._sync_text()
            self.update()

    def refresh_same_items(self, items) -> None:
        self._items = list(items)
        if not self._items:
            self._release_all_motion()
            self.current_work_id = None
            self.motion_state = "static"
            self.motion_asset = None
            self._sync_text()
            self.update()
            return
        if self._index >= len(self._items):
            self._index = 0
        self.current_work_id = self._items[self._index].work_id
        self._sync_text()
        self._sync_thumbs()
        self.update()

    def clear_caches(self) -> None:
        self._bg_cache.clear()
        self._art_cache.clear()

    def show_index(self, i: int) -> None:
        if not self._items:
            return
        prev_wid = self.current_work_id
        self._index = i % len(self._items)
        self.current_work_id = self._items[self._index].work_id
        self._elapsed_ms = 0
        self._last_tick = time.monotonic()
        detail = self.owner.library_page.details.get(self.current_work_id)
        if detail and detail.cover_path:
            self._loader.request(self.current_work_id, detail.cover_path)

        lib_path = self.owner.lib.path if self.owner.lib else ""
        asset = (
            find_motion(lib_path, self.current_work_id)
            if (lib_path and self._motion_enabled())
            else None
        )
        if asset is not None:
            same_active = (
                prev_wid == self.current_work_id
                and self.motion_asset == asset
                and self._motion_layer is not None
            )
            if not same_active:
                if prev_wid is not None and prev_wid != self.current_work_id and self._motion_layer is not None and self._active:
                    self._release_prev_motion()
                    self._prev_layer = self._motion_layer
                    self._prev_asset = self.motion_asset
                    self._prev_work_id = prev_wid
                    self._prev_video_alpha = self._motion_video_alpha
                    self._motion_layer = None
                    self._crossfade_alpha = 0.0
                else:
                    self._release_all_motion()
                    self._crossfade_alpha = 1.0
                self.motion_asset = asset
                self.motion_state = "poster"
                self._motion_video_alpha = 0.0
                self._loader.request(self.current_work_id, asset.poster)
                if self._active:
                    self._start_layer_for(asset)
        else:
            if prev_wid is not None and prev_wid != self.current_work_id and self._motion_layer is not None and self._active:
                self._release_prev_motion()
                self._prev_layer = self._motion_layer
                self._prev_asset = self.motion_asset
                self._prev_work_id = prev_wid
                self._prev_video_alpha = self._motion_video_alpha
                self._motion_layer = None
                self._crossfade_alpha = 0.0
            else:
                self._release_all_motion()
                self._crossfade_alpha = 1.0
            self.motion_asset = None
            self.motion_state = "static"

        self._sync_text()
        self._sync_thumbs()
        self._sync_timers()
        self.update()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self._sync_timers()
        if self._active:
            if self._motion_enabled() and self.current_work_id is not None:
                if self._motion_layer is not None:
                    self._motion_layer.resume()
                    if self._prev_layer is not None:
                        self._prev_layer.resume()
                else:
                    lib_path = self.owner.lib.path if self.owner.lib else ""
                    asset = find_motion(lib_path, self.current_work_id) if lib_path else None
                    if asset is not None:
                        self.motion_asset = asset
                        self.motion_state = "poster"
                        self._motion_video_alpha = 0.0
                        self._loader.request(self.current_work_id, asset.poster)
                        self._start_layer_for(asset)
        else:
            if self.owner.isMinimized():
                if self._motion_layer is not None:
                    self._motion_layer.pause()
                if self._prev_layer is not None:
                    self._prev_layer.pause()
            else:
                self._release_all_motion()
                self.motion_state = "static"
                self.motion_asset = None

    def release_motion_files(self, work_id: int | None = None) -> None:
        """Close the clip of one work (or any), falling back to the still cover."""
        playing = {a.work_id for a in (self.motion_asset, self._prev_asset) if a is not None}
        if not playing or (work_id is not None and work_id not in playing):
            return
        self._release_all_motion()
        self.motion_state = "static"
        self.motion_asset = None
        self.update()

    def on_motion_installed(self, work_id: int) -> None:
        asset = find_motion(self.owner.lib.path, work_id) if self.owner.lib else None
        if asset is None:
            return
        self._loader.forget(asset.poster)
        for key in [k for k in self._bg_cache if str(k[0]).endswith(asset.poster)]:
            del self._bg_cache[key]
        if self._active and self.current_work_id == work_id and self._motion_layer is None and self._motion_enabled():
            self.set_active(True)

    def on_motion_setting_changed(self) -> None:
        if not self._motion_enabled():
            self._release_all_motion()
            self.motion_state = "static"
            self.motion_asset = None
            self.update()
            return
        if self._active and self.isVisible() and self.current_work_id is not None:
            if self._motion_layer is None:
                lib_path = self.owner.lib.path if self.owner.lib else ""
                asset = find_motion(lib_path, self.current_work_id) if lib_path else None
                if asset is not None:
                    self.motion_asset = asset
                    self.motion_state = "poster"
                    self._motion_video_alpha = 0.0
                    self._loader.request(self.current_work_id, asset.poster)
                    self._start_layer_for(asset)
            self.update()

    def _sync_timers(self) -> None:
        if self._active and len(self._items) > 0:
            self._last_tick = time.monotonic()
            if not self._anim_timer.isActive():
                self._anim_timer.start()
            if not self._hovered and len(self._items) > 1:
                remaining = max(50, self.SLIDE_MS - self._elapsed_ms)
                self.timer.start(remaining)
            else:
                self.timer.stop()
        else:
            self.timer.stop()
            self._anim_timer.stop()

    def _advance(self) -> None:
        if len(self._items) > 1:
            self.show_index(self._index + 1)

    def _tick_anim(self) -> None:
        now = time.monotonic()
        dt = max(0.0, min(0.2, now - self._last_tick))
        self._last_tick = now
        if self.motion_state == "static":
            self._kb_phase += dt
        elif self.motion_state == "video" and self._motion_video_alpha < 1.0:
            self._motion_video_alpha = min(1.0, self._motion_video_alpha + dt / self.FADE_SEC)
        if self._crossfade_alpha < 1.0:
            self._crossfade_alpha = min(1.0, self._crossfade_alpha + dt / self.CROSSFADE_SEC)
            if self._crossfade_alpha >= 1.0:
                self._release_prev_motion()
        if not self._hovered and len(self._items) > 1:
            self._elapsed_ms = min(self.SLIDE_MS, self._elapsed_ms + int(round(dt * 1000)))
            if 0 <= self._index < len(self._thumb_widgets):
                th = self._thumb_widgets[self._index]
                th.progress = self._elapsed_ms / self.SLIDE_MS
                th.update()
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self._sync_timers()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._sync_timers()
        super().leaveEvent(event)

    def _on_full_cover_decoded(self, work_id: int, path: str, img: QImage) -> None:
        if work_id in (self.current_work_id, self._prev_work_id):
            self.update()

    def _rebuild_thumbs(self) -> None:
        for w in self._thumb_widgets:
            self._thumbs_lay.removeWidget(w)
            w.deleteLater()
        self._thumb_widgets.clear()
        for idx in range(len(self._items)):
            th = _HeroThumb(self.owner, idx, self.show_index, self._thumbs_host)
            self._thumbs_lay.addWidget(th)
            self._thumb_widgets.append(th)
        self._layout_overlays()
        self._sync_thumbs()

    def _sync_thumbs(self) -> None:
        cache = self.owner.library_page.cache
        for idx, (item, th) in enumerate(zip(self._items, self._thumb_widgets)):
            pix = cache.get(item.work_id) if cache.has_cover(item.work_id) else QPixmap()
            selected = idx == self._index
            prog = (self._elapsed_ms / self.SLIDE_MS) if (selected and len(self._items) > 1) else 0.0
            th.set_data(pix, selected, prog)
        self._thumbs_host.setVisible(len(self._items) > 1)

    def _sync_text(self) -> None:
        t = self.owner.theme
        lp = getattr(self.owner, "library_page", None)
        wid = self.current_work_id
        if wid is None or lp is None or wid not in lp.details:
            self._kicker_lbl.setText("")
            self._title_lbl.configure("暂无可展示的作品", font("body", 32, True), t.color("ink"), shadow=True)
            self._clear_meta()
            self._summary_lbl.configure("添加带封面的游戏后，这里会自动挑选展示。", font("body", 14), t.color("sub"))
            self._play_btn.setEnabled(False)
            self._detail_btn.setEnabled(False)
            self._wish_btn.setEnabled(False)
            return

        item = self._items[self._index]
        detail = lp.details[wid]
        info = lp.infos.get(wid)
        pt = lp.playtimes.get(wid)
        sh = lp.shelves.get(wid)

        kf = font("body", 12, True)
        kf.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 118)
        self._kicker_lbl.setFont(kf)
        self._kicker_lbl.setText(item.kicker)
        self._kicker_lbl.setStyleSheet(f"color:{t.roles['beni']}; background:transparent;")

        self._title_lbl.configure(detail.title, font("body", 34, True), t.color("ink"), shadow=True)

        self._clear_meta()
        meta_parts: list[str] = []
        summary_obj = self.owner.home_page._works_by_id.get(wid)
        brand_text = lp.byline(summary_obj) if summary_obj is not None else (detail.developer or "")
        if brand_text and brand_text != "社团未整理":
            meta_parts.append(brand_text)
        if sh is not None and sh.category:
            meta_parts.append(sh.category)
        if info is not None and info.release_date and len(info.release_date) >= 4 and info.release_date[:4].isdigit():
            meta_parts.append(f"{info.release_date[:4]} 年")
        if pt is not None and pt.total_seconds > 0:
            meta_parts.append("已玩 " + _fmt_hours(pt.total_seconds))
        else:
            meta_parts.append("未玩过")

        pill_bg = t.color("ink", 20).name(QColor.NameFormat.HexArgb)
        for text in meta_parts:
            chip = QLabel(text, self._meta_host)
            chip.setFont(font("body", 13))
            chip.setStyleSheet(
                f"background:{pill_bg}; color:{t.roles['sub']}; border-radius:5px; padding:3px 9px;"
            )
            self._meta_flow.addWidget(chip)

        summary_text = (info.summary or "").strip() if info is not None else ""
        if not summary_text:
            summary_text = "（这部还没有简介）"
        summary_color = QColor(t.roles["ink"])
        summary_color.setAlpha(224)
        self._summary_lbl.configure(summary_text, font("body", 14), summary_color)

        self._detail_btn.setEnabled(True)
        self.sync_play_state()
        self._sync_wishlist_button()

    def _clear_meta(self) -> None:
        while self._meta_flow.count():
            item = self._meta_flow.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()

    def sync_play_state(self) -> None:
        wid = self.current_work_id
        lp = getattr(self.owner, "library_page", None)
        if wid is None or lp is None or wid not in lp.details:
            self._play_btn.setEnabled(False)
            return
        detail = lp.details[wid]
        playing = self.owner.is_work_playing(wid)
        playable = any(cp.kind == "folder" and cp.availability != "missing" for cp in detail.copies)
        writable = self.owner.lib is not None and not self.owner.lib.readonly
        self._play_btn.setText("游戏中" if playing else "▶  开始游戏")
        self._play_btn.setEnabled(writable and playable and not playing)

    def _sync_wishlist_button(self) -> None:
        wid = self.current_work_id
        lib = self.owner.lib
        writable = lib is not None and not lib.readonly
        lp = getattr(self.owner, "library_page", None)
        sh = lp.shelves.get(wid) if (wid is not None and lp is not None) else None
        is_want = sh is not None and sh.status == "想玩"
        self._wish_btn.setText("★ 想玩" if is_want else "☆ 想玩")
        self._wish_btn.active_highlight = is_want
        self._wish_btn.setEnabled(writable and wid is not None)
        self._wish_btn.update()

    def _play_current(self) -> None:
        if self.current_work_id is not None:
            self.owner.start_game(self.current_work_id)

    def _open_detail_current(self) -> None:
        wid = self.current_work_id
        if wid is None:
            return
        self.owner.show_library()
        self.owner.library_page.open_detail(wid)

    def _toggle_wishlist(self) -> None:
        lib = self.owner.lib
        wid = self.current_work_id
        if lib is None or lib.readonly or wid is None:
            return
        lp = self.owner.library_page
        cur = lp.shelves.get(wid)
        new_status = None if (cur is not None and cur.status == "想玩") else "想玩"
        shelf.set_status(lib, wid, new_status)
        lp.shelves = shelf.list_shelf(lib)
        lp._refresh_sidebar()
        lp.view.viewport().update()
        self._sync_wishlist_button()

    def apply_theme(self) -> None:
        self._bg_cache.clear()
        self._sync_text()
        for th in self._thumb_widgets:
            th.update()
        self.update()

    def _layout_overlays(self) -> None:
        txt_w = min(520, max(320, self.width() - 112))
        self._txt_box.setGeometry(56, 110, txt_w, self.height() - 130)
        n = len(self._thumb_widgets)
        if n > 0:
            tw = n * 110 + (n - 1) * 10
            self._thumbs_host.setGeometry(max(56, self.width() - 56 - tw), self.height() - 18 - 62, tw, 62)
        self._txt_box.raise_()
        self._thumbs_host.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._layout_overlays()

    def _get_blurred_bg(self, path: str | None, img: QImage | None, fallback: QPixmap | None, phys_w: int, phys_h: int) -> QPixmap:
        key = (path or "__fallback__", phys_w, phys_h)
        if key in self._bg_cache:
            self._bg_cache.move_to_end(key)
            return self._bg_cache[key]
        src = QPixmap.fromImage(img) if (img is not None and not img.isNull()) else (fallback or QPixmap())
        if src.isNull():
            return QPixmap()
        small = src.scaledToWidth(48, Qt.TransformationMode.SmoothTransformation)
        scaled = small.scaled(max(1, phys_w), max(1, phys_h),
                              Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                              Qt.TransformationMode.SmoothTransformation)
        self._bg_cache[key] = scaled
        self._bg_cache.move_to_end(key)
        while len(self._bg_cache) > 10:
            self._bg_cache.popitem(last=False)
        return scaled

    def _get_art_pixmap(self, path: str | None, img: QImage | None, fallback: QPixmap | None, phys_w: int, phys_h: int, dpr: float) -> QPixmap:
        if img is not None and not img.isNull():
            key = (path or "", phys_w, phys_h)
            if key in self._art_cache:
                self._art_cache.move_to_end(key)
                return self._art_cache[key]
            # Scale slightly above 1.00 (for 1.07x Ken Burns) directly from the full-res source image.
            target_w = min(img.width(), max(phys_w, int(round(phys_w * 1.07))))
            target_h = min(img.height(), max(phys_h, int(round(phys_h * 1.07))))
            scaled = QPixmap.fromImage(
                img.scaled(max(1, target_w), max(1, target_h), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )
            scaled.setDevicePixelRatio(dpr)
            self._art_cache[key] = scaled
            self._art_cache.move_to_end(key)
            while len(self._art_cache) > 10:
                self._art_cache.popitem(last=False)
            return scaled
        return fallback or QPixmap()

    def _paint_motion_layer(
        self,
        p: QPainter,
        w: int,
        h: int,
        paper: QColor,
        work_id: int | None,
        asset: MotionAsset,
        layer: MotionLayer | None,
        video_alpha: float,
        opacity: float,
    ) -> None:
        if opacity <= 0.0:
            return
        detail = self.owner.library_page.details.get(work_id) if work_id is not None else None
        orig_img = self._loader.get_cached(detail.cover_path) if (detail is not None and detail.cover_path) else None
        title_frame = (
            title_in_frame(asset.place, asset.title, orig_img.width(), orig_img.height())
            if (orig_img is not None and not orig_img.isNull())
            else None
        )
        safe_left = float(self._txt_box.x() + self._txt_box.width()) + 24.0
        vx, vy, vw, vh = fit_video_rect(
            w,
            h,
            mode="right",
            focus=asset.focus,
            title=title_frame,
            safe_left=safe_left,
        )
        vrect = QRectF(vx, vy, vw, vh)
        poster_img = self._loader.get_cached(asset.poster)
        has_poster = poster_img is not None and not poster_img.isNull()

        p.save()
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        frame_img = layer.current_image() if layer is not None else None
        video_covers = frame_img is not None and not frame_img.isNull() and video_alpha >= 1.0
        if has_poster and not video_covers:
            # Once the video has fully faded in it hides the poster; skip the extra full-size draw.
            p.setOpacity(opacity)
            p.drawImage(vrect, poster_img, QRectF(poster_img.rect()))

        if frame_img is not None and not frame_img.isNull():
            v_op = opacity * (video_alpha if has_poster else 1.0)
            if v_op > 0.0:
                p.setOpacity(v_op)
                p.drawImage(vrect, frame_img, QRectF(frame_img.rect()))

        edge_w = min(120.0, vw)
        if edge_w > 0.5:
            p.setOpacity(opacity)
            e0 = QColor(paper)
            e0.setAlpha(int(255 * 0.80))
            e1 = QColor(paper)
            e1.setAlpha(0)
            edge_grad = QLinearGradient(vx, 0, vx + 120.0, 0)
            edge_grad.setColorAt(0.0, e0)
            edge_grad.setColorAt(1.0, e1)
            p.fillRect(QRectF(vx, vy, edge_w, vh), QBrush(edge_grad))
        p.restore()

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        w, h = self.width(), self.height()
        paper = t.color("paper")
        p.fillRect(self.rect(), paper)

        wid = self.current_work_id
        detail = self.owner.library_page.details.get(wid) if wid is not None else None
        path = detail.cover_path if detail is not None else None
        img = self._loader.get_cached(path)
        fallback = self.owner.library_page.cache.get(wid) if (wid is not None and self.owner.library_page.cache.has_cover(wid)) else None
        dpr = max(1.0, float(self.devicePixelRatioF()))

        # 1. Blurred background darkened to 42% brightness.
        poster_img = self._loader.get_cached(self.motion_asset.poster) if self.motion_asset is not None else None
        if self.motion_state in ("poster", "video") and poster_img is not None and not poster_img.isNull():
            bg = self._get_blurred_bg(self.motion_asset.poster, poster_img, fallback, int(round(w * dpr)), int(round(h * dpr)))
        else:
            bg = self._get_blurred_bg(path, img, fallback, int(round(w * dpr)), int(round(h * dpr)))
        if not bg.isNull():
            p.fillRect(self.rect(), QColor(0, 0, 0))
            p.save()
            p.setOpacity(0.42)
            ratio = max(w / max(1, bg.width()), h / max(1, bg.height()))
            dw, dh = bg.width() * ratio, bg.height() * ratio
            p.drawPixmap(QRectF((w - dw) / 2, (h - dh) / 2, dw, dh), bg, QRectF(bg.rect()))
            p.restore()

        # 2. Right-side motion video/poster OR static full-res artwork.
        if self.motion_state in ("poster", "video"):
            if self._prev_asset is not None and self._crossfade_alpha < 1.0:
                self._paint_motion_layer(
                    p, w, h, paper, self._prev_work_id,
                    self._prev_asset, self._prev_layer, self._prev_video_alpha,
                    1.0 - self._crossfade_alpha,
                )
                if self.motion_asset is not None:
                    self._paint_motion_layer(
                        p, w, h, paper, wid,
                        self.motion_asset, self._motion_layer, self._motion_video_alpha,
                        self._crossfade_alpha,
                    )
            elif self.motion_asset is not None:
                self._paint_motion_layer(
                    p, w, h, paper, wid,
                    self.motion_asset, self._motion_layer, self._motion_video_alpha,
                    1.0,
                )
        else:
            src_sz = img.size() if (img is not None and not img.isNull()) else (fallback.size() if fallback and not fallback.isNull() else None)
            if src_sz is not None and src_sz.width() > 0 and src_sz.height() > 0:
                avail_w = max(120.0, w * 0.58)
                avail_h = max(100.0, h - 72.0 - 100.0)
                avail = QRectF(w - 56.0 - avail_w, 72.0, avail_w, avail_h)
                scale = min(avail.width() / src_sz.width(), avail.height() / src_sz.height())
                art_w = src_sz.width() * scale
                art_h = src_sz.height() * scale
                art_rect = QRectF(avail.right() - art_w, avail.top() + (avail.height() - art_h) / 2.0, art_w, art_h)

                # Soft shadow behind rounded frame.
                for expand, alpha in ((14, 24), (8, 40), (3, 62)):
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QColor(0, 0, 0, alpha))
                    p.drawRoundedRect(art_rect.adjusted(-expand, -expand + 6, expand, expand + 6), 10 + expand * 0.4, 10 + expand * 0.4)

                art_pix = self._get_art_pixmap(path, img, fallback, int(round(art_w * dpr)), int(round(art_h * dpr)), dpr)
                if not art_pix.isNull():
                    # 18-second ping-pong Ken Burns (1.00 -> 1.07 -> 1.00).
                    ease = 0.5 - 0.5 * math.cos(math.pi * (self._kb_phase / self.KB_HALF_CYCLE_SEC))
                    kb_scale = 1.0 + 0.07 * ease
                    dx = -0.015 * art_w * ease
                    dy = -0.010 * art_h * ease
                    clip = QPainterPath()
                    clip.addRoundedRect(art_rect, 10, 10)
                    p.save()
                    p.setClipPath(clip)
                    dw = art_w * kb_scale
                    dh = art_h * kb_scale
                    draw_rect = QRectF(
                        art_rect.center().x() - dw / 2.0 + dx,
                        art_rect.center().y() - dh / 2.0 + dy,
                        dw,
                        dh,
                    )
                    p.drawPixmap(draw_rect, art_pix, QRectF(art_pix.rect()))
                    p.restore()
            if self._prev_asset is not None and self._crossfade_alpha < 1.0:
                self._paint_motion_layer(
                    p, w, h, paper, self._prev_work_id,
                    self._prev_asset, self._prev_layer, self._prev_video_alpha,
                    1.0 - self._crossfade_alpha,
                )

        # 3. Left & bottom paper-tinted gradients so text blends seamlessly.
        p0 = QColor(paper); p0.setAlpha(245)
        p1 = QColor(paper); p1.setAlpha(199)
        p2 = QColor(paper); p2.setAlpha(0)
        h_grad = QLinearGradient(0, 0, w * 0.58, 0)
        h_grad.setColorAt(0.0, p0)
        h_grad.setColorAt(0.52, p1)
        h_grad.setColorAt(1.0, p2)
        p.fillRect(self.rect(), QBrush(h_grad))

        b0 = QColor(paper); b0.setAlpha(0)
        b1 = QColor(paper); b1.setAlpha(255)
        v_grad = QLinearGradient(0, h * 0.72, 0, h)
        v_grad.setColorAt(0.0, b0)
        v_grad.setColorAt(1.0, b1)
        p.fillRect(self.rect(), QBrush(v_grad))

    def shutdown(self) -> None:
        self.timer.stop()
        self._anim_timer.stop()
        self._release_all_motion()
        self._loader.shutdown()


class StatsBar(QWidget):
    """Non-clickable rounded summary card displaying HomeStats."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.setFixedHeight(84)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(22, 16, 22, 16)
        lay.setSpacing(28)
        self._items: list[tuple[QLabel, QLabel]] = []
        for caption in ("部作品", "个游戏目录", "部最近在玩", "张封面还空着"):
            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(2)
            num_lbl = QLabel("0", self)
            cap_lbl = QLabel(caption, self)
            col.addWidget(num_lbl)
            col.addWidget(cap_lbl)
            lay.addLayout(col)
            self._items.append((num_lbl, cap_lbl))
        lay.addStretch(1)
        self.apply_theme()

    def set_stats(self, stats) -> None:
        values = (stats.works, stats.folders, stats.recent_played, stats.no_cover)
        for (num_lbl, _), val in zip(self._items, values):
            num_lbl.setText(str(val))

    def apply_theme(self) -> None:
        t = self.owner.theme
        for num_lbl, cap_lbl in self._items:
            num_lbl.setFont(font("body", 22, True))
            num_lbl.setStyleSheet(f"color:{t.roles['ink']}; background:transparent;")
            cap_lbl.setFont(font("body", 13))
            cap_lbl.setStyleSheet(f"color:{t.roles['sub']}; background:transparent;")
        self.update()

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), t.color("card"), 10, t.color("line"), 1)


class ContinueCard(QWidget):
    """300x168 wide cover card with blurred backdrop, hover play button, and bottom progress."""

    ART_W = 300
    ART_H = 168

    def __init__(self, owner, work_id: int, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.work_id = work_id
        self._blur_cache: dict[tuple[int, int, int], QPixmap] = {}
        self.setFixedSize(self.ART_W, self.ART_H + 50)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def clear_blur_cache(self) -> None:
        self._blur_cache.clear()

    def _art_rect(self) -> QRectF:
        return QRectF(0, 0, self.ART_W, self.ART_H)

    def _play_circle_rect(self) -> QRectF:
        return QRectF((self.ART_W - 54) / 2.0, (self.ART_H - 54) / 2.0, 54.0, 54.0)

    def _is_playable(self) -> bool:
        lp = self.owner.library_page
        detail = lp.details.get(self.work_id)
        if detail is None or self.owner.lib is None or self.owner.lib.readonly:
            return False
        if self.owner.is_work_playing(self.work_id):
            return False
        return any(cp.kind == "folder" and cp.availability != "missing" for cp in detail.copies)

    def enterEvent(self, event) -> None:
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            pos = event.position()
            if self._is_playable() and self._play_circle_rect().contains(pos):
                self.owner.start_game(self.work_id)
                event.accept()
                return
            self.owner.show_library()
            self.owner.library_page.open_detail(self.work_id)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        lp = self.owner.library_page
        detail = lp.details.get(self.work_id)
        if detail is None:
            return
        pt = lp.playtimes.get(self.work_id)
        secs = pt.total_seconds if pt is not None else 0
        hovered = self.underMouse()

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        art = self._art_rect()
        clip = QPainterPath()
        clip.addRoundedRect(art, 9, 9)
        p.save()
        p.setClipPath(clip)
        p.fillRect(art, t.color("card"))

        if lp.cache.has_cover(self.work_id):
            pix = lp.cache.get(self.work_id)
            blur_key = (self.ART_W, self.ART_H, pix.cacheKey())
            blur = self._blur_cache.get(blur_key)
            if blur is None:
                blur = make_blurred_pixmap(pix, self.ART_W, self.ART_H, 24, 14)
                self._blur_cache[blur_key] = blur
            if not blur.isNull():
                p.save()
                p.setOpacity(0.5)
                p.drawPixmap(art, blur, QRectF(blur.rect()))
                p.restore()
            scale = min(art.width() / max(1, pix.width()), art.height() / max(1, pix.height()))
            dw, dh = pix.width() * scale, pix.height() * scale
            p.drawPixmap(QRectF(art.center().x() - dw / 2.0, art.center().y() - dh / 2.0, dw, dh),
                         pix, QRectF(pix.rect()))

        # Progress bar along bottom edge.
        pct = min(0.95, 0.20 + secs / 15000.0) if secs > 0 else 0.20
        p.fillRect(QRectF(0, art.bottom() - 3, art.width(), 3), QColor(255, 255, 255, 30))
        p.fillRect(QRectF(0, art.bottom() - 3, art.width() * pct, 3), t.color("primary_top"))

        if hovered:
            p.fillRect(art, QColor(10, 9, 13, 96))
            if self._is_playable():
                circle = self._play_circle_rect()
                grad = QLinearGradient(circle.topLeft(), circle.bottomLeft())
                grad.setColorAt(0, t.color("primary_top"))
                grad.setColorAt(1, t.color("primary_bottom"))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(grad))
                p.drawEllipse(circle)
                cx, cy = circle.center().x() + 1.5, circle.center().y()
                tri = QPolygonF([QPointF(cx - 6, cy - 8), QPointF(cx - 6, cy + 8), QPointF(cx + 8, cy)])
                p.setBrush(t.color("on_accent"))
                p.drawPolygon(tri)
        p.restore()

        p.setPen(QPen(t.color("beni" if hovered else "line"), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(art.adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)

        # Title + last-played/total subtitle.
        p.setFont(font("body", 14, hovered))
        p.setPen(t.color("ink"))
        title = p.fontMetrics().elidedText(detail.title, Qt.TextElideMode.ElideRight, self.ART_W)
        p.drawText(QRectF(0, art.bottom() + 8, self.ART_W, 20), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, title)

        last_md = _fmt_short_date(pt.last_played_at if pt else None)
        dur = _fmt_hours(secs) if secs > 0 else "0 分钟"
        sub = f"上次 {last_md} · 共 {dur}" if last_md else f"共 {dur}"
        p.setFont(font("body", 12))
        p.setPen(t.color("sub"))
        p.drawText(QRectF(0, art.bottom() + 30, self.ART_W, 18), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   p.fontMetrics().elidedText(sub, Qt.TextElideMode.ElideRight, self.ART_W))


class PosterCard(QWidget):
    """164x236 portrait card with optional '新' badge, 2-line title, and byline."""

    ART_W = 164
    ART_H = 236

    def __init__(self, owner, work_id: int, *, is_new: bool = False, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.work_id = work_id
        self.is_new = is_new
        self.setFixedSize(self.ART_W, self.ART_H + 62)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def enterEvent(self, event) -> None:
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.owner.show_library()
            self.owner.library_page.open_detail(self.work_id)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        lp = self.owner.library_page
        detail = lp.details.get(self.work_id)
        if detail is None:
            return
        hovered = self.underMouse()

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        art = QRectF(0, 4 if not hovered else 0, self.ART_W, self.ART_H)
        clip = QPainterPath()
        clip.addRoundedRect(art, 9, 9)
        p.save()
        p.setClipPath(clip)
        p.fillRect(art, t.color("card"))

        if lp.cache.has_cover(self.work_id):
            pix = lp.cache.get(self.work_id)
            wide = pix.width() > pix.height() * 0.9
            if wide:
                blur = lp.cache.get_blurred_card(self.work_id)
                if not blur.isNull():
                    p.save()
                    p.setOpacity(0.55)
                    ratio = max(art.width() / max(1, blur.width()), art.height() / max(1, blur.height()))
                    bw, bh = blur.width() * ratio, blur.height() * ratio
                    p.drawPixmap(QRectF(art.center().x() - bw / 2.0, art.center().y() - bh / 2.0, bw, bh),
                                 blur, QRectF(blur.rect()))
                    p.restore()
                scale = min(art.width() / max(1, pix.width()), art.height() / max(1, pix.height()))
            else:
                scale = max(art.width() / max(1, pix.width()), art.height() / max(1, pix.height()))
            dw, dh = pix.width() * scale, pix.height() * scale
            p.drawPixmap(QRectF(art.center().x() - dw / 2.0, art.center().y() - dh / 2.0, dw, dh),
                         pix, QRectF(pix.rect()))

        if self.is_new:
            badge_f = font("body", 10, True)
            p.setFont(badge_f)
            bw = p.fontMetrics().horizontalAdvance("新") + 12
            badge = QRectF(art.left() + 8, art.top() + 8, bw, 18)
            rounded(p, badge, t.color("seal"), 4)
            p.setPen(t.color("on_accent"))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, "新")
        p.restore()

        p.setPen(QPen(t.color("beni" if hovered else "line"), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(art.adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)

        # Two-line elided title below art.
        title_top = self.ART_H + 10
        tf = font("body", 13, hovered)
        p.setFont(tf)
        p.setPen(t.color("ink"))
        lines = _wrap_elide_lines(detail.title, p.fontMetrics(), self.ART_W, 2)
        for idx, line in enumerate(lines):
            p.drawText(QRectF(0, title_top + idx * 18, self.ART_W, 18),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, line)

        # Subtitle: brand · category.
        summary_obj = self.owner.home_page._works_by_id.get(self.work_id)
        brand = lp.byline(summary_obj) if summary_obj is not None else (detail.developer or "")
        if brand == "社团未整理":
            brand = ""
        sh = lp.shelves.get(self.work_id)
        cat = sh.category if (sh is not None and sh.category) else ""
        sub = " · ".join(x for x in (brand, cat) if x)
        if sub:
            p.setFont(font("body", 11))
            p.setPen(t.color("faint"))
            p.drawText(QRectF(0, self.ART_H + 46, self.ART_W, 16),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                       p.fontMetrics().elidedText(sub, Qt.TextElideMode.ElideRight, self.ART_W))


class _ScrollChevronButton(QAbstractButton):
    """Floating left/right chevron button overlaid on CarouselRow."""

    def __init__(self, owner, direction: int, callback, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.direction = direction
        self.setFixedSize(36, 36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clicked.connect(callback)

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = t.color("card_elev" if self.underMouse() else "card", 238)
        border = t.color("beni" if self.underMouse() else "line_hi")
        rounded(p, QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), fill, self.width() / 2.0, border, 1)
        p.setPen(QPen(t.color("ink"), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        cx, cy = self.width() / 2.0, self.height() / 2.0
        off = 3.0 * self.direction
        p.drawLine(QPointF(cx - off, cy - 6), QPointF(cx + off, cy))
        p.drawLine(QPointF(cx + off, cy), QPointF(cx - off, cy + 6))


class _ViewAllButton(QAbstractButton):
    """Quiet right-aligned '查看全部 ›' button."""

    def __init__(self, owner, text: str, callback, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.setText(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clicked.connect(callback)
        fm = QFontMetrics(font("body", 13))
        self.setFixedSize(fm.horizontalAdvance(text) + 12, 24)

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setFont(font("body", 13))
        p.setPen(t.color("beni" if self.underMouse() else "sub"))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, self.text())


class CarouselRow(QWidget):
    """Horizontal card strip with title, optional view-all link, wheel scroll, and hover chevrons."""

    def __init__(self, owner, title: str, subtitle: str, cards: list[QWidget], *, view_all_cb=None, parent=None):
        super().__init__(parent)
        self.owner = owner
        self._cards = list(cards)
        self.setMouseTracking(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(12)
        self._title_lbl = QLabel(title, self)
        self._sub_lbl = QLabel(subtitle, self)
        hdr.addWidget(self._title_lbl)
        hdr.addWidget(self._sub_lbl)
        hdr.addStretch(1)
        self.view_all_button = None
        if view_all_cb is not None:
            self.view_all_button = _ViewAllButton(owner, "查看全部 ›", view_all_cb, self)
            hdr.addWidget(self.view_all_button)
        lay.addLayout(hdr)

        self._scroll = QScrollArea(self)
        self._scroll.setProperty("pagerSkip", True)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.viewport().installEventFilter(self)

        strip = QWidget()
        strip_lay = QHBoxLayout(strip)
        strip_lay.setContentsMargins(0, 0, 0, 0)
        strip_lay.setSpacing(16)
        max_h = 0
        for c in cards:
            strip_lay.addWidget(c)
            max_h = max(max_h, c.height())
        strip_lay.addStretch(1)
        self._scroll.setWidget(strip)
        self._scroll.setFixedHeight(max(120, max_h))
        lay.addWidget(self._scroll)

        self._left_btn = _ScrollChevronButton(owner, -1, lambda: self._step(-1), self)
        self._right_btn = _ScrollChevronButton(owner, 1, lambda: self._step(1), self)
        self._chevron_size = 0
        self._left_btn.hide()
        self._right_btn.hide()
        self._scroll.horizontalScrollBar().valueChanged.connect(self._update_chevrons)
        self._scroll.horizontalScrollBar().rangeChanged.connect(self._update_chevrons)
        pager = getattr(owner, "pager", None)
        if pager is not None and hasattr(pager, "enabled_changed"):
            pager.enabled_changed.connect(self.on_pager_setting_changed)

        self.apply_theme()
        self._update_chevrons()

    def _pager_on(self) -> bool:
        pager = getattr(self.owner, "pager", None)
        if pager is not None:
            return bool(pager.enabled)
        if getattr(self.owner, "screenshot_mode", False):
            return False
        settings = getattr(self.owner, "settings", None)
        return bool(settings and settings.data.get("page_buttons", True) is not False)

    def _step(self, direction: int) -> None:
        bar = self._scroll.horizontalScrollBar()
        step = max(1, round(bar.pageStep() * 0.85)) if self._pager_on() else 480
        self._nudge(direction * step)

    def _nudge(self, delta: int) -> None:
        bar = self._scroll.horizontalScrollBar()
        bar.setValue(bar.value() + delta)

    def _position_chevrons(self, size: int) -> None:
        g = self._scroll.geometry()
        cy = g.top() + max(20, (g.height() - 60) // 2 - size // 2)
        self._left_btn.move(8, cy)
        self._right_btn.move(max(8, g.right() - size - 8), cy)
        self._left_btn.raise_()
        self._right_btn.raise_()

    @Slot()
    def on_pager_setting_changed(self, *_args) -> None:
        self._update_chevrons()

    def _update_chevrons(self) -> None:
        pager_on = self._pager_on()
        size = 44 if pager_on else 36
        if size != self._chevron_size:
            self._chevron_size = size
            for b in (self._left_btn, self._right_btn):
                b.setFixedSize(size, size)
                b.setAutoRepeat(pager_on)
                if pager_on:
                    b.setAutoRepeatDelay(400)
                    b.setAutoRepeatInterval(150)
        self._position_chevrons(size)

        bar = self._scroll.horizontalScrollBar()
        show_allowed = pager_on or self.underMouse()
        can_scroll = bar.maximum() > bar.minimum()
        self._left_btn.setVisible(show_allowed and can_scroll and bar.value() > bar.minimum())
        self._right_btn.setVisible(show_allowed and can_scroll and bar.value() < bar.maximum())

    def enterEvent(self, event) -> None:
        self._update_chevrons()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if self._pager_on():
            self._update_chevrons()
        else:
            self._left_btn.hide()
            self._right_btn.hide()
        super().leaveEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._update_chevrons()
        QTimer.singleShot(0, self, self._update_chevrons)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_chevrons()

    def eventFilter(self, obj, event) -> bool:
        if obj is self._scroll.viewport():
            etype = event.type()
            if etype in (QEvent.Type.Resize, QEvent.Type.Show):
                self._update_chevrons()
            elif etype == QEvent.Type.Wheel:
                bar = self._scroll.horizontalScrollBar()
                if bar.maximum() > 0:
                    dx = event.angleDelta().x()
                    dy = event.angleDelta().y()
                    delta = dx if abs(dx) >= abs(dy) else dy
                    if delta != 0:
                        step = -delta
                        new_val = max(bar.minimum(), min(bar.maximum(), bar.value() + step))
                        if new_val != bar.value():
                            bar.setValue(new_val)
                            event.accept()
                            return True
        return super().eventFilter(obj, event)

    def clear_caches(self) -> None:
        for c in self._cards:
            if hasattr(c, "clear_blur_cache"):
                c.clear_blur_cache()

    def apply_theme(self) -> None:
        t = self.owner.theme
        self._title_lbl.setFont(font("body", 18, True))
        self._title_lbl.setStyleSheet(f"color:{t.roles['ink']}; background:transparent;")
        self._sub_lbl.setFont(font("body", 12))
        self._sub_lbl.setStyleSheet(f"color:{t.roles['faint']}; background:transparent;")
        if self.view_all_button is not None:
            self.view_all_button.update()
        self._left_btn.update()
        self._right_btn.update()
        self.clear_caches()
        for c in self._cards:
            c.update()


class _HomeCanvas(QWidget):
    """Scrollable content canvas painting the paper background."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def paintEvent(self, event) -> None:
        QPainter(self).fillRect(self.rect(), self.owner.theme.color("paper"))


class HomePage(QWidget):
    """Main home screen: hero banner + summary stats + continue/recent/category rows."""

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setObjectName("homePage")
        self.snapshot: HomeSnapshot | None = None
        self.view_all_buttons: dict[str, QAbstractButton] = {}
        self._rows: list[CarouselRow] = []
        self._works_by_id: dict[int, object] = {}
        self._lib_key: str | None = None
        self._active = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(self.scroll)

        self._canvas = _HomeCanvas(owner)
        canvas_lay = QVBoxLayout(self._canvas)
        canvas_lay.setContentsMargins(0, 0, 0, 0)
        canvas_lay.setSpacing(0)

        self.hero = HeroBanner(owner, self._canvas)
        canvas_lay.addWidget(self.hero)

        body = QWidget(self._canvas)
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(56, 6, 56, 48)
        body_lay.setSpacing(26)

        self.stats_bar = StatsBar(owner, body)
        body_lay.addWidget(self.stats_bar)

        self._rows_host = QWidget(body)
        self._rows_lay = QVBoxLayout(self._rows_host)
        self._rows_lay.setContentsMargins(0, 0, 0, 0)
        self._rows_lay.setSpacing(26)
        body_lay.addWidget(self._rows_host)
        body_lay.addStretch(1)

        canvas_lay.addWidget(body, 1)
        self.scroll.setWidget(self._canvas)

    def clear_card_caches(self) -> None:
        for row in self._rows:
            row.clear_caches()

    def refresh(self) -> None:
        lp = self.owner.library_page
        self._works_by_id = {w.id: w for w in lp.works}
        lib_key = getattr(self.owner.lib, "uuid", None) or getattr(self.owner.lib, "path", None)
        same_lib = lib_key is not None and lib_key == self._lib_key
        if not same_lib:
            self._lib_key = lib_key
            self.hero.clear_caches()
            self.clear_card_caches()
        now = datetime.now(timezone.utc)
        snap = build_home(
            lp.works,
            lp.playtimes,
            lp.shelves,
            list(lp.sources.values()),
            now=now,
            seed=daily_seed(now),
        )
        self.snapshot = snap
        same_hero = same_lib and bool(snap.hero) and ([h.work_id for h in snap.hero] == [h.work_id for h in self.hero._items])
        if same_hero:
            self.hero.refresh_same_items(snap.hero)
        else:
            self.hero.set_items(snap.hero)
        self.stats_bar.set_stats(snap.stats)
        self._rebuild_rows(snap)
        self.hero.set_active(self._active and self.isVisible())

    def _rebuild_rows(self, snap: HomeSnapshot) -> None:
        while self._rows_lay.count():
            item = self._rows_lay.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._rows.clear()
        self.view_all_buttons.clear()

        if snap.continue_ids:
            cards = [ContinueCard(self.owner, wid) for wid in snap.continue_ids]
            row = CarouselRow(self.owner, "继续游戏", "按最近一次游玩排序", cards, parent=self._rows_host)
            self._rows_lay.addWidget(row)
            self._rows.append(row)

        if snap.recent_ids:
            cards = [PosterCard(self.owner, wid, is_new=(wid in snap.new_ids)) for wid in snap.recent_ids]
            row = CarouselRow(
                self.owner,
                "最近加入",
                "新入库的作品",
                cards,
                view_all_cb=self._jump_recent,
                parent=self._rows_host,
            )
            self._rows_lay.addWidget(row)
            self._rows.append(row)

        for cat, ids, total in snap.category_rows:
            cards = [PosterCard(self.owner, wid) for wid in ids]
            row = CarouselRow(
                self.owner,
                cat,
                f"共 {total} 部",
                cards,
                view_all_cb=lambda checked=False, c=cat: self._jump_category(c),
                parent=self._rows_host,
            )
            self._rows_lay.addWidget(row)
            self._rows.append(row)
            if row.view_all_button is not None:
                self.view_all_buttons[cat] = row.view_all_button

    def _jump_recent(self) -> None:
        self.owner.show_library()
        self.owner.library_page.set_filter("最近")

    def _jump_category(self, category: str) -> None:
        self.owner.show_library()
        self.owner.library_page.set_category_filter(category)

    def sync_play_state(self) -> None:
        self.hero.sync_play_state()
        for row in self._rows:
            row.update()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self.hero.set_active(self._active and self.isVisible())

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.hero.set_active(self._active)

    def hideEvent(self, event) -> None:
        self.hero.set_active(False)
        super().hideEvent(event)

    def on_pager_setting_changed(self) -> None:
        for row in self._rows:
            row.on_pager_setting_changed()

    def apply_theme(self) -> None:
        self.hero.apply_theme()
        self.stats_bar.apply_theme()
        for row in self._rows:
            row.apply_theme()
        self._canvas.update()
        self.update()

    def cleanup(self) -> None:
        self.hero.shutdown()
