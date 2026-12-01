"""Launch splash page shown when auto-opening a remembered library."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import random
import time

from PySide6.QtCore import Qt, QPointF, QRect, QRectF, QSize, QTimer
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QImageReader,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QShortcut,
    QTransform,
)
from PySide6.QtWidgets import QAbstractButton, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from .frame import interactive_at, start_move, toggle_maximize
from .home_model import pick_launch_cover
from .home_page import _CoverLoader
from .library import is_packed_only, make_blurred_pixmap
from .metawidgets import FlowLayout
from .motion import MotionAsset, MotionLayer, find_motion, fit_video_rect, title_in_frame
from .theme import font
from .widgets import WindowControls, rounded
from .workers import Job


def _painter_dpr(widget: QWidget, p: QPainter) -> float:
    dpr = float(widget.devicePixelRatioF())
    pe = p.paintEngine()
    if pe is not None and pe.paintDevice() is not None:
        dpr = max(dpr, float(pe.paintDevice().devicePixelRatioF()))
    return max(1.0, dpr)


def read_cover_size(path: str) -> tuple[int, int] | None:
    if not path:
        return None
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    sz = reader.size()
    if sz.isValid() and sz.width() > 0 and sz.height() > 0:
        return (sz.width(), sz.height())
    return None


def _fmt_last_opened(iso_str: str | None) -> str:
    if not iso_str:
        return "第一次打开"
    text = iso_str.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return "第一次打开"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return "上次打开 " + dt.astimezone().strftime("%m-%d %H:%M")


class _GradientLogo(QWidget):
    """58px serif '蔵書帖' rendered with a vertical gradient from theme colors."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.setFixedHeight(72)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._cache: QPixmap | None = None
        self._cache_key: tuple | None = None

    def invalidate(self) -> None:
        self._cache = None
        self._cache_key = None
        self.update()

    def paintEvent(self, event) -> None:
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        t = self.owner.theme
        p = QPainter(self)
        dpr = _painter_dpr(self, p)
        key = (t.name, w, h, round(dpr, 2))
        if self._cache is None or self._cache_key != key:
            pix = QPixmap(max(1, int(round(w * dpr))), max(1, int(round(h * dpr))))
            pix.setDevicePixelRatio(dpr)
            pix.fill(Qt.GlobalColor.transparent)
            gp = QPainter(pix)
            gp.setRenderHint(QPainter.RenderHint.Antialiasing)
            f = font("editorial", 58, True)
            f.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 112)
            fm = QFontMetrics(f)
            path = QPainterPath()
            path.addText(0, fm.ascent() + 4, f, "蔵書帖")

            # Soft glow shadow underneath.
            glow = t.color("beni", 64)
            gp.save()
            gp.translate(0, 3)
            gp.fillPath(path, glow)
            gp.restore()

            top_c = t.color("beni").lighter(165) if t.name != "day" else t.color("primary_top")
            grad = QLinearGradient(0, 0, 0, h)
            grad.setColorAt(0.0, top_c)
            grad.setColorAt(0.70, t.color("beni"))
            grad.setColorAt(1.0, t.color("sakura"))
            gp.fillPath(path, QBrush(grad))
            gp.end()
            self._cache = pix
            self._cache_key = key
        p.drawPixmap(0, 0, self._cache)


class _LaunchCard(QWidget):
    """Translucent library card in the left launch panel."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(6)

        self.name_label = QLabel("library.galdb", self)
        self.meta_label = QLabel("正在载入…", self)
        self.meta_label.setWordWrap(True)
        lay.addWidget(self.name_label)
        lay.addWidget(self.meta_label)

        self._chips_host = QWidget(self)
        self._chips_flow = FlowLayout(self._chips_host, spacing=6)
        lay.addWidget(self._chips_host)
        self._chips_host.hide()

        self.apply_theme()

    def set_info(self, filename: str, meta_text: str, folder_tags: list[str]) -> None:
        self.name_label.setText(filename)
        self.meta_label.setText(meta_text)
        while self._chips_flow.count():
            item = self._chips_flow.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        t = self.owner.theme
        for tag in folder_tags:
            chip = QLabel(tag, self._chips_host)
            chip.setFont(font("body", 11))
            chip.setStyleSheet(
                f"background:{t.roles['chip']}; color:{t.roles['sub']}; border-radius:4px; padding:2px 7px;"
            )
            self._chips_flow.addWidget(chip)
        self._chips_host.setVisible(bool(folder_tags))

    def apply_theme(self) -> None:
        t = self.owner.theme
        self.name_label.setFont(font("body", 17, True))
        self.name_label.setStyleSheet(f"color:{t.roles['ink']}; background:transparent;")
        self.meta_label.setFont(font("body", 12))
        self.meta_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent;")
        for i in range(self._chips_flow.count()):
            w = self._chips_flow.itemAt(i).widget()
            if w is not None:
                w.setStyleSheet(
                    f"background:{t.roles['chip']}; color:{t.roles['sub']}; border-radius:4px; padding:2px 7px;"
                )
        self.update()

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = t.color("card", 184)
        border = t.color("beni", 115)
        rounded(p, QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), fill, 10, border, 1)


class _TextLinkButton(QAbstractButton):
    """Quiet text button ('打开其他库…')."""

    def __init__(self, owner, text: str, callback, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.setText(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedHeight(28)
        self.clicked.connect(callback)

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setFont(font("body", 13))
        p.setPen(t.color("beni" if self.underMouse() else "sub"))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())


class _EnterButton(QAbstractButton):
    """60px primary enter button with periodic diagonal sheen sweep."""

    def __init__(self, owner, callback, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.shine_phase = 0.0  # 0..1 across 3.6s cycle
        self.setText("进 入 书 库")
        self.setFixedHeight(60)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clicked.connect(callback)

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(1.0 if self.isEnabled() else 0.52)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)

        clip = QPainterPath()
        clip.addRoundedRect(rect, 10, 10)
        p.save()
        p.setClipPath(clip)
        grad = QLinearGradient(0, 0, 0, self.height())
        grad.setColorAt(0, t.color("primary_top"))
        grad.setColorAt(1, t.color("primary_bottom"))
        p.fillRect(rect, QBrush(grad))

        # Diagonal sheen sweeps during the final 40% of the 3.6s cycle.
        if self.isEnabled() and self.shine_phase > 0.60:
            u = (self.shine_phase - 0.60) / 0.40
            x = -90.0 + (self.width() + 180.0) * u
            sheen = QLinearGradient(x - 36, 0, x + 36, 0)
            sheen.setColorAt(0.0, QColor(255, 255, 255, 0))
            sheen.setColorAt(0.5, QColor(255, 255, 255, 130))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
            poly = QPainterPath()
            poly.moveTo(x - 24, self.height())
            poly.lineTo(x + 12, 0)
            poly.lineTo(x + 72, 0)
            poly.lineTo(x + 36, self.height())
            poly.closeSubpath()
            p.fillPath(poly, QBrush(sheen))

        p.setPen(QPen(QColor(255, 255, 255, 90 if self.underMouse() and self.isEnabled() else 60), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 10, 10)
        p.restore()

        ef = font("body", 19, True)
        ef.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 125)
        p.setFont(ef)
        p.setPen(t.color("on_accent"))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.text())


class _CircleIconButton(QAbstractButton):
    """38x38 translucent circular icon button for bottom-right launch controls."""

    def __init__(self, owner, kind: str, tooltip: str, callback, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.kind = kind
        self.setFixedSize(38, 38)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clicked.connect(callback)

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hover = self.underMouse() and self.isEnabled()
        fill = t.color("card", 210) if hover else QColor(10, 9, 13, 125)
        border = t.color("beni") if hover else t.color("ink", 70)
        rounded(p, QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), fill, 19, border, 1)

        color = t.color("ink" if hover else "sub")
        p.setPen(QPen(color, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        if self.kind == "refresh":
            arc = QRectF(cx - 6.5, cy - 6.5, 13, 13)
            p.drawArc(arc, 35 * 16, 285 * 16)
            p.drawLine(QPointF(cx + 4.5, cy - 5.5), QPointF(cx + 6.5, cy - 2.0))
            p.drawLine(QPointF(cx + 4.5, cy - 5.5), QPointF(cx + 1.5, cy - 4.0))
        elif self.kind == "settings":
            p.drawEllipse(QRectF(cx - 5.2, cy - 5.2, 10.4, 10.4))
            p.drawEllipse(QRectF(cx - 2.1, cy - 2.1, 4.2, 4.2))
            for i in range(6):
                a = math.radians(i * 60)
                p.drawLine(
                    QPointF(cx + 5.2 * math.cos(a), cy + 5.2 * math.sin(a)),
                    QPointF(cx + 7.4 * math.cos(a), cy + 7.4 * math.sin(a)),
                )


class LaunchPage(QWidget):
    """Full-bleed launch splash screen with Ken Burns cover and floating embers."""

    KB_HALF_CYCLE_SEC = 26.0
    FADE_SEC = 0.60
    CROSSFADE_SEC = 0.80
    SHINE_CYCLE_SEC = 3.6

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setObjectName("launchPage")
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.background_work_id: int | None = None
        self.motion_state: str = "static"
        self.motion_asset: MotionAsset | None = None
        self._active = False
        self._prev_last_opened: str | None = None
        self._lib_path: str = ""
        self._cover_seed = random.SystemRandom().randint(1, 10_000_000)
        self._candidates: list[tuple[int, int, int]] = []
        self._works_by_id: dict[int, object] = {}
        self._size_cache: dict[tuple[str, float], tuple[int, int] | None] = {}
        self._size_gen: int = 0
        self._size_jobs: set[Job] = set()
        self._closed: bool = False
        self._motion_assets: dict[int, MotionAsset] = {}
        self._motion_probed: bool = False
        self._cover_sizes: dict[int, tuple[int, int]] = {}
        self._motion_layer: MotionLayer | None = None
        self._motion_video_alpha: float = 0.0
        self._prev_layer: MotionLayer | None = None
        self._prev_asset: MotionAsset | None = None
        self._prev_video_alpha: float = 1.0
        self._prev_cover_size: tuple[int, int] | None = None
        self._crossfade_alpha: float = 1.0

        self._loader = _CoverLoader(self, max_entries=8)
        self._loader.decoded.connect(self._on_cover_decoded)
        self._bg_cache: OrderedDict[tuple[str, int, int], QPixmap] = OrderedDict()
        self._last_bg_path: str | None = None
        self._last_bg_pix: QPixmap | None = None
        self._resizing: bool = False
        self._mask_cache: QPixmap | None = None
        self._mask_key: tuple | None = None
        self._ember_sprite: QPixmap | None = None
        self._ember_sprite_key: tuple | None = None

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(150)
        self._resize_timer.timeout.connect(self._on_resize_settled)

        self._return_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Return), self)
        self._return_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._return_shortcut.activated.connect(self._enter_home)
        self._enter_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Enter), self)
        self._enter_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._enter_shortcut.activated.connect(self._enter_home)

        self._fade_alpha = 0.0
        self._fading_in = False
        self._kb_phase = 0.0
        self._shine_elapsed = 0.0
        self._last_tick = time.monotonic()

        rng = random.Random(2026)
        self._embers = [
            [
                rng.random(),           # x (0..1)
                rng.random(),           # y (0..1)
                rng.uniform(0.9, 2.6),  # radius
                rng.uniform(0.014, 0.032),  # vertical speed per sec
                rng.uniform(0.0, math.tau),  # sway phase
                rng.uniform(0.28, 0.85),     # alpha
            ]
            for _ in range(62)
        ]

        self.embers_timer = QTimer(self)
        self.embers_timer.setInterval(33)
        self.embers_timer.timeout.connect(self._tick)

        # Left 400px panel (padding 64/48/40).
        self._panel = QWidget(self)
        panel_lay = QVBoxLayout(self._panel)
        panel_lay.setContentsMargins(48, 64, 48, 40)
        panel_lay.setSpacing(0)

        self._logo = _GradientLogo(owner, self._panel)
        panel_lay.addWidget(self._logo)
        panel_lay.addSpacing(8)

        self._logo_sub = QLabel("GALPANEL 2", self._panel)
        panel_lay.addWidget(self._logo_sub)
        panel_lay.addSpacing(52)

        self._lib_hdr = QLabel("书 库", self._panel)
        panel_lay.addWidget(self._lib_hdr)
        panel_lay.addSpacing(10)

        self._lib_card = _LaunchCard(owner, self._panel)
        panel_lay.addWidget(self._lib_card)
        panel_lay.addSpacing(10)

        self._other_btn = _TextLinkButton(owner, "打开其他库…", owner.choose_library, self._panel)
        panel_lay.addWidget(self._other_btn)
        panel_lay.addStretch(1)

        self.enter_button = _EnterButton(owner, self._enter_home, self._panel)
        self.enter_button.setObjectName("launchEnterButton")
        self.enter_button.setEnabled(False)
        self.enter_button.setText("载入中…")
        panel_lay.addWidget(self.enter_button)

        # Bottom-right artwork caption & controls.
        self._foot = QWidget(self)
        foot_lay = QHBoxLayout(self._foot)
        foot_lay.setContentsMargins(0, 0, 0, 0)
        foot_lay.setSpacing(16)

        now_col = QVBoxLayout()
        now_col.setContentsMargins(0, 0, 0, 0)
        now_col.setSpacing(4)
        self._now_title = QLabel("", self._foot)
        self._now_sub = QLabel("", self._foot)
        now_col.addWidget(self._now_title)
        now_col.addWidget(self._now_sub)
        foot_lay.addLayout(now_col, 1)

        self._swap_btn = _CircleIconButton(owner, "refresh", "换一张", self._swap_cover, self._foot)
        self._settings_btn = _CircleIconButton(owner, "settings", "设定", owner.configure, self._foot)
        foot_lay.addWidget(self._swap_btn, 0, Qt.AlignmentFlag.AlignBottom)
        foot_lay.addWidget(self._settings_btn, 0, Qt.AlignmentFlag.AlignBottom)

        # Top-right frameless window controls (same as TitlePage).
        self.window_controls = WindowControls(owner, self, prefix="launch")

        self._layout_children()
        self.apply_theme()

    def _motion_enabled(self) -> bool:
        return self.owner.settings.data.get("motion_posters", True) is not False

    def _release_prev_motion(self) -> None:
        if self._prev_layer is not None:
            self._prev_layer.release()
            self._prev_layer = None
        self._prev_asset = None
        self._prev_video_alpha = 1.0
        self._prev_cover_size = None
        self._crossfade_alpha = 1.0

    def _release_current_motion(self) -> None:
        if self._motion_layer is not None:
            self._motion_layer.release()
            self._motion_layer = None
        self._motion_video_alpha = 0.0

    def _release_all_motion(self) -> None:
        self._release_prev_motion()
        self._release_current_motion()

    def _start_motion_asset(self, asset: MotionAsset, *, crossfade: bool, prev_wid: int | None) -> None:
        if crossfade and self._motion_layer is not None:
            self._release_prev_motion()
            self._prev_layer = self._motion_layer
            self._prev_asset = self.motion_asset
            self._prev_video_alpha = self._motion_video_alpha
            self._prev_cover_size = self._cover_sizes.get(prev_wid) if prev_wid is not None else None
            self._motion_layer = None
            self._crossfade_alpha = 0.0
        else:
            self._release_all_motion()
            self._crossfade_alpha = 1.0

        self.motion_asset = asset
        self.motion_state = "poster"
        self._motion_video_alpha = 0.0
        self._loader.request(asset.work_id, asset.poster)

        if self._active and self.isVisible():
            layer = MotionLayer(asset, play_intro=True, parent=self)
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
        self._restore_static_cover()
        self.update()

    def _restore_static_cover(self) -> None:
        wid = self.background_work_id
        detail = self.owner.library_page.details.get(wid) if wid is not None else None
        if detail is not None and detail.cover_path:
            if self._loader.get_cached(detail.cover_path) is not None:
                self._fade_alpha = 1.0
                self._fading_in = False
            else:
                self._fade_alpha = 0.0
                self._fading_in = False
                self._loader.request(wid, detail.cover_path)

    def _cancel_size_jobs(self) -> None:
        self._size_gen += 1
        for job in list(self._size_jobs):
            job.cancel()

    def prepare_loading(self, lib_path: str, prev_last_opened: str | None) -> None:
        self._cancel_size_jobs()
        self._release_all_motion()
        self._lib_path = lib_path or ""
        self._prev_last_opened = prev_last_opened
        self.background_work_id = None
        self.motion_state = "static"
        self.motion_asset = None
        self._motion_assets = {}
        self._motion_probed = False
        self._cover_sizes = {}
        self._candidates = []
        self._works_by_id = {}
        self._last_bg_path = None
        self._last_bg_pix = None
        self._fade_alpha = 0.0
        self._fading_in = False
        self.enter_button.setEnabled(False)
        self.enter_button.setText("载入中…")
        name = Path(self._lib_path).name if self._lib_path else "library.galdb"
        self._lib_card.set_info(name, _fmt_last_opened(prev_last_opened), [])
        self._now_title.setText("")
        self._now_sub.setText("")
        self._swap_btn.setEnabled(False)
        self.update()

    def on_library_loaded(self) -> None:
        lp = self.owner.library_page
        self._works_by_id = {w.id: w for w in lp.works}
        visible_works = [w for w in lp.works if not w.hidden]
        name = Path(self.owner.lib.path).name if self.owner.lib else (Path(self._lib_path).name or "library.galdb")
        meta_text = f"{len(visible_works)} 部作品 · {_fmt_last_opened(self._prev_last_opened)}"
        source_tags = [
            (s.label or "").strip() or s.path
            for s in sorted(lp.sources.values(), key=lambda x: x.id)
        ]
        self._lib_card.set_info(name, meta_text, source_tags[:4])

        # Collect eligible works in memory; probe image sizes and motion folders off the main thread.
        items: list[tuple[int, str]] = []
        for w in lp.works:
            if w.hidden or not w.has_cover or is_packed_only(w):
                continue
            detail = lp.details.get(w.id)
            if detail is None or not detail.cover_path:
                continue
            items.append((w.id, detail.cover_path))

        self.enter_button.setEnabled(True)
        self.enter_button.setText("进 入 书 库")
        if self._active and self.isVisible():
            self.setFocus()

        self._cancel_size_jobs()
        gen = self._size_gen
        expected_lib = self.owner.lib
        if not items:
            self._candidates = []
            self._cover_sizes = {}
            self._motion_assets = {}
            self._motion_probed = False
            self._pick_cover(exclude_id=None)
            return

        cache_snapshot = dict(self._size_cache)
        lib_path = expected_lib.path if expected_lib is not None else self._lib_path
        check_motion = self._motion_enabled()

        def probe(is_cancelled):
            candidates: list[tuple[int, int, int]] = []
            new_entries: dict[tuple[str, float], tuple[int, int] | None] = {}
            motion_assets: dict[int, MotionAsset] = {}
            for wid, cover_path in items:
                if is_cancelled():
                    return None
                try:
                    mtime = os.path.getmtime(cover_path)
                except OSError:
                    mtime = None
                key = (cover_path, mtime)
                if mtime is not None and key in cache_snapshot:
                    sz = cache_snapshot[key]
                else:
                    sz = read_cover_size(cover_path)
                    if mtime is not None:
                        new_entries[key] = sz
                if sz is not None and sz[0] > 0 and sz[1] > 0:
                    candidates.append((wid, sz[0], sz[1]))
                    if check_motion and lib_path:
                        asset = find_motion(lib_path, wid)
                        if asset is not None:
                            motion_assets[wid] = asset
            return candidates, new_entries, motion_assets, check_motion

        job = Job(probe, self)
        self._size_jobs.add(job)
        job.result.connect(
            lambda res, g=gen, lib=expected_lib: self._on_sizes_ready(g, lib, res),
            Qt.ConnectionType.QueuedConnection,
        )
        job.finished.connect(lambda j=job: self._cleanup_size_job(j))
        job.start()

    def _cleanup_size_job(self, job: Job) -> None:
        self._size_jobs.discard(job)
        job.deleteLater()

    def _on_sizes_ready(self, gen: int, expected_lib, res) -> None:
        if self._closed or gen != self._size_gen or self.owner.lib is not expected_lib or res is None:
            return
        candidates, new_entries, motion_assets, probed_motion = res
        self._size_cache.update(new_entries)
        self._candidates = candidates
        self._cover_sizes = {wid: (cw, ch) for wid, cw, ch in candidates}
        self._motion_assets = motion_assets
        self._motion_probed = probed_motion
        self._pick_cover(exclude_id=None)

    def _pick_cover(self, exclude_id: int | None) -> None:
        prev_wid = self.background_work_id
        pool = [c for c in self._candidates if c[0] != exclude_id] if (exclude_id is not None and len(self._candidates) > 1) else self._candidates
        motion_ids = self._motion_assets.keys() if self._motion_enabled() else ()
        wid = pick_launch_cover(pool, self._cover_seed, motion_ids=motion_ids)
        self.background_work_id = wid
        self._swap_btn.setEnabled(len(self._candidates) > 1)
        lp = self.owner.library_page
        if wid is None or wid not in lp.details:
            self._release_all_motion()
            self.motion_asset = None
            self.motion_state = "static"
            self._now_title.setText("")
            self._now_sub.setText("")
            self._fade_alpha = 0.0
            self._fading_in = False
            self.update()
            return

        detail = lp.details[wid]
        summary_obj = self._works_by_id.get(wid)
        brand = lp.byline(summary_obj) if summary_obj is not None else (detail.developer or "")
        if brand == "社团未整理":
            brand = ""
        sh = lp.shelves.get(wid)
        cat = sh.category if (sh is not None and sh.category) else ""
        self._now_title.setText(detail.title)
        self._now_sub.setText(" · ".join(x for x in (brand, cat) if x))

        if detail.cover_path:
            self._loader.request(wid, detail.cover_path)

        if self._motion_enabled() and wid in self._motion_assets:
            self._start_motion_asset(
                self._motion_assets[wid],
                crossfade=(exclude_id is not None),
                prev_wid=prev_wid,
            )
            self.update()
            return

        self._release_all_motion()
        self.motion_asset = None
        self.motion_state = "static"
        if detail.cover_path:
            cached = self._loader.get_cached(detail.cover_path)
            if cached is not None:
                self._fade_alpha = 0.0
                self._fading_in = True
            else:
                self._fade_alpha = 0.0
                self._fading_in = False
        self.update()

    def _on_cover_decoded(self, work_id: int, path: str, img: QImage) -> None:
        if img is None or img.isNull():
            return
        if self.motion_state in ("poster", "video"):
            if (self.motion_asset is not None and path == self.motion_asset.poster) or (
                self._prev_asset is not None and path == self._prev_asset.poster
            ):
                self.update()
            return
        if work_id == self.background_work_id:
            detail = self.owner.library_page.details.get(work_id)
            if detail is not None and path == detail.cover_path:
                self._fade_alpha = 0.0
                self._fading_in = True
                self.update()

    def _swap_cover(self) -> None:
        if len(self._candidates) <= 1:
            return
        self._cover_seed += 1
        self._pick_cover(exclude_id=self.background_work_id)

    def _enter_home(self) -> None:
        if self.enter_button.isEnabled():
            self.owner.show_home()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        if self._active and self.isVisible():
            self.setFocus()
            self._last_tick = time.monotonic()
            if not self.embers_timer.isActive():
                self.embers_timer.start()
            if self._motion_enabled():
                if self._motion_layer is not None:
                    self._motion_layer.resume()
                    if self._prev_layer is not None:
                        self._prev_layer.resume()
                elif self.background_work_id is not None and self.background_work_id in self._motion_assets:
                    self._start_motion_asset(
                        self._motion_assets[self.background_work_id],
                        crossfade=False,
                        prev_wid=None,
                    )
        else:
            self.embers_timer.stop()
            if self.owner.isMinimized():
                if self._motion_layer is not None:
                    self._motion_layer.pause()
                if self._prev_layer is not None:
                    self._prev_layer.pause()
            else:
                self._release_all_motion()
                self.motion_state = "static"
                self.motion_asset = None

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.setFocus()
        if self._active:
            self._last_tick = time.monotonic()
            if not self.embers_timer.isActive():
                self.embers_timer.start()
            if self._motion_enabled():
                if self._motion_layer is not None:
                    self._motion_layer.resume()
                    if self._prev_layer is not None:
                        self._prev_layer.resume()
                elif self.background_work_id is not None and self.background_work_id in self._motion_assets:
                    self._start_motion_asset(
                        self._motion_assets[self.background_work_id],
                        crossfade=False,
                        prev_wid=None,
                    )

    def hideEvent(self, event) -> None:
        self.embers_timer.stop()
        if not self._active and not self.owner.isMinimized():
            self._release_all_motion()
            self.motion_state = "static"
            self.motion_asset = None
        super().hideEvent(event)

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
        if self._motion_probed:
            self._motion_assets[work_id] = asset

    def on_motion_setting_changed(self) -> None:
        if not self._motion_enabled():
            self._release_all_motion()
            self.motion_state = "static"
            self.motion_asset = None
            self._restore_static_cover()
            self.update()
            return
        if self._active and self.isVisible():
            if self.background_work_id is not None and self.background_work_id in self._motion_assets:
                if self._motion_layer is None:
                    self._start_motion_asset(
                        self._motion_assets[self.background_work_id],
                        crossfade=False,
                        prev_wid=None,
                    )
            elif not self._motion_probed and self.owner.lib is not None:
                self.on_library_loaded()
            self.update()

    def mousePressEvent(self, event) -> None:
        if (event.button() == Qt.MouseButton.LeftButton and self.owner.native_frame is False
                and not interactive_at(self, event.position().toPoint())):
            start_move(self.owner)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if (event.button() == Qt.MouseButton.LeftButton and self.owner.native_frame is False
                and not interactive_at(self, event.position().toPoint())):
            toggle_maximize(self.owner)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.0, min(0.2, now - self._last_tick))
        self._last_tick = now

        self._shine_elapsed = (self._shine_elapsed + dt) % self.SHINE_CYCLE_SEC
        self.enter_button.shine_phase = self._shine_elapsed / self.SHINE_CYCLE_SEC
        self.enter_button.update()

        if self.motion_state in ("poster", "video"):
            if self.motion_state == "video" and self._motion_video_alpha < 1.0:
                self._motion_video_alpha = min(1.0, self._motion_video_alpha + dt / self.FADE_SEC)
            if self._crossfade_alpha < 1.0:
                self._crossfade_alpha = min(1.0, self._crossfade_alpha + dt / self.CROSSFADE_SEC)
                if self._crossfade_alpha >= 1.0:
                    self._release_prev_motion()
        else:
            self._kb_phase += dt
            if self._fading_in and self._fade_alpha < 1.0:
                self._fade_alpha = min(1.0, self._fade_alpha + dt / self.FADE_SEC)

            for emb in self._embers:
                emb[1] -= emb[3] * dt
                emb[4] += 1.8 * dt
                emb[0] += math.sin(emb[4]) * 0.00035
                if emb[1] < -0.02:
                    emb[1] = 1.02
                    emb[0] = (emb[0] + 0.37) % 1.0

        self.update()

    def _layout_children(self) -> None:
        w, h = self.width(), self.height()
        self._panel.setGeometry(0, 0, min(400, max(320, w)), h)
        foot_left = min(400, w - 200)
        self._foot.setGeometry(foot_left, max(0, h - 26 - 68), max(160, w - foot_left - 32), 68)
        self.window_controls.setVisible(not self.owner.native_frame)
        self.window_controls.move(max(0, w - self.window_controls.width()), 0)
        self.window_controls.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._layout_children()
        if self._last_bg_pix is not None:
            self._resizing = True
            self._resize_timer.start(150)

    def _on_resize_settled(self) -> None:
        self._resizing = False
        self._mask_cache = None
        self._mask_key = None
        self.update()

    def apply_theme(self) -> None:
        t = self.owner.theme
        self._bg_cache.clear()
        self._last_bg_pix = None
        self._mask_cache = None
        self._mask_key = None
        self._ember_sprite = None
        self._ember_sprite_key = None
        self._logo.invalidate()
        sf = font("body", 13)
        sf.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 140)
        self._logo_sub.setFont(sf)
        self._logo_sub.setStyleSheet(f"color:{t.roles['sub']}; background:transparent;")

        lf = font("body", 12)
        lf.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 110)
        self._lib_hdr.setFont(lf)
        self._lib_hdr.setStyleSheet(f"color:{t.roles['faint']}; background:transparent;")

        self._lib_card.apply_theme()
        self._other_btn.update()
        self.enter_button.update()
        self._now_title.setFont(font("body", 20, True))
        self._now_title.setStyleSheet(f"color:{t.roles['ink']}; background:transparent;")
        self._now_sub.setFont(font("body", 12))
        self._now_sub.setStyleSheet(f"color:{t.roles['sub']}; background:transparent;")
        self._swap_btn.update()
        self._settings_btn.update()
        self.update()

    def _scaled_cover(self, path: str, img: QImage, target_w: int, target_h: int, dpr: float) -> QPixmap:
        key = (path, target_w, target_h)
        if key in self._bg_cache:
            self._bg_cache.move_to_end(key)
            pix = self._bg_cache[key]
            self._last_bg_path = path
            self._last_bg_pix = pix
            return pix
        scaled_img = img.scaled(
            max(1, target_w),
            max(1, target_h),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        if not scaled_img.hasAlphaChannel():
            scaled_img = scaled_img.convertToFormat(QImage.Format.Format_RGB32)
        scaled = QPixmap.fromImage(scaled_img)
        scaled.setDevicePixelRatio(dpr)
        self._bg_cache[key] = scaled
        self._bg_cache.move_to_end(key)
        while len(self._bg_cache) > 6:
            self._bg_cache.popitem(last=False)
        self._last_bg_path = path
        self._last_bg_pix = scaled
        return scaled

    def _get_mask_pixmap(
        self, t, w: int, h: int, dpr: float, *, dynamic: bool = False, panel_w: int = 400
    ) -> QPixmap:
        key = (t.name, w, h, round(dpr, 2), dynamic, panel_w if dynamic else 0)
        if self._mask_cache is not None and self._mask_key == key:
            return self._mask_cache
        if (
            self._resizing
            and self._mask_cache is not None
            and self._mask_key
            and self._mask_key[0] == t.name
            and self._mask_key[4] == dynamic
        ):
            return self._mask_cache
        pix = QPixmap(max(1, int(round(w * dpr))), max(1, int(round(h * dpr))))
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.GlobalColor.transparent)
        mp = QPainter(pix)
        frame_c = t.color("frame")
        if dynamic:
            pw = float(max(1, panel_w))
            end_x = pw + 200.0
            l0 = QColor(frame_c); l0.setAlpha(int(255 * 0.92))
            l1 = QColor(frame_c); l1.setAlpha(int(255 * 0.80))
            l2 = QColor(frame_c); l2.setAlpha(0)
            left_grad = QLinearGradient(0, 0, end_x, 0)
            left_grad.setColorAt(0.0, l0)
            left_grad.setColorAt(min(1.0, pw / end_x), l1)
            left_grad.setColorAt(1.0, l2)
            mp.fillRect(QRectF(0, 0, min(float(w), end_x), h), QBrush(left_grad))
        else:
            l0 = QColor(frame_c); l0.setAlpha(int(255 * 0.92))
            l1 = QColor(frame_c); l1.setAlpha(int(255 * 0.72))
            l2 = QColor(frame_c); l2.setAlpha(0)
            left_grad = QLinearGradient(0, 0, w * 0.52, 0)
            left_grad.setColorAt(0.0, l0)
            left_grad.setColorAt(0.50, l1)
            left_grad.setColorAt(1.0, l2)
            mp.fillRect(QRectF(0, 0, w * 0.52, h), QBrush(left_grad))

        b0 = QColor(frame_c); b0.setAlpha(0)
        b1 = QColor(frame_c); b1.setAlpha(int(255 * 0.80))
        bot_grad = QLinearGradient(0, h * 0.70, 0, h)
        bot_grad.setColorAt(0.0, b0)
        bot_grad.setColorAt(1.0, b1)
        mp.fillRect(QRectF(0, h * 0.70, w, h * 0.30), QBrush(bot_grad))
        mp.end()
        self._mask_cache = pix
        self._mask_key = key
        return pix

    def _get_ember_sprite(self, t, dpr: float) -> QPixmap:
        key = (t.name, round(dpr, 2))
        if self._ember_sprite is not None and self._ember_sprite_key == key:
            return self._ember_sprite
        size_l = 24
        pix = QPixmap(max(1, int(round(size_l * dpr))), max(1, int(round(size_l * dpr))))
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.GlobalColor.transparent)
        ep = QPainter(pix)
        ep.setRenderHint(QPainter.RenderHint.Antialiasing)
        ember_base = t.color("beni").lighter(135)
        c_in = QColor(ember_base); c_in.setAlpha(255)
        c_out = QColor(ember_base); c_out.setAlpha(0)
        rg = QRadialGradient(size_l / 2.0, size_l / 2.0, size_l / 2.0)
        rg.setColorAt(0.0, c_in)
        rg.setColorAt(1.0, c_out)
        ep.setPen(Qt.PenStyle.NoPen)
        ep.setBrush(QBrush(rg))
        ep.drawEllipse(QRectF(0, 0, size_l, size_l))
        ep.end()
        self._ember_sprite = pix
        self._ember_sprite_key = key
        return pix

    def _paint_motion_layer(
        self,
        p: QPainter,
        w: int,
        h: int,
        dpr: float,
        frame_c: QColor,
        panel_w: int,
        asset: MotionAsset,
        layer: MotionLayer | None,
        video_alpha: float,
        cover_size: tuple[int, int] | None,
        opacity: float,
    ) -> None:
        if opacity <= 0.0:
            return
        title_frame = (
            title_in_frame(asset.place, asset.title, cover_size[0], cover_size[1])
            if cover_size is not None
            else None
        )
        vx, vy, vw, vh = fit_video_rect(
            w,
            h,
            mode="fill",
            focus=asset.focus,
            title=title_frame,
            safe_left=float(panel_w) + 32.0,
        )
        vrect = QRectF(vx, vy, vw, vh)
        poster_img = self._loader.get_cached(asset.poster)
        exposed_left = vx > 0.5
        exposed_right = vx + vw < w - 0.5
        exposed_top = vy > 0.5
        exposed_bottom = vy + vh < h - 0.5

        if (exposed_left or exposed_right or exposed_top or exposed_bottom) and poster_img is not None and not poster_img.isNull():
            blur_key = (f"blur:{asset.poster}", int(round(w * dpr)), int(round(h * dpr)))
            blur = self._bg_cache.get(blur_key)
            if blur is None:
                blur = make_blurred_pixmap(QPixmap.fromImage(poster_img), max(1, w), max(1, h), 48, 30)
                self._bg_cache[blur_key] = blur
                self._bg_cache.move_to_end(blur_key)
                while len(self._bg_cache) > 10:
                    self._bg_cache.popitem(last=False)
            if not blur.isNull():
                p.save()
                p.setOpacity(opacity * 0.45)
                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                p.drawPixmap(QRectF(0, 0, w, h), blur, QRectF(blur.rect()))
                p.restore()

        p.save()
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        has_poster = poster_img is not None and not poster_img.isNull()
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

        if exposed_left or exposed_right or exposed_top or exposed_bottom:
            p.setClipRect(vrect)
            p.setOpacity(opacity)
            c_solid = QColor(frame_c)
            c_solid.setAlpha(255)
            c_clear = QColor(frame_c)
            c_clear.setAlpha(0)
            if exposed_left:
                grad = QLinearGradient(vx, 0, vx + 80.0, 0)
                grad.setColorAt(0.0, c_solid)
                grad.setColorAt(1.0, c_clear)
                p.fillRect(QRectF(vx, vy, min(80.0, vw), vh), QBrush(grad))
            if exposed_right:
                rx = vx + vw
                grad = QLinearGradient(rx, 0, rx - 80.0, 0)
                grad.setColorAt(0.0, c_solid)
                grad.setColorAt(1.0, c_clear)
                p.fillRect(QRectF(max(vx, rx - 80.0), vy, min(80.0, vw), vh), QBrush(grad))
            if exposed_top:
                grad = QLinearGradient(0, vy, 0, vy + 80.0)
                grad.setColorAt(0.0, c_solid)
                grad.setColorAt(1.0, c_clear)
                p.fillRect(QRectF(vx, vy, vw, min(80.0, vh)), QBrush(grad))
            if exposed_bottom:
                by = vy + vh
                grad = QLinearGradient(0, by, 0, by - 80.0)
                grad.setColorAt(0.0, c_solid)
                grad.setColorAt(1.0, c_clear)
                p.fillRect(QRectF(vx, max(vy, by - 80.0), vw, min(80.0, vh)), QBrush(grad))
        p.restore()

    def paintEvent(self, event) -> None:
        t = self.owner.theme
        p = QPainter(self)

        w, h = self.width(), self.height()
        dpr = _painter_dpr(self, p)
        frame_c = t.color("frame")
        wid = self.background_work_id

        if self.motion_state in ("poster", "video"):
            p.fillRect(self.rect(), frame_c)
            panel_w = self._panel.width() or min(400, max(320, w))
            if self._prev_asset is not None and self._crossfade_alpha < 1.0:
                self._paint_motion_layer(
                    p, w, h, dpr, frame_c, panel_w,
                    self._prev_asset, self._prev_layer, self._prev_video_alpha,
                    self._prev_cover_size, 1.0 - self._crossfade_alpha,
                )
                if self.motion_asset is not None:
                    self._paint_motion_layer(
                        p, w, h, dpr, frame_c, panel_w,
                        self.motion_asset, self._motion_layer, self._motion_video_alpha,
                        self._cover_sizes.get(wid) if wid is not None else None,
                        self._crossfade_alpha,
                    )
            elif self.motion_asset is not None:
                self._paint_motion_layer(
                    p, w, h, dpr, frame_c, panel_w,
                    self.motion_asset, self._motion_layer, self._motion_video_alpha,
                    self._cover_sizes.get(wid) if wid is not None else None,
                    1.0,
                )

            mask = self._get_mask_pixmap(t, w, h, dpr, dynamic=True, panel_w=panel_w)
            if mask.width() == int(round(w * dpr)) and mask.height() == int(round(h * dpr)):
                left_w = min(w, math.ceil(panel_w + 200.0) + 1)
                bot_y = max(0, math.floor(h * 0.70))
                m_dpr = mask.devicePixelRatio()
                p.drawPixmap(QRectF(0, 0, left_w, h), mask, QRectF(0, 0, left_w * m_dpr, h * m_dpr))
                if left_w < w and bot_y < h:
                    p.drawPixmap(
                        QRectF(left_w, bot_y, w - left_w, h - bot_y),
                        mask,
                        QRectF(left_w * m_dpr, bot_y * m_dpr, (w - left_w) * m_dpr, (h - bot_y) * m_dpr),
                    )
            else:
                p.drawPixmap(self.rect(), mask, mask.rect())
            return

        # 1. Background cover image (fading in over 600ms once loaded).
        detail = self.owner.library_page.details.get(wid) if wid is not None else None
        path = detail.cover_path if detail is not None else None
        img = self._loader.get_cached(path)
        has_img = img is not None and not img.isNull() and self._fade_alpha > 0.0
        ratio_wh = (img.width() / max(1, img.height())) if has_img else 0.0
        if not (has_img and ratio_wh >= 1.3 and self._fade_alpha >= 0.999):
            p.fillRect(self.rect(), frame_c)

        if has_img:
            p.save()
            opaque_cover = self._fade_alpha >= 0.999 and ratio_wh >= 1.3 and not img.hasAlphaChannel()
            if opaque_cover:
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            elif self._fade_alpha < 0.999:
                p.setOpacity(self._fade_alpha)
            ease = 0.5 - 0.5 * math.cos(math.pi * (self._kb_phase / self.KB_HALF_CYCLE_SEC))
            if ratio_wh >= 1.3:
                # Landscape: full-bleed cover cached at 1.0x window size; Ken Burns via QTransform.
                kb_scale = 1.04 + 0.10 * ease
                cover_scale = max(w / img.width(), h / img.height())
                base_w = img.width() * cover_scale
                base_h = img.height() * cover_scale
                if self._resizing and self._last_bg_path == path and self._last_bg_pix is not None:
                    pix = self._last_bg_pix
                else:
                    pix = self._scaled_cover(path, img, int(round(base_w * dpr)), int(round(base_h * dpr)), dpr)
                dx = -0.025 * w * ease
                dy = -0.015 * h * ease
                if dpr < 1.5:
                    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                tr = QTransform()
                tr.translate(w / 2.0 + dx, h / 2.0 + dy)
                tr.scale(kb_scale, kb_scale)
                p.setTransform(tr, combine=True)
                p.drawPixmap(QRectF(-base_w / 2.0, -base_h / 2.0, base_w, base_h), pix, QRectF(pix.rect()))
            else:
                # Portrait fallback: blurred full-bleed backdrop + sharp right-60% artwork.
                blur_key = (f"blur:{path}", int(round(w * dpr)), int(round(h * dpr)))
                blur = self._bg_cache.get(blur_key)
                if blur is None:
                    blur = make_blurred_pixmap(QPixmap.fromImage(img), max(1, w), max(1, h), 48, 30)
                    self._bg_cache[blur_key] = blur
                if not blur.isNull():
                    p.save()
                    p.setOpacity(self._fade_alpha * 0.45)
                    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                    p.drawPixmap(QRectF(0, 0, w, h), blur, QRectF(blur.rect()))
                    p.restore()
                avail = QRectF(w * 0.40, 48.0, w * 0.60 - 48.0, h - 136.0)
                fit = min(avail.width() / img.width(), avail.height() / img.height())
                art_w, art_h = img.width() * fit, img.height() * fit
                art_rect = QRectF(avail.right() - art_w, avail.top() + (avail.height() - art_h) / 2.0, art_w, art_h)
                p.save()
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                rounded(p, art_rect.adjusted(-4, -4, 4, 8), QColor(0, 0, 0, 80), 12)
                p.restore()
                pix = self._scaled_cover(path, img, int(round(art_w * dpr)), int(round(art_h * dpr)), dpr)
                clip = QPainterPath()
                clip.addRoundedRect(art_rect, 10, 10)
                p.setClipPath(clip)
                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                p.drawPixmap(art_rect, pix, QRectF(pix.rect()))
            p.restore()

        # 2. Cached directional frame shade masks (left 92%->0% at 52%, bottom 80%->0% at 30%).
        mask = self._get_mask_pixmap(t, w, h, dpr)
        if mask.width() == int(round(w * dpr)) and mask.height() == int(round(h * dpr)):
            # Draw only the left and bottom-right bands; skip the 100%-transparent top-right area.
            left_w = min(w, math.ceil(w * 0.52) + 1)
            bot_y = max(0, math.floor(h * 0.70))
            m_dpr = mask.devicePixelRatio()
            p.drawPixmap(
                QRectF(0, 0, left_w, h),
                mask,
                QRectF(0, 0, left_w * m_dpr, h * m_dpr),
            )
            if left_w < w and bot_y < h:
                p.drawPixmap(
                    QRectF(left_w, bot_y, w - left_w, h - bot_y),
                    mask,
                    QRectF(left_w * m_dpr, bot_y * m_dpr, (w - left_w) * m_dpr, (h - bot_y) * m_dpr),
                )
        else:
            p.drawPixmap(self.rect(), mask, mask.rect())

        # 3. Floating glowing embers rendered from cached radial sprite.
        sprite = self._get_ember_sprite(t, dpr)
        s_rect = QRectF(sprite.rect())
        p.save()
        for ex, ey, er, _, _, ea in self._embers:
            px, py = ex * w, ey * h
            rad = er * 4.0
            p.setOpacity(ea)
            p.drawPixmap(QRectF(px - rad, py - rad, rad * 2.0, rad * 2.0), sprite, s_rect)
        p.restore()

    def cleanup(self) -> None:
        self._closed = True
        self._cancel_size_jobs()
        self._release_all_motion()
        self.embers_timer.stop()
        self._resize_timer.stop()
        for job in list(self._size_jobs):
            job.wait(1500)
        self._loader.shutdown()
