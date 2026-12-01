from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import html as html_mod
import re
import time
from PySide6.QtCore import Qt, QSize, QRectF, QRect, QPointF, QAbstractListModel, QModelIndex, QTimer, QEvent
from PySide6.QtGui import (QPainter, QPen, QLinearGradient, QRadialGradient, QBrush, QPixmap, QImage, QPainterPath,
                           QPolygonF, QShortcut, QKeySequence, QFontMetrics, QColor, QIcon)
from PySide6 import QtWidgets
from PySide6.QtWidgets import (QApplication, QWidget, QLayout, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit,
    QComboBox, QListView, QMenu, QMessageBox, QFormLayout, QTextEdit,
    QCheckBox, QFileDialog, QPlainTextEdit, QFrame, QSizePolicy, QPushButton, QAbstractButton, QStackedWidget)

from galpanel2.core import archives, motion_files, repository as repo, play, meta, binding, records, routes, shelf, storage, recommend, translation
from galpanel2.core.domain import WriteConflict, DuplicateName
from .theme import asset, font
from .mascot import MascotSprite
from .widgets import Paper, Button, rounded
from .metawidgets import MetaButton, MetaPopover, RoundedPanel, MetaChip, FlowLayout, TokenInput, clear_layout
from .discover_widgets import DetailDiscoverSection
from .route_widgets import DetailRouteSection


def local_played_date(pt):
    if pt.last_played_source == "session" and pt.last_played_at:
        return datetime.fromisoformat(pt.last_played_at.replace("Z", "+00:00")).astimezone().date().isoformat()
    return pt.last_played_at or "—"


def _last_played_instant(pt):
    try:
        played = datetime.fromisoformat(pt.last_played_at.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    # Legacy dates have no time or offset and represent local midnight.
    return played.astimezone(timezone.utc)


def recent(added_at):
    try:
        age = (datetime.now(timezone.utc).date() - datetime.fromisoformat(added_at.replace("Z", "+00:00")).date()).days
        return 0 <= age <= 14
    except (ValueError, TypeError):
        return False


FILTERS = ("全部", "最近", "待整理", "不可访问", "隐藏")
SEGMENTS = ("全部", "未绑定", "最近玩")
STATE_CHIPS = (("不可访问", "不可访问"), ("待整理", "待整理"),
               ("最近加入", "最近"), ("隐藏", "隐藏"))


def matches_filter(w, name, metas=None, links=None):
    """Legacy filters plus the two new segments (old call signatures are intact)."""
    if name == "压缩包":
        return not w.hidden and is_packed_only(w)
    if is_packed_only(w):
        return False
    if name == "隐藏":
        return w.hidden
    if w.hidden:
        return False
    if name == "未绑定":
        return not (links.get(w.id) if links is not None else {})
    if name == "最近玩":
        return False
    pending = not w.has_cover or (not metas.get(w.id, meta.WorkMeta(w.id, (), ())).brand_ids if metas is not None else not w.developer)
    return {"全部": True, "最近": recent(w.added_at), "待整理": pending,
            "不可访问": w.availability == "missing"}[name]


def filter_counts(works, metas=None):
    return {name: sum(matches_filter(w, name, metas) for w in works) for name in FILTERS}


def _played_recently(pt, today=None):
    """The last session/legacy date converted to a local date, within 30 days."""
    raw = local_played_date(pt) if pt else "—"
    if not raw or raw == "—":
        return False
    try:
        played = date.fromisoformat(raw[:10])
    except (TypeError, ValueError):
        return False
    today = today or date.today()
    return 0 <= (today - played).days <= 30


def segment_counts(works, links=None, playtimes=None):
    links = links or {}
    playtimes = playtimes or {}
    visible = [w for w in works if not w.hidden and not is_packed_only(w)]
    return {"全部": len(visible),
            "未绑定": sum(not links.get(w.id) for w in visible),
            "最近玩": sum(_played_recently(playtimes.get(w.id)) for w in visible)}


def load_projection(lib, cancel=None):
    from galpanel2.core.domain import check_cancel
    works = repo.list_works(lib, include_hidden=True)
    details, images = {}, {}
    for w in works:
        check_cancel(cancel)
        detail = repo.get_work(lib, w.id)
        details[w.id] = detail
        if detail.cover_path:
            image = QImage(detail.cover_path)
            if not image.isNull():
                images[w.id] = image.scaled(460, 670, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    sources = repo.list_sources(lib)
    playtimes = play.list_playtimes(lib)
    metas = meta.list_work_meta(lib)
    brands = meta.list_brands(lib)
    tags = meta.list_tags(lib)
    tag_groups = meta.list_tag_groups(lib)
    dev_texts = meta.developer_texts(lib)
    titles = binding.list_titles(lib)
    links = binding.list_links(lib)
    infos = {w.id: binding.get_info(lib, w.id) for w in works}
    shelves = shelf.list_shelf(lib)
    if not lib.readonly:
        motion_files.restore_removed(lib.path, {d.uuid: wid for wid, d in details.items()})
    discover_snap = recommend.load_discover_snapshot(lib)
    routes_map = routes.list_routes(lib)
    copy_storage = storage.list_storage(lib)
    copy_translations = translation.list_copy_translations(lib)
    locations = storage.work_locations(lib)
    rec_index = recommend.build_rec_index(works, metas, brands, tags, infos, links, discover_snap)
    copy_archives = {r.copy_id: r for r in archives.list_archives(lib)}
    return (works, details, images, sources, playtimes,
            metas, brands, tags, tag_groups,
            dev_texts, titles, links,
            infos, shelves,
            discover_snap, routes_map,
            copy_storage, copy_translations, locations,
            rec_index, copy_archives)


def draw_image(p, rect, pix, radius=8):
    if pix.isNull():
        return
    p.save()
    clip = QPainterPath()
    clip.addRoundedRect(rect, radius, radius)
    p.setClipPath(clip)
    ratio = max(rect.width() / pix.width(), rect.height() / pix.height())
    w, h = pix.width() * ratio, pix.height() * ratio
    p.drawPixmap(QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h), pix, QRectF(pix.rect()))
    p.restore()


def poster_mode(width: int, height: int) -> str:
    """Vertical-ish art fills the poster; everything else is letterboxed."""
    if width <= 0 or height <= 0:
        return "contain"
    ratio = width / height
    return "cover" if 0.55 <= ratio <= 0.85 else "contain"


def location_tag(location: str) -> str | None:
    """The cold/deleted chip drawn before the ordinary file tag."""
    if location in ("冷藏", "已删除"):
        return location
    return None


def _drive_letter(path: str) -> str | None:
    match = re.match(r"^([A-Za-z]):", str(path or ""))
    return match.group(1).upper() if match else None


def source_short_name(source) -> str:
    """A label, or the drive letter / last path segment for an unlabelled source."""
    label = (getattr(source, "label", "") or "").strip()
    if label:
        return label
    path = getattr(source, "path", "") or ""
    letter = _drive_letter(path)
    if letter:
        return letter
    parts = [part for part in re.split(r"[\\/]", path) if part]
    return parts[-1] if parts else path


def source_path_tail(path: str, levels: int = 2) -> str:
    parts = [part for part in re.split(r"[\\/]", str(path or "")) if part]
    if not parts:
        return str(path or "")
    if re.match(r"^[A-Za-z]:$", parts[0]):
        parts = parts[1:]
    return "\\".join(parts[-levels:]) if parts else str(path)


def source_display_name(source) -> str:
    """Label when set, otherwise the full folder path (details page)."""
    label = (getattr(source, "label", "") or "").strip()
    return label or getattr(source, "path", "") or ""


def folder_key(source_id: int) -> str:
    return f"folder:{int(source_id)}"


def folder_badge_text(copies, sources, storage_map=None) -> str | None:
    """The top-right folder chip: D, G, or D+G for a work spread over drives."""
    storage_map = storage_map or {}
    names = []
    for copy in copies:
        stored = storage_map.get(getattr(copy, "id", None))
        if stored is not None and stored.location != "常用":
            continue
        # Drive letter first (the user wants to see which disk); a label only
        # stands in for paths without one (UNC shares etc.).
        name = _drive_letter(getattr(copy, "path", ""))
        source = sources.get(getattr(copy, "source_id", None))
        if not name and source is not None:
            name = source_short_name(source)
        if not name:
            parts = [part for part in re.split(r"[\\/]", str(getattr(copy, "path", ""))) if part]
            name = parts[-1] if parts else "?"
        if name and name not in names:
            names.append(name)
    return "+".join(names) if names else None


WORK_CHECK_INTERVAL = 60


def poster_is_gray(work) -> bool:
    """A card is grey only when every registered copy is gone."""
    return work.availability == "missing"


def is_packed_only(work) -> bool:
    """Only archives, no unpacked folder: a zip kept beside its extracted
    folder does not make the work "未解压"."""
    return "archive" in work.kinds and "folder" not in work.kinds


def file_tag(work) -> str:
    """The small dark chip at a card's bottom-left.

    A deleted work must say so before the archive hint: if a zip itself was
    removed it is still "gone", not merely "not unpacked".
    """
    if work.availability == "missing":
        return "已失效"
    if work.availability == "partial":
        return "部分失效"
    if is_packed_only(work):
        return "未解压"
    if work.hidden:
        return "已隐藏"
    return ""


def ambient_color(image: QImage):
    """Average colour of an image (shrink to 1x1); None for an empty image."""
    if image is None or image.isNull():
        return None
    tiny = image.scaled(1, 1, Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)
    if tiny.isNull():
        return None
    return QColor(tiny.pixelColor(0, 0))


def make_blurred_pixmap(pix: QPixmap, target_w: int, target_h: int, down_w: int = 30, down_h: int = 44) -> QPixmap:
    """Fast two-pass downscale/upscale Gaussian-like blur cached on CoverCache."""
    if pix is None or pix.isNull() or target_w <= 0 or target_h <= 0:
        return QPixmap()
    small = pix.scaled(max(1, down_w), max(1, down_h),
                       Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                       Qt.TransformationMode.SmoothTransformation)
    out = QPixmap(target_w, target_h)
    out.fill(Qt.GlobalColor.black)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    ratio = max(target_w / max(1, small.width()), target_h / max(1, small.height()))
    w, h = small.width() * ratio, small.height() * ratio
    p.drawPixmap(QRectF((target_w - w) / 2, (target_h - h) / 2, w, h), small, QRectF(small.rect()))
    p.end()
    return out


def draw_poster(p, rect, pix, radius=10, blurred=None, aspect_mode="portrait"):
    """Draw a cover using cover-fill or blurred-mat + vignette framing."""
    if pix.isNull():
        return
    p.save()
    clip = QPainterPath()
    clip.addRoundedRect(rect, radius, radius)
    p.setClipPath(clip)
    if aspect_mode == "wide":
        use_cover = (pix.width() / max(1, pix.height())) >= 1.2
    else:
        use_cover = poster_mode(pix.width(), pix.height()) == "cover"
    if use_cover:
        ratio = max(rect.width() / pix.width(), rect.height() / pix.height())
        w, h = pix.width() * ratio, pix.height() * ratio
        p.drawPixmap(QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h), pix, QRectF(pix.rect()))
    else:
        bg = blurred if (blurred is not None and not blurred.isNull()) else make_blurred_pixmap(
            pix, max(1, int(rect.width())), max(1, int(rect.height())), 28, 42)
        if not bg.isNull():
            ratio = max(rect.width() / bg.width(), rect.height() / bg.height())
            bw, bh = bg.width() * ratio, bg.height() * ratio
            p.drawPixmap(QRectF(rect.center().x() - bw / 2, rect.center().y() - bh / 2, bw, bh), bg, QRectF(bg.rect()))
        vig = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        vig.setColorAt(0.0, QColor(10, 9, 14, 155))
        vig.setColorAt(0.32, QColor(10, 9, 14, 62))
        vig.setColorAt(0.68, QColor(10, 9, 14, 62))
        vig.setColorAt(1.0, QColor(10, 9, 14, 175))
        p.fillRect(QRectF(rect), QBrush(vig))
        inner = rect.adjusted(3, 3, -3, -3)
        scaled = pix.scaled(max(1, int(inner.width())), max(1, int(inner.height())),
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation)
        fg_rect = QRectF(rect.center().x() - scaled.width() / 2, rect.center().y() - scaled.height() / 2,
                         scaled.width(), scaled.height())
        fg_clip = QPainterPath()
        fg_clip.addRoundedRect(fg_rect, 5, 5)
        p.save()
        p.setClipPath(fg_clip)
        p.drawPixmap(fg_rect, scaled, QRectF(scaled.rect()))
        p.restore()
        p.setPen(QPen(QColor(255, 255, 255, 42), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(fg_rect.adjusted(0.5, 0.5, -0.5, -0.5), 5, 5)
    p.restore()


class WorkModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.works = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.works)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        w = self.works[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return w.title
        if role == Qt.ItemDataRole.UserRole:
            return w
        if role == Qt.ItemDataRole.ToolTipRole:
            return w.title + "\n" + w.developer

    def reset(self, works):
        self.beginResetModel()
        self.works = works
        self.endResetModel()


class CoverCache:
    def __init__(self):
        self.images = {}
        self.gray = {}
        self.blurred_card = {}
        self.blurred_hero = {}

    def load(self, works, images):
        # One entry per work (older performance tests count this dict). A null
        # pixmap means "no cover"; cards draw a typographic placeholder instead.
        self.images = {w.id: (QPixmap.fromImage(images[w.id]) if w.id in images and not images[w.id].isNull()
                             else QPixmap()) for w in works}
        self.gray = {}
        self.blurred_card = {}
        self.blurred_hero = {}

    def has_cover(self, wid):
        pix = self.images.get(wid)
        return pix is not None and not pix.isNull()

    def get(self, wid, gray=False):
        """Always a usable QPixmap: other pages (scan/compare) still show jackets.

        Card/detail widgets ask `has_cover()` first and draw the placeholder
        themselves when it is False.
        """
        pix = self.images.get(wid)
        if pix is None or pix.isNull():
            pix = asset(f"jacket/jacket-{wid % 8 + 1:02d}.jpg")
        if gray:
            if wid not in self.gray:
                self.gray[wid] = QPixmap.fromImage(pix.toImage().convertToFormat(QImage.Format.Format_Grayscale8))
            return self.gray[wid]
        return pix

    def get_blurred_card(self, wid, gray=False):
        key = (wid, bool(gray))
        if key not in self.blurred_card:
            self.blurred_card[key] = make_blurred_pixmap(self.get(wid, gray), 160, 240, 28, 42)
        return self.blurred_card[key]

    def get_blurred_hero(self, wid):
        if wid not in self.blurred_hero:
            self.blurred_hero[wid] = make_blurred_pixmap(self.get(wid), 480, 220, 48, 22)
        return self.blurred_hero[wid]


class GhostButton(QAbstractButton):
    """Transparent, quiet text button used in the filter line and detail."""
    def __init__(self, owner, text, callback=None, parent=None, name=None, arrow=False):
        super().__init__(parent)
        self.owner = owner
        self.arrow = arrow
        self.highlight = False
        self.setText(text)
        self.setObjectName(name or "")
        self.highlight = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if callback:
            self.clicked.connect(callback)
        self._resize()

    def setText(self, text):
        super().setText(text)
        if hasattr(self, "owner"):
            self._resize()

    def _resize(self):
        if hasattr(self, "arrow"):
            w = QFontMetrics(font("body", 12.5)).horizontalAdvance(self.text()) + 26 + (12 if self.arrow else 0)
            self.setFixedSize(w, 30)

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(1 if self.isEnabled() else .4)
        if self.highlight or self.underMouse():
            bg = t.color("usube" if self.highlight else "wall")
            rounded(p, QRectF(self.rect()), bg, 8)
        color = t.color("beni" if self.highlight else "sub")
        p.setPen(color)
        p.setFont(font("body", 12.5, self.highlight))
        text_rect = QRectF(self.rect()).adjusted(10, 0, -(20 if self.arrow else 10), 0)
        p.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())
        if self.arrow:
            p.setPen(QPen(t.color("faint"), 1.5))
            x, y = self.width() - 15, self.height() / 2 - 2
            p.drawLine(QPointF(x - 3, y), QPointF(x, y + 3))
            p.drawLine(QPointF(x, y + 3), QPointF(x + 3, y))


class DetailMoreButton(Button):
    """Button whose dropdown chevron is painted (the ▾ glyph shows as a box on Windows)."""

    def paintEvent(self, event):
        super().paintEvent(event)
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = t.color("ink" if self.underMouse() and self.isEnabled() else "sub")
        p.setPen(QPen(color, 1.5))
        x, y = self.width() - 20, self.height() / 2 - 2
        p.drawLine(QPointF(x - 4, y), QPointF(x, y + 4))
        p.drawLine(QPointF(x, y + 4), QPointF(x + 4, y))
        p.end()


class SegmentButton(QAbstractButton):
    def __init__(self, owner, label, accessible, callback, name):
        super().__init__()
        self.owner = owner
        self.setObjectName(name)
        self.setAccessibleName(accessible)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(callback)
        self.label = label
        self.count = 0
        self._resize()

    def set_label(self, text):
        self.label = text
        self.setText(text)
        self._resize()

    def _resize(self):
        self.setFixedHeight(28)
        self.setMinimumWidth(QFontMetrics(font("body", 12.5)).horizontalAdvance(self.text()) + 28)

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.isChecked():
            rounded(p, QRectF(self.rect()), t.color("card"), 7, t.color("line"))
        p.setFont(font("body", 12.5, self.isChecked()))
        label = self.text() or ""
        digits = len(label) - len(label.rstrip("0123456789"))
        name, number = (label[:-digits].rstrip(), label[-digits:]) if digits else (label, "")
        p.setPen(t.color("ink" if self.isChecked() else "sub"))
        nw = QFontMetrics(p.font()).horizontalAdvance(number) if number else 0
        left = QRectF(14, 0, max(1, self.width() - 28 - nw - 4), self.height())
        p.drawText(left, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, name)
        if number:
            p.setPen(t.color("faint"))
            p.drawText(QRectF(left.right(), 0, nw + 4, self.height()),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, number)


class SegmentBar(QFrame):
    def __init__(self, owner, page):
        super().__init__()
        self.owner = owner
        self.setObjectName("segmentBar")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(2)
        self.buttons = {}
        for name, obj, accessible in (("全部", "segAll", "全部"), ("未绑定", "segUnbound", "未绑定"),
                                     ("最近玩", "segRecent", "最近玩")):
            b = SegmentButton(owner, name, accessible, lambda checked=False, n=name: page.set_filter(n), obj)
            self.buttons[name] = b
            lay.addWidget(b)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()), self.owner.theme.color("chip"), 9)


class CoverDelegate(QtWidgets.QStyledItemDelegate):
    PAD = 8
    GAP_X, GAP_Y = 18, 16
    MIN_W, MAX_W = 176, 240
    WIDE_MIN_W, WIDE_MAX_W = 248, 320

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.card_width = 180
        self.hover_row = -1
        self.aspect_mode = "portrait"

    def min_w(self):
        return self.WIDE_MIN_W if self.aspect_mode == "wide" else self.MIN_W

    def max_w(self):
        return self.WIDE_MAX_W if self.aspect_mode == "wide" else self.MAX_W

    def card_height(self):
        # poster (2:3 or 16:9 of padded width) + two text lines (45) + top/bottom padding
        ratio = 9 / 16 if self.aspect_mode == "wide" else 1.5
        return int((self.card_width - 2 * self.PAD) * ratio) + 2 * self.PAD + 45

    def sizeHint(self, option, index):
        return QSize(self.card_width, self.card_height())

    def card_rect(self, item_rect):
        return QRectF(item_rect).adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)

    def _art_rect(self, item_rect):
        r = self.card_rect(item_rect)
        ratio = 9 / 16 if self.aspect_mode == "wide" else 1.5
        return QRectF(r.left(), r.top(), r.width(), r.width() * ratio)

    def _work_at(self, item_rect):
        """Resolve the work for an item rectangle passed in from outside paint()."""
        view = self.page.view
        index = view.indexAt(QRectF(item_rect).center().toPoint())
        return index.data(Qt.ItemDataRole.UserRole) if index.isValid() else None

    def is_playable(self, work) -> bool:
        owner = self.page.owner
        return (
            work is not None
            and not is_packed_only(work)
            and work.availability != "missing"
            and self.page.location_of(work.id) != "已删除"
            and self.page.writable()
            and work.id not in getattr(owner, "trackers", {})
        )

    def play_rect(self, item_rect: QRect, work=None) -> QRectF | None:
        rect = QRectF(item_rect)
        work = work if work is not None else self._work_at(rect)
        if not self.is_playable(work):
            return None
        art = self._art_rect(rect)
        size = 30.0
        find = self.find_rect(rect, work)
        if find is not None:
            return QRectF(find.right() - size, find.top() - 6.0 - size, size, size)
        return QRectF(art.right() - 8.0 - size, art.bottom() - 8.0 - size, size, size)

    def find_rect(self, item_rect: QRect, work=None) -> QRectF | None:
        """The '找资料' tag in viewport coordinates, or None.

        `work` can be supplied by paint() so that no viewport layout query is
        made while a QPainter is active (that recurses into Qt and crashes).
        """
        rect = QRectF(item_rect)
        work = work if work is not None else self._work_at(rect)
        if work is None or self.page.links.get(work.id) or not self.page.writable():
            return None
        art = self._art_rect(rect)
        return self._tag_rect(art, "找资料", right=True)

    def _tag_rect(self, art, text, right=False):
        fm = QFontMetrics(font("body", 11))
        width = fm.horizontalAdvance(text) + 16
        height = fm.height() + 2
        x = art.right() - 8 - width if right else art.left() + 8
        return QRectF(x, art.bottom() - 8 - height, width, height)

    def paint(self, p, option, index):
        w = index.data(Qt.ItemDataRole.UserRole)
        if w is None:
            return
        t = self.page.owner.theme
        selected = index in self.page.view.selectionModel().selectedIndexes()
        multi = len(self.page.view.selectionModel().selectedIndexes()) > 1
        hovered = self.hover_row == index.row()
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        card = self.card_rect(option.rect)
        art = self._art_rect(option.rect)
        if selected:
            p.setPen(QPen(t.color("beni"), 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(art.adjusted(-3, -3, 3, 3), 10, 10)
            p.setPen(QPen(t.color("paper"), 2))
            p.drawRoundedRect(art.adjusted(-1, -1, 1, 1), 9, 9)
        elif hovered:
            p.setPen(QPen(t.color("beni", 60), 5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(art.adjusted(-1.5, -1.5, 1.5, 1.5), 11, 11)
        has_cover = self.page.cache.has_cover(w.id)
        gray = poster_is_gray(w)
        pix = self.page.cache.get(w.id, gray) if has_cover else None
        hidden = w.hidden
        if pix is not None:
            p.save()
            if hidden:
                p.setOpacity(.45)
            blurred = self.page.cache.get_blurred_card(w.id, gray)
            draw_poster(p, art, pix, 10, blurred=blurred, aspect_mode=self.aspect_mode)
            p.restore()
            p.setPen(QPen(t.color("beni" if hovered else "line"), 2 if hovered else 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(art, 10, 10)
        else:
            p.save()
            if hidden:
                p.setOpacity(.45)
            rounded(p, art, t.color("placeholder"), 10, t.color("beni" if hovered else "line"), 2 if hovered else 1)
            p.setPen(t.color("sub"))
            p.setFont(font("editorial", 15, True))
            fm = p.fontMetrics()
            words, lines, current = str(w.title), [], ""
            for char in words:
                if char == "\n" or fm.horizontalAdvance(current + char) > art.width() - 32:
                    lines.append(current)
                    current = ""
                    if len(lines) == 4:
                        break
                    if char == "\n":
                        continue
                current += char
            if len(lines) < 4 and current:
                lines.append(current)
            if len(lines) == 4 and "".join(lines) != words:
                lines[-1] = fm.elidedText(lines[-1] + "…", Qt.TextElideMode.ElideRight, int(art.width() - 32))
            box = QRectF(art.left() + 16, art.top(), art.width() - 32, art.height())
            p.drawText(box, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, "\n".join(lines))
            p.restore()
        if hovered:
            p.save()
            scrim = QPainterPath()
            scrim.addRoundedRect(art, 10, 10)
            p.setClipPath(scrim)
            p.fillRect(art, QColor(10, 9, 14, 112))
            p.restore()
        # Status badge: a rounded chip in the poster's top-left corner.
        st = self.page.status_of(w.id)
        STATUS_ROLES = {"想玩": "status_want", "在玩": "status_playing", "玩过": "status_done", "不玩了": "status_dropped"}
        if st in STATUS_ROLES:
            badge = QRectF(art.left() + 8, art.top() + 8, QFontMetrics(font("body", 11, True)).horizontalAdvance(st) + 16, 20)
            rounded(p, badge, t.color(STATUS_ROLES[st]), 10)
            p.setPen(t.color("on_accent"))
            p.setFont(font("body", 11, True))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, st)
        # Folder badge: top-right so it never covers the status chip on the left.
        folder = self.page.folder_badge(w.id)
        if folder:
            p.setFont(font("body", 10.5, True))
            fm = p.fontMetrics()
            label = fm.elidedText(folder, Qt.TextElideMode.ElideRight, 74)
            badge = QRectF(art.right() - 8 - max(26, fm.horizontalAdvance(label) + 14),
                           art.top() + 8, max(26, fm.horizontalAdvance(label) + 14), 18)
            rounded(p, badge, t.color("white" if t.name == "day" else "card", 238), 9,
                    t.color("line"))
            p.setPen(t.color("sub"))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
        # Small flat file/status tags at the bottom-left; a location tag wins
        # over the normal file tag (a deleted work must not say "不在").
        tag_text = location_tag(self.page.location_of(w.id)) or file_tag(w)
        if tag_text:
            p.setFont(font("body", 11))
            tag = self._tag_rect(art, tag_text)
            rounded(p, tag, t.color("white" if t.name == "day" else "card", 242), 6)
            p.setPen(t.color("sub"))
            p.drawText(tag, Qt.AlignmentFlag.AlignCenter, tag_text)
        find = self.find_rect(option.rect, w)
        if find is not None:
            rounded(p, find, t.color("beni") if hovered else t.color("white" if t.name == "day" else "card", 242), 6)
            p.setPen(t.color("on_accent") if hovered else t.color("beni"))
            p.setFont(font("body", 11))
            p.drawText(find, Qt.AlignmentFlag.AlignCenter, "找资料")
        if hovered:
            play = self.play_rect(option.rect, w)
            if play is not None:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(255, 255, 255, 42))
                p.drawEllipse(play.adjusted(-3, -3, 3, 3))
                grad = QLinearGradient(play.topLeft(), play.bottomLeft())
                grad.setColorAt(0, t.color("primary_top"))
                grad.setColorAt(1, t.color("primary_bottom"))
                p.setBrush(QBrush(grad))
                p.drawEllipse(play)
                cx, cy = play.center().x() + 1.0, play.center().y()
                tri = QPolygonF([QPointF(cx - 4.5, cy - 5.5), QPointF(cx - 4.5, cy + 5.5), QPointF(cx + 5.5, cy)])
                p.setBrush(t.color("on_accent"))
                p.drawPolygon(tri)
        if selected and multi:
            b = QRectF(card.right() - 18, card.top() + 4, 22, 22)
            rounded(p, b, t.color("beni"), 11, t.color("on_accent"), 1)
            p.setPen(QPen(t.color("on_accent"), 1.8))
            c = b.center()
            p.drawLine(QPointF(c.x() - 5, c.y()), QPointF(c.x() - 1, c.y() + 4))
            p.drawLine(QPointF(c.x() - 1, c.y() + 4), QPointF(c.x() + 5, c.y() - 4))
        p.setPen(t.color("ink"))
        p.setFont(font("body", 13, hovered))
        title = p.fontMetrics().elidedText(w.title, Qt.TextElideMode.ElideRight, int(card.width()))
        p.drawText(QRectF(card.left(), art.bottom() + 7, card.width(), 19), title)
        p.setPen(t.color("faint"))
        p.setFont(font("body", 11.5))
        byline = self.page.byline(w)
        if byline == "社团未整理":
            byline = "—"
        p.drawText(QRectF(card.left(), art.bottom() + 27, card.width(), 18),
                   p.fontMetrics().elidedText(byline, Qt.TextElideMode.ElideRight, int(card.width())))
        p.restore()


class ShelfView(QListView):
    """Mouse tracking + find-tag & quick-play clicks; the filter only lives on the viewport."""
    _ANY_MOD = (
        Qt.KeyboardModifier.ControlModifier
        | Qt.KeyboardModifier.ShiftModifier
        | Qt.KeyboardModifier.AltModifier
        | Qt.KeyboardModifier.MetaModifier
    )

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self._play_pressed_row = -1
        self._play_dblclick_swallow = False
        self._mod_pressed = False
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.viewport().installEventFilter(self)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_F:
            idx = self.currentIndex()
            if idx.isValid():
                w = idx.data(Qt.ItemDataRole.UserRole)
                if w is not None and self.page.writable():
                    self.page.owner.open_find(w.id)
                    return
        elif key == Qt.Key.Key_Slash:
            self.page.search.setFocus()
            self.page.search.selectAll()
            return
        elif key == Qt.Key.Key_Escape:
            if self.page.detail_open():
                self.page.close_detail()
                return
            if self.page.search.text():
                self.page.search.clear()
                return
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not self.page.detail_open():
                self.page.open_detail()
                return
        super().keyPressEvent(event)

    def eventFilter(self, obj, event):
        if obj is not self.viewport():
            return False
        delegate = self.itemDelegate()
        if event.type() == QEvent.Type.MouseMove:
            pos = event.position().toPoint()
            row = self.indexAt(pos).row() if self.indexAt(pos).isValid() else -1
            if row != delegate.hover_row:
                delegate.hover_row = row
                self.viewport().update()
            if self._play_pressed_row != -1:
                return True
        elif event.type() == QEvent.Type.Leave:
            if delegate.hover_row != -1:
                delegate.hover_row = -1
                self.viewport().update()
        elif event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self._play_pressed_row = -1
            self._play_dblclick_swallow = False
            mods = event.modifiers() | QApplication.keyboardModifiers()
            has_mods = bool(mods & self._ANY_MOD)
            self._mod_pressed = has_mods
            if has_mods:
                return False
            pos = event.position().toPoint()
            index = self.indexAt(pos)
            if index.isValid():
                rect = self.visualRect(index)
                tag = delegate.find_rect(rect)
                if tag is not None and tag.contains(QPointF(pos)):
                    w = index.data(Qt.ItemDataRole.UserRole)
                    if w is not None:
                        self.page.owner.open_find(w.id)
                        return True
                if delegate.hover_row == index.row():
                    w = index.data(Qt.ItemDataRole.UserRole)
                    play_btn = delegate.play_rect(rect, w)
                    if play_btn is not None and play_btn.contains(QPointF(pos)):
                        self._play_pressed_row = index.row()
                        return True
        elif event.type() == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
            mods = event.modifiers() | QApplication.keyboardModifiers()
            if mods & self._ANY_MOD:
                return False
            pos = event.position().toPoint()
            index = self.indexAt(pos)
            if index.isValid() and delegate.hover_row == index.row():
                w = index.data(Qt.ItemDataRole.UserRole)
                play_btn = delegate.play_rect(self.visualRect(index), w)
                if play_btn is not None and play_btn.contains(QPointF(pos)):
                    self._play_dblclick_swallow = True
                    return True
        elif event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            if self._play_dblclick_swallow:
                self._play_dblclick_swallow = False
                self._mod_pressed = False
                return True
            mods = event.modifiers() | QApplication.keyboardModifiers()
            has_mods = bool(mods & self._ANY_MOD)
            if self._play_pressed_row != -1:
                pressed_row = self._play_pressed_row
                self._play_pressed_row = -1
                self._mod_pressed = False
                if not has_mods:
                    pos = event.position().toPoint()
                    index = self.indexAt(pos)
                    if index.isValid() and index.row() == pressed_row:
                        w = index.data(Qt.ItemDataRole.UserRole)
                        play_btn = delegate.play_rect(self.visualRect(index), w)
                        if w is not None and play_btn is not None and play_btn.contains(QPointF(pos)):
                            self.page.quick_play_work(w.id)
                return True
            was_mod_pressed = self._mod_pressed
            self._mod_pressed = False
            if has_mods or was_mod_pressed:
                return False  # Ctrl / Shift / Alt / Meta click is selection only
            pos = event.position().toPoint()
            index = self.indexAt(pos)
            if index.isValid():
                rect = self.visualRect(index)
                tag = delegate.find_rect(rect)
                if tag is not None and tag.contains(QPointF(pos)):
                    return False  # the "找资料" chip was handled on press
                w = index.data(Qt.ItemDataRole.UserRole)
                if w is not None:
                    self.setCurrentIndex(index)
                    self.page.open_detail()
        return False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.page.update_grid()


STATUS_TEXT = {"ok": "可访问", "missing": "不在", "partial": "部分不在", "unknown": "未检查", "error": "检查错误"}


class Hero(QWidget):
    """A quiet, full-width cover plate; no blurred backdrop or overprinted text."""
    def __init__(self, detail):
        super().__init__(detail)
        self.detail = detail
        self.setObjectName("detailHero")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(100)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return min(380, int(width * 1.5))

    def sizeHint(self):
        return QSize(312, self.heightForWidth(312))

    def paintEvent(self, event):
        t = self.detail.owner.theme
        work = self.detail.work
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        cache = self.detail.library_page.cache
        pix = cache.get(work.id) if work and cache.has_cover(work.id) else None
        if pix is not None:
            blurred = cache.get_blurred_card(work.id)
            draw_poster(p, rect, pix, 14, blurred=blurred, aspect_mode="portrait")
            rim = QColor(255, 255, 255, 32) if t.name != "day" else t.color("line")
            p.setPen(QPen(rim, 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(rect, 14, 14)
        else:
            rounded(p, rect, t.color("placeholder"), 14, t.color("line"))
            if work:
                p.setPen(t.color("sub"))
                p.setFont(font("editorial", 15, True))
                p.drawText(rect.adjusted(16, 0, -16, 0),
                           Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, work.title)


class WrapLabel(QLabel):
    """Plain text, wrapped to at most `max_lines` lines, with an ellipsis."""
    def __init__(self, size, color, max_lines=2, bold=False, family="body", parent=None):
        super().__init__(parent)
        self.max_lines = max_lines
        self._full = ""
        self.setFont(font(family, size, bold))
        self.setStyleSheet(f"color:{color}; background:transparent")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)

    def set_full_text(self, text):
        self._full = text or ""
        self.setToolTip(self._full)
        self._elide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def _elide(self):
        text, width = self._full, max(1, self.width())
        fm = QFontMetrics(self.font())
        lines, current = [], ""
        for char in text:
            if char == "\n" or fm.horizontalAdvance(current + char) > width:
                lines.append(current)
                current = ""
                if len(lines) == self.max_lines:
                    break
                if char == "\n":
                    continue
            current += char
        if len(lines) < self.max_lines and current:
            lines.append(current)
        if len(lines) == self.max_lines and "".join(lines) != text:
            lines[-1] = fm.elidedText(lines[-1] + "…", Qt.TextElideMode.ElideRight, width)
        super().setText("\n".join(lines))


class SubtitleLabel(QLabel):
    """Subtitle line supporting clickable brand links while keeping plain-text compatibility."""
    def __init__(self, size, color, parent=None):
        super().__init__(parent)
        self._full = ""
        self.setFont(font("body", size))
        self.setStyleSheet(f"color:{color}; background:transparent")
        self.setTextFormat(Qt.TextFormat.RichText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.setOpenExternalLinks(False)
        self.setWordWrap(True)

    def set_full_text(self, text):
        self._full = text or ""
        self.setToolTip(self._full)
        super().setText(html_mod.escape(self._full))

    def set_rich_text(self, html_text, tooltip=""):
        self._full = tooltip or ""
        self.setToolTip(self._full)
        super().setText(html_text)


class TagChip(QPushButton):
    def __init__(self, owner, text, callback=None, parent=None):
        super().__init__(text, parent)
        self.owner = owner
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        chip_font = font("body", 11.5)
        self.setFont(chip_font)
        # Clear global QPushButton padding/min-height so sizeHint matches fixed height cleanly.
        self.setStyleSheet("QPushButton { padding: 0; border: 0; min-height: 0; background: transparent; }")
        fm = QFontMetrics(chip_font)
        h = max(26, fm.height() + 8)
        w = fm.horizontalAdvance(text) + 18
        self._chip_size = QSize(w, h)
        self.setFixedSize(self._chip_size)
        if callback:
            self.clicked.connect(callback)

    def sizeHint(self):
        return self._chip_size

    def minimumSizeHint(self):
        return self._chip_size

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hover = self.underMouse()
        rounded(p, QRectF(self.rect()), t.color("usube" if hover else "chip"), 6)
        p.setFont(font("body", 11.5))
        p.setPen(t.color("beni" if hover else "sub"))
        p.drawText(QRectF(self.rect()).adjusted(9, 0, -9, 0),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())


class DetailFacts(QWidget):
    """The flat tag row + a plain-text, accessible description of the panel."""
    def __init__(self, detail):
        super().__init__()
        self.detail = detail
        self._text = ""
        self.ids = []
        self.expanded = False
        self.flow = FlowLayout(self, spacing=6)
        self.flow.setContentsMargins(0, 0, 0, 0)
        sp = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        sp.setHeightForWidth(True)
        self.setSizePolicy(sp)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self.flow.heightForWidth(max(1, width))

    def sizeHint(self):
        w = self.width() if self.width() > 0 else 300
        return QSize(w, self.heightForWidth(w))

    def minimumSizeHint(self):
        w = self.width() if self.width() > 0 else 300
        return QSize(0, self.heightForWidth(w))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.updateGeometry()

    def text(self):
        return self._text

    def setText(self, text):
        self._text = text or ""
        self.setAccessibleDescription(self._text)
        self.setToolTip(self._text)

    def set_tags(self, ids):
        """Preserve the legacy 'replace tag chips' semantics."""
        self.ids = list(ids)
        self.expanded = False
        self._render()
        self.setVisible(bool(self.ids))
        self.updateGeometry()

    def _expand(self):
        self.expanded = True
        self._render()

    def _render(self):
        clear_layout(self.flow)
        page = self.detail.library_page
        if not self.ids:
            self.flow.invalidate()
            self.updateGeometry()
            return
        shown = self.ids if self.expanded else self.ids[:10]
        for i in shown:
            if i not in page.tags:
                continue
            chip = TagChip(self.detail.owner, page.tags[i].name,
                           lambda checked=False, tag_id=i: self.detail.activate_link(f"tag:{tag_id}"))
            self.flow.addWidget(chip)
            chip.show()
        rest = len(self.ids) - 10
        if rest > 0 and not self.expanded:
            more = TagChip(self.detail.owner, f"+{rest}", self._expand)
            self.flow.addWidget(more)
            more.show()
        self.flow.invalidate()
        self.updateGeometry()


class ConditionBar(QWidget):
    """One or more beni pills on a usube background; ✕ removes a condition."""
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.hide()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()).adjusted(1, 1, -1, -1), self.owner.theme.color("usube"), 13)


class ArchiveSearchHint(QAbstractButton):
    """Clickable notice shown above the wall when search matches packed-only works."""

    def __init__(self, owner, callback=None, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.setObjectName("archiveSearchHint")
        self.setFixedHeight(32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        if callback:
            self.clicked.connect(callback)
        self.hide()

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = t.color("card_elev" if self.underMouse() else "usube")
        border = t.color("beni" if self.underMouse() else "line")
        rounded(p, rect, bg, 10, border, 1)
        p.setFont(font("body", 12.5))
        p.setPen(t.color("beni"))
        p.drawText(rect.adjusted(14, 0, -76, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())
        p.setFont(font("body", 12, True))
        p.drawText(rect.adjusted(0, 0, -14, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, "查看 →")


class Pill(QAbstractButton):
    def __init__(self, owner, text, callback=None):
        super().__init__()
        self.owner = owner
        self.setText(text)
        self.setFixedHeight(26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(QFontMetrics(font("body", 12)).horizontalAdvance(text) + 20)
        if callback:
            self.clicked.connect(callback)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()), self.owner.theme.color("usube"), 13)
        p.setPen(self.owner.theme.color("beni"))
        p.setFont(font("body", 12))
        p.drawText(QRectF(self.rect()).adjusted(10, 0, -10, 0),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignCenter, self.text())


class StatusChoiceButton(QPushButton):
    """A checkable status button inside the detail page's capsule slot."""

    STATUS_ROLES = {"想玩": "status_want", "在玩": "status_playing",
                    "玩过": "status_done", "不玩了": "status_dropped"}

    def __init__(self, owner, name, parent=None):
        super().__init__(name, parent)
        self.owner = owner
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(28)
        self.setMinimumWidth(QFontMetrics(font("body", 12)).horizontalAdvance(name) + 30)

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.isChecked():
            rounded(p, QRectF(self.rect()), t.color(self.STATUS_ROLES[self.text()]), 14)
            p.setPen(t.color("on_accent"))
        else:
            p.setPen(t.color("sub"))
        p.setFont(font("body", 13, self.isChecked()))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.text())


class CapsuleSlot(QWidget):
    """The card-coloured rounded槽 that holds the four status choices."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()), self.owner.theme.color("card"), self.height() / 2)


class FrameSurface(QWidget):
    """Outer window frame canvas holding floating islands."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def paintEvent(self, event):
        QPainter(self).fillRect(self.rect(), self.owner.theme.color("frame"))


class FloatingCanvas(QWidget):
    """14px rounded floating paper card with subtle washi grain and hairline edge."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 14, 14)
        p.save()
        p.setClipPath(clip)
        p.fillRect(self.rect(), t.color("paper"))
        if t.name in ("media", "sakura"):
            p.setOpacity(0.055)
            p.fillRect(self.rect(), QBrush(asset("texture/washi-night.jpg").scaledToWidth(420)))
        else:
            p.setOpacity(0.13 if t.name == "day" else 0.18)
            p.fillRect(self.rect(), QBrush(asset(f"texture/washi-{t.name}.jpg").scaledToWidth(420)))
        p.restore()
        p.setPen(QPen(t.color("line"), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 14, 14)


class SidebarWidget(QWidget):
    """The 200px floating rounded filter rail."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        rounded(p, rect, t.color("wall"), 14, t.color("line"), 1)


def _draw_side_icon(p, kind, rect, color):
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(color, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.setBrush(Qt.BrushStyle.NoBrush)
    cx, cy = rect.center().x(), rect.center().y()
    if kind == "all":
        for dx, dy in ((-3.5, -3.5), (1, -3.5), (-3.5, 1), (1, 1)):
            p.drawRoundedRect(QRectF(cx + dx, cy + dy, 3.2, 3.2), 0.8, 0.8)
    elif kind == "jp":
        p.drawRoundedRect(QRectF(cx - 4.5, cy - 5, 9, 10), 1.5, 1.5)
        p.drawLine(QPointF(cx - 1.5, cy - 5), QPointF(cx - 1.5, cy + 5))
    elif kind == "doujin":
        p.drawLine(QPointF(cx, cy - 5), QPointF(cx, cy + 5))
        p.drawLine(QPointF(cx - 5, cy), QPointF(cx + 5, cy))
        p.drawEllipse(QRectF(cx - 2.5, cy - 2.5, 5, 5))
    elif kind == "west":
        p.drawEllipse(QRectF(cx - 5, cy - 5, 10, 10))
        p.drawLine(QPointF(cx - 5, cy), QPointF(cx + 5, cy))
        p.drawEllipse(QRectF(cx - 2.4, cy - 5, 4.8, 10))
    else:
        p.drawRoundedRect(QRectF(cx - 5, cy - 4, 10, 8.5), 1.8, 1.8)
        p.drawLine(QPointF(cx - 5, cy - 1.5), QPointF(cx + 5, cy - 1.5))
    p.restore()


class SideButton(QAbstractButton):
    """A selectable filter row in the left sidebar: icon/dot, name, mono count."""

    def __init__(self, owner, name, dot_role=None, parent=None, *, icon_kind=None, compact=False):
        super().__init__(parent)
        self.owner = owner
        self.name = name
        self.dot_role = dot_role
        self.icon_kind = icon_kind
        self.compact = compact
        self._count = 0
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(26 if compact else 30)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setText(f"{name} 0")

    def set_count(self, n):
        self._count = n
        self.setText(f"{self.name} {n}")
        self.update()

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        on = self.isChecked()
        if on:
            rounded(p, QRectF(self.rect()), t.color("usube"), 8)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(t.color("beni"))
            p.drawRoundedRect(QRectF(0, 6, 3, self.height() - 12), 1.5, 1.5)
        elif self.underMouse():
            rounded(p, QRectF(self.rect()), t.color("card"), 8)
        x = 10
        if self.icon_kind is not None:
            _draw_side_icon(p, self.icon_kind, QRectF(x, (self.height() - 14) / 2, 14, 14),
                            t.color("beni" if on else "sub"))
            x += 20
        elif self.dot_role is not None:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(t.color(self.dot_role))
            p.drawEllipse(QRectF(x + 2, self.height() / 2 - 3.5, 7, 7))
            x += 16
        name = self.name
        count = str(self._count)
        p.setFont(font("body", 11.5 if self.compact else 12.5, on))
        fm = p.fontMetrics()
        p.setPen(t.color("ink" if on else "sub"))
        max_w = max(1, self.width() - x - 34)
        p.drawText(QRectF(x, 0, min(max_w, fm.horizontalAdvance(name) + 6), self.height()),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   fm.elidedText(name, Qt.TextElideMode.ElideRight, max_w))
        p.setFont(font("mono", 11, on))
        p.setPen(t.color("beni" if on else "faint"))
        p.drawText(QRectF(self.rect()).adjusted(0, 0, -10, 0),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, count)


class StatusTileButton(QAbstractButton):
    """Compact 2x2 status metric tile in the floating sidebar."""

    def __init__(self, owner, name, dot_role, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.name = name
        self.dot_role = dot_role
        self._count = 0
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(44)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setText(f"{name} 0")

    def set_count(self, n):
        self._count = n
        self.setText(f"{self.name} {n}")
        self.update()

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        on = self.isChecked()
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = t.color("usube" if on else ("card_elev" if self.underMouse() else "card"))
        border = t.color("beni" if on else ("line_hi" if self.underMouse() else "line"))
        rounded(p, rect, bg, 9, border, 1)
        p.setFont(font("body", 11, on))
        p.setPen(t.color("ink" if on else "sub"))
        p.drawText(QRectF(9, 5, self.width() - 24, 15), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.name)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(t.color(self.dot_role))
        p.drawEllipse(QRectF(self.width() - 15, 9, 7, 7))
        p.setFont(font("mono", 14.5, True))
        p.setPen(t.color("beni" if on else "ink"))
        p.drawText(QRectF(9, 21, self.width() - 18, 19), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, str(self._count))


class LocationChip(QAbstractButton):
    """Compact horizontal pill chip for location & folder filters."""

    def __init__(self, owner, name, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.name = name
        self._count = 0
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(24)
        self.setToolTip(name)
        self.setText(f"{name} 0")
        self._sync_size()

    def set_count(self, n):
        self._count = n
        self.setText(f"{self.name} {n}")
        self.setToolTip(f"{self.name} ({n})")
        self._sync_size()
        self.update()

    def _sync_size(self):
        fm = QFontMetrics(font("body", 11))
        fmm = QFontMetrics(font("mono", 10))
        w = fm.horizontalAdvance(self.name) + fmm.horizontalAdvance(str(self._count)) + 20
        self.setFixedSize(min(180, max(44, w)), 24)
        if self.parentWidget() is not None and hasattr(self.parentWidget(), "update_height"):
            self.parentWidget().update_height()

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        on = self.isChecked()
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = t.color("seal_tint" if on else ("card_elev" if self.underMouse() else "card"))
        border = t.color("seal" if on else ("line_hi" if self.underMouse() else "line"))
        rounded(p, rect, bg, 7, border, 1)
        count = str(self._count)
        p.setFont(font("mono", 10, on))
        cw = p.fontMetrics().horizontalAdvance(count)
        p.setFont(font("body", 11, on))
        name = p.fontMetrics().elidedText(self.name, Qt.TextElideMode.ElideRight, max(12, self.width() - cw - 18))
        p.setPen(t.color("ink" if on else "sub"))
        p.drawText(QRectF(7, 0, self.width() - cw - 14, self.height()),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, name)
        p.setFont(font("mono", 10, on))
        p.setPen(t.color("seal" if on else "faint"))
        p.drawText(QRectF(0, 0, self.width() - 7, self.height()),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, count)


class ChipFlow(QWidget):
    """Fixed-width FlowLayout container inside the 200px sidebar."""

    def __init__(self, width=180, spacing=5, parent=None):
        super().__init__(parent)
        self._flow_width = width
        self.flow = FlowLayout(self, spacing=spacing)
        self.flow.setContentsMargins(0, 0, 0, 0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def update_height(self):
        self.setFixedHeight(max(24, self.flow.heightForWidth(self._flow_width)))


class MiniResumeCard(QAbstractButton):
    """Top-of-sidebar mini card showing the latest active game with quick play."""

    def __init__(self, page, parent=None):
        super().__init__(parent)
        self.page = page
        self.owner = page.owner
        self.work = None
        self.subtitle_text = ""
        self.setObjectName("sidebarResumeCard")
        self.setFixedHeight(56)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(self._activate)
        self.hide()

    def set_work(self, work, subtitle_text=""):
        self.work = work
        self.subtitle_text = subtitle_text
        self.setVisible(work is not None)
        if work is not None:
            self.setToolTip(f"继续游玩：{work.title}\n{subtitle_text}")
        self.update()

    def _activate(self):
        if self.work is None:
            return
        if self.page.view.itemDelegate().is_playable(self.work):
            self.page.quick_play_work(self.work.id)
        else:
            self.page.open_detail(self.work.id)

    def paintEvent(self, event):
        if self.work is None:
            return
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 10, 10)
        p.save()
        p.setClipPath(clip)
        cache = self.page.cache
        has_cover = cache.has_cover(self.work.id)
        if has_cover:
            bg = cache.get_blurred_card(self.work.id)
            if not bg.isNull():
                p.drawPixmap(rect, bg, QRectF(bg.rect()))
            p.fillRect(rect, QColor(14, 12, 18, 175 if t.name != "day" else 135))
        else:
            p.fillRect(rect, t.color("card"))
        p.restore()
        p.setPen(QPen(t.color("beni" if self.underMouse() else "line_hi"), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 10, 10)

        thumb = QRectF(7, 7, 30, 42)
        if has_cover:
            draw_poster(p, thumb, cache.get(self.work.id), 5, blurred=cache.get_blurred_card(self.work.id))
        else:
            rounded(p, thumb, t.color("placeholder"), 5, t.color("line"))

        text_color = QColor("#F5F0E6") if (has_cover or t.name != "day") else t.color("ink")
        sub_color = QColor(245, 240, 230, 170) if (has_cover or t.name != "day") else t.color("sub")
        tx, tw = 44, max(20, self.width() - 78)
        p.setFont(font("body", 9.5, True))
        p.setPen(t.color("beni"))
        p.drawText(QRectF(tx, 7, tw, 13), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, "正在游玩")
        p.setFont(font("body", 11.5, True))
        p.setPen(text_color)
        p.drawText(QRectF(tx, 21, tw, 16), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   p.fontMetrics().elidedText(self.work.title, Qt.TextElideMode.ElideRight, int(tw)))
        p.setFont(font("mono", 9.5))
        p.setPen(sub_color)
        p.drawText(QRectF(tx, 37, tw, 13), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   p.fontMetrics().elidedText(self.subtitle_text, Qt.TextElideMode.ElideRight, int(tw)))

        play_btn = QRectF(self.width() - 31, 16, 24, 24)
        grad = QLinearGradient(play_btn.topLeft(), play_btn.bottomLeft())
        grad.setColorAt(0, t.color("primary_top"))
        grad.setColorAt(1, t.color("primary_bottom"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(grad))
        p.drawEllipse(play_btn)
        cx, cy = play_btn.center().x() + 1, play_btn.center().y()
        p.setBrush(t.color("on_accent"))
        p.drawPolygon(QPolygonF([QPointF(cx - 3.5, cy - 4.5), QPointF(cx - 3.5, cy + 4.5), QPointF(cx + 5, cy)]))


class ShioriBookplate(QWidget):
    """Quiet circular Shiori librarian seal at the bottom of the sidebar."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.bound_count = 0
        self.total_count = 0
        self.setFixedHeight(36)

    def set_counts(self, bound, total):
        self.bound_count = bound
        self.total_count = total
        self.setVisible(self.owner.show_mascot)
        self.update()

    def paintEvent(self, event):
        if not self.owner.show_mascot:
            return
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        rounded(p, rect, t.color("card"), 9, t.color("line"), 1)
        from .mascot import shiori as shiori_pix
        src = shiori_pix(t.name, "cheer", "close")
        if not src.isNull():
            av = QRectF(6, 6, 24, 24)
            clip = QPainterPath()
            clip.addEllipse(av)
            p.save()
            p.setClipPath(clip)
            p.drawPixmap(av, src, QRectF(src.rect()))
            p.restore()
            p.setPen(QPen(t.color("line_hi"), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(av)
        p.setFont(font("body", 11, True))
        p.setPen(t.color("ink"))
        p.drawText(QRectF(36, 6, self.width() - 42, 13), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, "栞 · 书架司书")
        p.setFont(font("mono", 9.5))
        p.setPen(t.color("faint"))
        p.drawText(QRectF(36, 20, self.width() - 42, 12), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   f"已整 {self.bound_count}/{self.total_count}")


class AspectToggle(QWidget):
    """Pill toggle switching library wall cards between 2:3 portrait and 16:9 wide."""

    def __init__(self, owner, page, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.page = page
        self.setObjectName("aspectToggle")
        self.setFixedHeight(28)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(2)
        self.portrait_btn = self._make_btn("2:3", "aspectPortrait", "竖卡 2:3", "portrait")
        self.wide_btn = self._make_btn("16:9", "aspectWide", "宽卡 16:9（欧美横图适配）", "wide")
        lay.addWidget(self.portrait_btn)
        lay.addWidget(self.wide_btn)
        self.sync("portrait")

    def _make_btn(self, text, obj, tip, mode):
        b = QPushButton(text)
        b.setObjectName(obj)
        b.setAccessibleName(tip)
        b.setToolTip(tip)
        b.setCheckable(True)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setFixedSize(44, 24)
        b.setStyleSheet("QPushButton { background:transparent; border:0; padding:0; font-size:11px; min-height:24px; }")
        b.clicked.connect(lambda checked=False, m=mode: self.page.set_wall_aspect(m))
        return b

    def sync(self, mode):
        self.portrait_btn.setChecked(mode != "wide")
        self.wide_btn.setChecked(mode == "wide")
        t = self.owner.theme.roles
        for b in (self.portrait_btn, self.wide_btn):
            on = b.isChecked()
            bg = t["beni"] if on else "transparent"
            fg = t["on_accent"] if on else t["sub"]
            weight = "bold" if on else "normal"
            b.setStyleSheet(
                f"QPushButton {{ background:{bg}; color:{fg}; border:0; border-radius:12px; "
                f"padding:0; font-size:11px; font-weight:{weight}; min-height:24px; }}"
            )

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), t.color("card"), self.height() / 2, t.color("line"), 1)


class StatsStrip(QWidget):
    """Editorial metrics row framed by subtle top and bottom hairline dividers."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def paintEvent(self, event):
        p = QPainter(self)
        line = self.owner.theme.color("line")
        p.fillRect(QRect(0, 0, self.width(), 1), line)
        p.fillRect(QRect(0, self.height() - 1, self.width(), 1), line)


class FindRow(QWidget):
    def __init__(self, detail):
        super().__init__(detail)
        self.detail = detail
        self.setObjectName("detailFindRow")
        self.setFixedHeight(54)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 10, 8)
        lay.setSpacing(8)
        self.label = QLabel("还没有封面和资料")
        self.label.setFont(font("body", 12.5))
        lay.addWidget(self.label)
        lay.addStretch(1)
        self.button = Button(detail.owner, "找资料", self._find, primary=True)
        self.button.setObjectName("detailFindButton")
        self.button.setFixedHeight(30)
        self.button.setFixedWidth(76)
        lay.addWidget(self.button)

    def _find(self):
        if self.detail.work:
            self.detail.owner.open_find(self.detail.work.id)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()), self.detail.owner.theme.color("usube"), 10)

    def apply_theme(self):
        t = self.detail.owner.theme
        self.label.setStyleSheet(f"color:{t.roles['beni']}; background:transparent")


class MoreButton(QAbstractButton):
    """42×42 button whose three dots are drawn, not rendered from a font."""
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setText("⋯")
        self.setAccessibleName("更多")
        self.setFixedSize(42, 42)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()).adjusted(1, 1, -1, -1), t.color("chip"), 9, t.color("line"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(t.color("sub"))
        for x in (self.width() / 2 - 7, self.width() / 2, self.width() / 2 + 7):
            p.drawEllipse(QRectF(x - 2, self.height() / 2 - 2, 4, 4))


class SelectionBar(QFrame):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.setObjectName("selectionBar")
        self.setFixedHeight(44)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 4, 12, 4)
        lay.setSpacing(8)
        self.label = QLabel()
        self.label.setFont(font("body", 12.5))
        lay.addWidget(self.label)
        lay.addStretch(1)
        self.buttons = {}
        for text in ("找资料", "隐藏", "检查文件", "取消"):
            b = GhostButton(owner, text, None, name="selection" + text)
            self.buttons[text] = b
            lay.addWidget(b)
        self.hide()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rounded(p, QRectF(self.rect()).adjusted(1, 1, -1, -1), self.owner.theme.color("card"), 22,
                self.owner.theme.color("line"), 1)

    def apply_theme(self):
        self.label.setStyleSheet(f"color:{self.owner.theme.roles['sub']}; background:transparent")


class EmptyState(QWidget):
    def __init__(self, owner, page):
        super().__init__(page.shelf)
        self.owner, self.page = owner, page
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mascot = MascotSprite(owner, "wave", 220)
        lay.addWidget(self.mascot, alignment=Qt.AlignmentFlag.AlignCenter)
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setFont(font("body", 14))
        lay.addWidget(self.label, alignment=Qt.AlignmentFlag.AlignCenter)
        self.add_button = Button(owner, "添加游戏目录", owner.show_sources, primary=True)
        self.add_button.setObjectName("emptyAdd")
        self.add_button.setFixedWidth(180)
        self.add_button.setFixedHeight(38)
        lay.addWidget(self.add_button, alignment=Qt.AlignmentFlag.AlignCenter)
        self.clear_button = GhostButton(owner, "清除筛选", self._clear)
        self.clear_button.setObjectName("emptyClear")
        lay.addWidget(self.clear_button, alignment=Qt.AlignmentFlag.AlignCenter)
        self.hide()

    def _clear(self):
        self.page.search.clear()
        self.page.clear_meta_filter()
        self.page.set_filter("全部")

    def set_state(self, empty_library, filtered):
        self.label.setText("书架还是空的" if empty_library else "没有符合条件的作品")
        self.add_button.setVisible(empty_library)
        self.clear_button.setVisible(filtered)
        self.mascot.pose = "wave" if empty_library else "loupe"
        self.mascot.refresh()
        self.setVisible(empty_library or filtered)

    def apply_theme(self):
        self.label.setStyleSheet(f"color:{self.owner.theme.roles['sub']}; background:transparent")


class Detail(Paper):
    def __init__(self, owner, page):
        super().__init__(owner, wall=False)
        self.library_page = page
        self.work = None
        self.copy_index = 0
        self.aggregate = "unknown"
        self._current_archive_password = None
        viewport_layout = QVBoxLayout(self)
        viewport_layout.setContentsMargins(0, 0, 0, 0)
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        viewport_layout.addWidget(self.scroll)
        surface = QWidget()
        surface.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        outer = QVBoxLayout(surface)
        outer.setVerticalSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        outer.setContentsMargins(48, 48, 48, 32)
        outer.setSpacing(0)
        self.back_button = Button(owner, "← 返回", page.back_detail, variant="secondary")
        self.back_button.setObjectName("detailBack")
        self.back_button.setFixedHeight(34)
        self.back_button.setMinimumWidth(88)
        outer.addWidget(self.back_button, 0, Qt.AlignmentFlag.AlignLeft)
        outer.addSpacing(20)
        self.empty_label = QLabel("选一部作品")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setFont(font("body", 14))
        outer.addWidget(self.empty_label, 1, Qt.AlignmentFlag.AlignCenter)
        self.content = QWidget()
        self.content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        outer.addWidget(self.content, 1)
        self.route_section = DetailRouteSection(self)
        outer.addWidget(self.route_section)
        self.discover_section = DetailDiscoverSection(self)
        outer.addWidget(self.discover_section)
        outer.addStretch(1)
        self.outer_layout = outer
        grid = QHBoxLayout(self.content)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(44)
        # --- left: fixed 300x450 poster ---
        self.hero = Hero(self)
        self.hero.setFixedSize(300, 450)
        grid.addWidget(self.hero, 0, Qt.AlignmentFlag.AlignTop)
        # --- right: stacked text / controls ---
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        grid.addWidget(right, 1)
        self.title = WrapLabel(34, owner.theme.roles["ink"], 2, True, "editorial")
        self.subtitle = SubtitleLabel(14, owner.theme.roles["sub"])
        self.subtitle.linkActivated.connect(self.activate_link)
        rl.addWidget(self.title)
        rl.addSpacing(4)
        rl.addWidget(self.subtitle)
        rl.addSpacing(22)
        # button row: primary CTA + calm secondary utilities + divider + quiet ghost actions
        self.start_button = Button(owner, "▶ 开始游戏", self.start_game, primary=True)
        self.start_button.setObjectName("detailStart")
        self.start_button.setFixedHeight(46)
        self.start_button.setMinimumWidth(196)
        self.open_button = Button(owner, "打开文件夹", self.open_folder, variant="secondary")
        self.open_button.setObjectName("detailOpen")
        self.open_button.setFixedHeight(38)
        self.open_button.setMinimumWidth(112)
        self.saves_button = Button(owner, "存档", self.open_saves, variant="secondary")
        self.saves_button.setObjectName("detailSaves")
        self.saves_button.setFixedHeight(38)
        self.saves_button.setMinimumWidth(72)
        self.action_divider = QFrame()
        self.action_divider.setFrameShape(QFrame.Shape.VLine)
        self.action_divider.setFixedSize(1, 22)
        self.action_divider.setStyleSheet(f"color:{owner.theme.roles['line']}")
        self.find_button = Button(owner, "找资料", self._find, variant="ghost")
        self.find_button.setObjectName("detailFind")
        self.find_button.setFixedHeight(36)
        self.find_button.setMinimumWidth(80)
        self.edit_button = Button(owner, "修改资料", self.edit, variant="ghost")
        self.edit_button.setObjectName("detailEdit")
        self.edit_button.setFixedHeight(36)
        self.edit_button.setMinimumWidth(92)
        self.more_button = DetailMoreButton(owner, "更多    ", self._show_more, variant="ghost")
        self.more_button.setObjectName("detailMore")
        self.more_button.setFixedHeight(36)
        self.more_button.setMinimumWidth(86)
        self.buttons = QHBoxLayout()
        self.buttons.setSpacing(8)
        for button in (self.start_button, self.open_button, self.saves_button,
                       self.action_divider, self.find_button, self.edit_button, self.more_button):
            self.buttons.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.buttons.addStretch(1)
        rl.addLayout(self.buttons)
        self.extra_actions = QWidget()
        self.extra_buttons = QHBoxLayout(self.extra_actions)
        self.extra_buttons.setContentsMargins(0, 8, 0, 0)
        self.extra_buttons.setSpacing(8)
        self.extra_buttons.addStretch(1)
        self.extra_actions.hide()
        rl.addWidget(self.extra_actions)
        rl.addSpacing(20)
        # status + category row
        shelf_row = QHBoxLayout()
        shelf_row.setContentsMargins(0, 0, 0, 0)
        shelf_row.setSpacing(12)
        status_label = QLabel("状态")
        status_label.setFont(font("body", 12))
        shelf_row.addWidget(status_label)
        slot = CapsuleSlot(owner)
        slot_lay = QHBoxLayout(slot)
        slot_lay.setContentsMargins(3, 3, 3, 3)
        slot_lay.setSpacing(2)
        self.status_buttons = {}
        for name in shelf.STATUSES:
            b = StatusChoiceButton(owner, name)
            b.clicked.connect(lambda checked=False, n=name: self._status_choice_clicked(n))
            self.status_buttons[name] = b
            slot_lay.addWidget(b)
        slot.setFixedHeight(34)
        shelf_row.addWidget(slot)
        shelf_row.addSpacing(20)
        category_label = QLabel("分类")
        category_label.setFont(font("body", 12))
        shelf_row.addWidget(category_label)
        self.category_combo = QComboBox()
        self.category_combo.setObjectName("detailCategory")
        self.category_combo.addItems(["未分类", *shelf.CATEGORIES])
        self.category_combo.setFixedHeight(34)
        self.category_combo.activated.connect(self._category_activated)
        shelf_row.addWidget(self.category_combo)
        shelf_row.addStretch(1)
        rl.addLayout(shelf_row)
        rl.addSpacing(20)
        # three numbers framed by hairline rules
        self.stats = StatsStrip(owner)
        sl = QHBoxLayout(self.stats)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(0)
        self.stat_values = {}
        self.stat_lines = []
        for i, (key, label) in enumerate((("played", "玩过"), ("recent", "最近"), ("added", "加入"))):
            if i:
                line = QFrame()
                line.setFrameShape(QFrame.Shape.VLine)
                line.setStyleSheet(f"color:{owner.theme.roles['line']}")
                self.stat_lines.append(line)
                sl.addWidget(line)
            block = QWidget()
            bl = QVBoxLayout(block)
            bl.setContentsMargins(28 if i else 0, 12, 28, 12)
            bl.setSpacing(2)
            value = QLabel("—")
            value.setFont(font("mono", 21, True))
            text = QLabel(label)
            text.setFont(font("body", 11.5))
            bl.addWidget(value)
            bl.addWidget(text)
            sl.addWidget(block)
            self.stat_values[key] = (value, text)
        sl.addStretch(1)
        rl.addWidget(self.stats)
        rl.addSpacing(22)
        lower_row = QHBoxLayout()
        lower_row.setSpacing(24)
        description = QVBoxLayout()
        description.setSpacing(0)
        lower_row.addLayout(description, 1)
        # Reserve horizontal room in the scrolling content for the fixed sprite.
        self.mascot_space = QWidget()
        lower_row.addWidget(self.mascot_space)
        self.mascot = MascotSprite(owner, "stand", 300, self, clip_bottom=True)
        rl.addLayout(lower_row, 1)
        self.summary = WrapLabel(14, "#CFCAC3", 12)
        description.addWidget(self.summary)
        description.addSpacing(14)
        self.facts = DetailFacts(self)
        self.facts.hide()
        description.addWidget(self.facts)
        self.links_label = QLabel()
        self.links_label.setFont(font("body", 12.5))
        self.links_label.setTextFormat(Qt.TextFormat.RichText)
        self.links_label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.links_label.linkActivated.connect(self.activate_link)
        description.addWidget(self.links_label)
        self.notes = WrapLabel(12.5, owner.theme.roles["faint"], 1)
        description.addWidget(self.notes)
        self.path = QLabel()
        self.path.setFont(font("mono", 12))
        self.path.setTextFormat(Qt.TextFormat.RichText)
        description.addWidget(self.path)
        self.archive_pw_row = QWidget()
        self.archive_pw_row.setObjectName("detailArchivePasswordRow")
        pw_lay = QHBoxLayout(self.archive_pw_row)
        pw_lay.setContentsMargins(0, 4, 0, 4)
        pw_lay.setSpacing(8)
        self.archive_pw_label = QLabel()
        self.archive_pw_label.setObjectName("detailArchivePassword")
        self.archive_pw_label.setFont(font("body", 12))
        self.archive_pw_label.setTextFormat(Qt.TextFormat.RichText)
        self.archive_pw_copy = Button(owner, "复制", self._copy_archive_password, variant="secondary")
        self.archive_pw_copy.setObjectName("detailCopyPassword")
        self.archive_pw_copy.setMinimumHeight(24)
        self.archive_pw_copy.setFixedHeight(24)
        self.archive_pw_copy.setMinimumWidth(52)
        pw_lay.addWidget(self.archive_pw_label)
        pw_lay.addWidget(self.archive_pw_copy)
        pw_lay.addStretch(1)
        self.archive_pw_row.hide()
        description.addWidget(self.archive_pw_row)
        self.copy_folders = QLabel()
        self.copy_folders.setObjectName("detailCopyFolders")
        self.copy_folders.setFont(font("body", 11.5))
        self.copy_folders.setTextFormat(Qt.TextFormat.RichText)
        self.copy_folders.setWordWrap(True)
        description.addWidget(self.copy_folders)
        self.location = QLabel()
        self.location.setObjectName("detailLocation")
        self.location.setFont(font("body", 12))
        description.addWidget(self.location)
        self.translation_label = QLabel()
        self.translation_label.setObjectName("detailTranslation")
        self.translation_label.setFont(font("body", 12))
        self.translation_label.setTextFormat(Qt.TextFormat.RichText)
        self.translation_label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.translation_label.setOpenExternalLinks(False)
        self.translation_label.setWordWrap(True)
        self.translation_label.linkActivated.connect(self.activate_link)
        self.translation_label.hide()
        description.addWidget(self.translation_label)
        description.addStretch(1)
        self.find_row = FindRow(self)
        self.find_row.hide()
        self.more_menu = QMenu(self)
        self.adv = None
        self.scroll.setWidget(surface)
        surface.setAutoFillBackground(False)
        self.apply_theme()
        self.set_work(None)

    def refresh_mascot(self):
        self.mascot.refresh(self.work is not None and self.owner.width() >= 1100)
        visible = not self.mascot.isHidden()
        self.mascot_space.setVisible(visible)
        if visible:
            self.mascot_space.setFixedWidth(self.mascot.width())
            right_margin = self.outer_layout.contentsMargins().right()
            self.mascot.move(self.width() - right_margin - self.mascot.width(),
                             self.height() - self.mascot.height())
        if hasattr(self, "route_section"):
            self.route_section.set_right_reserve(self.mascot.width() + 16 if visible else 0)
        if hasattr(self, "discover_section"):
            self.discover_section.set_right_reserve(self.mascot.width() + 16 if visible else 0)
        last = self.outer_layout.count() - 1
        stretch = int(not visible)
        if self.outer_layout.stretch(last) != stretch:
            self.outer_layout.setStretch(last, stretch)

    def _fit_actions(self):
        compact = self.owner.width() < 1200
        if hasattr(self, "action_divider"):
            self.action_divider.setVisible(not compact)
        if compact == (not self.extra_actions.isHidden()):
            return
        destination = self.extra_buttons if compact else self.buttons
        for button in (self.find_button, self.edit_button, self.more_button):
            destination.insertWidget(destination.count() - 1, button)
        self.extra_actions.setVisible(compact)

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_actions()
        self.refresh_mascot()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_actions()
        self.refresh_mascot()

    def paintEvent(self, event):
        t = self.owner.theme
        p = QPainter(self)
        p.fillRect(self.rect(), t.color("paper"))
        p.save()
        if t.name in ("media", "sakura"):
            p.setOpacity(0.055)
            p.fillRect(self.rect(), QBrush(asset("texture/washi-night.jpg").scaledToWidth(420)))
        else:
            p.setOpacity(0.13 if t.name == "day" else 0.18)
            p.fillRect(self.rect(), QBrush(asset(f"texture/washi-{t.name}.jpg").scaledToWidth(420)))
        p.restore()
        work = self.work
        if work is not None:
            cache = self.library_page.cache
            if cache.has_cover(work.id):
                hero_h = min(460, self.height())
                backdrop = cache.get_blurred_hero(work.id)
                if not backdrop.isNull() and hero_h > 0:
                    p.save()
                    p.setClipRect(QRect(0, 0, self.width(), hero_h))
                    p.setOpacity(0.36 if t.name != "day" else 0.20)
                    ratio = max(self.width() / backdrop.width(), hero_h / backdrop.height())
                    bw, bh = backdrop.width() * ratio, backdrop.height() * ratio
                    p.drawPixmap(QRectF((self.width() - bw) / 2, (hero_h - bh) / 2, bw, bh),
                                 backdrop, QRectF(backdrop.rect()))
                    p.restore()
                paper = t.color("paper")
                g = QLinearGradient(0, 0, 0, hero_h)
                g.setColorAt(0.0, QColor(paper.red(), paper.green(), paper.blue(), 35))
                g.setColorAt(0.45, QColor(paper.red(), paper.green(), paper.blue(), 135))
                g.setColorAt(1.0, QColor(paper.red(), paper.green(), paper.blue(), 255))
                p.fillRect(QRect(0, 0, self.width(), hero_h), QBrush(g))
        if hasattr(self, "mascot") and self.mascot.isVisible():
            center = QPointF(self.mascot.geometry().center())
            radius = max(self.mascot.width(), self.mascot.height()) * 0.72
            halo = QRadialGradient(center, radius)
            beni = t.color("beni")
            seal = t.color("seal")
            halo.setColorAt(0.0, QColor(beni.red(), beni.green(), beni.blue(), 34))
            halo.setColorAt(0.55, QColor(seal.red(), seal.green(), seal.blue(), 16))
            halo.setColorAt(1.0, QColor(beni.red(), beni.green(), beni.blue(), 0))
            p.fillRect(QRectF(center.x() - radius, center.y() - radius, radius * 2, radius * 2), QBrush(halo))

    def _find(self):
        if self.work:
            self.owner.open_find(self.work.id)

    def _status_choice_clicked(self, name):
        current = self.library_page.status_of(self.work.id) if self.work else None
        self.set_status(None if current == name else name)

    def _category_activated(self, index):
        text = self.category_combo.itemText(index)
        self.set_category(None if text == "未分类" else text)

    def set_status(self, status):
        if not self.work or not self.library_page.writable():
            return
        lib = self.library_page.owner.lib
        shelf.set_status(lib, self.work.id, status)
        self._after_shelf_write(self.work.id)

    def set_category(self, category):
        if not self.work or not self.library_page.writable():
            return
        lib = self.library_page.owner.lib
        shelf.set_category(lib, self.work.id, category)
        self._after_shelf_write(self.work.id)

    def _after_shelf_write(self, wid):
        page = self.library_page
        page.shelves = shelf.list_shelf(page.owner.lib)
        page._refresh_sidebar()
        page.view.viewport().update()
        self._sync_shelf_controls()

    def _sync_shelf_controls(self):
        work = self.work
        if work is None:
            return
        st = self.library_page.status_of(work.id)
        for name, b in self.status_buttons.items():
            b.setChecked(name == st)
        cat = self.library_page.category_of(work.id)
        idx = 0 if cat is None else max(0, self.category_combo.findText(cat))
        blocked = self.category_combo.blockSignals(True)
        self.category_combo.setCurrentIndex(idx)
        self.category_combo.blockSignals(blocked)

    def apply_theme(self):
        t = self.owner.theme
        self.empty_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.title.setFont(font("editorial", 34, True))
        self.title.setStyleSheet(f"color:{t.roles['ink']}; background:transparent")
        self.subtitle.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.summary.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.notes.setStyleSheet(f"color:{t.roles['faint']}; background:transparent")
        self.path.setStyleSheet(f"color:{t.roles['faint']}; background:transparent")
        self.archive_pw_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.copy_folders.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.location.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.translation_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        if hasattr(self, "action_divider"):
            self.action_divider.setStyleSheet(f"color:{t.roles['line']}")
        for line in getattr(self, "stat_lines", ()):
            line.setStyleSheet(f"color:{t.roles['line']}")
        for value, label in self.stat_values.values():
            value.setStyleSheet(f"color:{t.roles['ink']}; background:transparent")
            label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.find_row.apply_theme()
        self.links_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.route_section.apply_theme()
        self.discover_section.apply_theme()
        self.update_facts()

    def current_copy(self):
        return self.work.copies[self.copy_index] if self.work and self.work.copies else None

    def set_work(self, work, aggregate="unknown"):
        same = self.work and work and self.work.id == work.id
        self.work, self.aggregate = work, aggregate
        if not same or not work or self.copy_index >= len(work.copies):
            self.copy_index = 0
        self.open_button.setEnabled(bool(work and work.copies))
        self.content.setVisible(bool(work))
        self.empty_label.setVisible(not work)
        self.refresh_mascot()
        writable = self.library_page.writable()
        self.find_button.setEnabled(writable)
        self.edit_button.setEnabled(writable)
        self.category_combo.setEnabled(writable)
        for b in self.status_buttons.values():
            b.setEnabled(writable)
        self._rebuild_more_menu()
        self._sync_shelf_controls()
        self.hero.update()
        self.update_facts()
        if not same:
            self.scroll.verticalScrollBar().setValue(0)
        if work is not None:
            # Reached both from a card click and from keyboard selection while
            # the detail page is current.  The page throttles per work and
            # ignores startup/list refreshes where the detail page is hidden.
            self.library_page.request_work_check(work.id)

    def _rebuild_more_menu(self):
        self.more_menu.clear()
        work = self.work
        if not work:
            return
        cp = self.current_copy()
        self.more_menu.addAction("编辑…", self.edit)
        self.more_menu.addAction("启动设置…", lambda: self.owner.launch_settings(work.id, cp.id if cp else None))
        self.more_menu.addAction("找资料…", lambda: self.owner.open_find(work.id))
        if len(work.copies) > 1:
            self.more_menu.addAction(f"切换副本（{self.copy_index + 1}/{len(work.copies)}）", self.next_copy)
        self.more_menu.addAction("取消隐藏" if work.hidden else "隐藏",
                                 lambda: self.owner.hide_works([work.id], not work.hidden))
        self.more_menu.addAction("检查文件", lambda: self.owner.check_files([work.id]))
        motion_action = self.more_menu.addAction("生成动态海报…", lambda: self.owner.generate_motion(work.id))
        motion_action.setEnabled(self.library_page.writable() and not self.owner.screenshot_mode)
        allowed = bool(self.owner.lib) and not self.owner.lib.readonly \
            and not self.owner.screenshot_mode and not self.owner.is_work_playing(work.id)
        locations = [self.library_page.copy_storage.get(cp.id) for cp in work.copies]
        locations = [item.location for item in locations if item is not None]
        cold_action = self.more_menu.addAction("冷藏到机械盘…", lambda: self.owner.cold_works([work.id]))
        cold_action.setEnabled(allowed and "常用" in locations)
        restore_action = self.more_menu.addAction("搬回常用盘…", lambda: self.owner.restore_works([work.id]))
        restore_action.setEnabled(allowed and "冷藏" in locations)
        move_action = self.more_menu.addAction("移到其他游戏目录…",
                                               lambda: self.owner.move_works([work.id]))
        move_action.setEnabled(allowed and "常用" in locations)
        delete_action = self.more_menu.addAction("删除游戏文件…", lambda: self.owner.delete_work_files([work.id]))
        delete_action.setEnabled(allowed and any(location != "已删除" for location in locations))
        self.more_menu.addSeparator()
        self.more_menu.addAction("从书架移除…", lambda: self.owner.remove_work(work.id))

    def _show_more(self):
        self._rebuild_more_menu()
        self.more_menu.exec(self.more_button.mapToGlobal(QPointF(0, self.more_button.height()).toPoint()))

    def start_game(self):
        if self.work:
            cp = self.current_copy()
            self.owner.start_game(self.work.id, cp.id if cp else None)

    def open_saves(self):
        if self.work and self.saves_button.isEnabled():
            from .savedialog import SaveDialog
            dialog = SaveDialog(self.owner, self.work.id, self.current_copy())
            dialog.exec()

    def update_start(self):
        cp = self.current_copy()
        reason = ("没有可用的游戏文件夹" if cp is None else
                  "库是只读的，不能应用存档" if not self.owner.lib or self.owner.lib.readonly else
                  "压缩包要先解压" if cp.kind != "folder" else
                  "游戏文件夹已失效" if cp.availability == "missing" else "")
        self.saves_button.setEnabled(not reason)
        self.saves_button.setToolTip(reason)
        playing = bool(self.work and self.owner.is_work_playing(self.work.id))
        # Re-assert tiered heights after stacked page re-polish.
        self.start_button.setMinimumHeight(46)
        self.start_button.setFixedHeight(46)
        for b in (self.open_button, self.saves_button):
            b.setMinimumHeight(38)
            b.setFixedHeight(38)
        for b in (self.find_button, self.edit_button, self.more_button):
            b.setMinimumHeight(36)
            b.setFixedHeight(36)
        self.start_button.setText("游戏中" if playing else "▶ 开始游戏")
        archive = bool(cp and cp.kind == "archive")
        deleted = bool(self.work and self.library_page.location_of(self.work.id) == "已删除")
        self.start_button.setEnabled(bool(self.work and self.owner.lib and not self.owner.lib.readonly
                                          and not archive and not playing and not deleted))
        self.start_button.setToolTip("压缩包不能直接启动" if archive else "")
        self.start_button.update()

    def availability_text(self):
        if self.work and self.work.copies and all(c.availability == "error" for c in self.work.copies):
            return "检查出错"
        return STATUS_TEXT[self.aggregate]

    def byline_text(self):
        return self.library_page.byline(self.work) if self.work else ''

    @staticmethod
    def short_date(raw):
        if not raw or raw == "—":
            return "—"
        try:
            d = date.fromisoformat(raw[:10])
        except (TypeError, ValueError):
            return raw[:10] or "—"
        return d.strftime("%m-%d") if d.year == date.today().year else d.isoformat()

    def _meta_line(self):
        info = self.library_page.infos.get(self.work.id)
        links = info.links if info else {}
        c = self.owner.theme.roles
        color = c["ai"] if self.owner.theme.name == "day" else c["beni"]
        parts = [f'<a style="color:{color};text-decoration:none" href="site:{site}">'
                 f'{html_mod.escape(records.SITE_LABEL[site])} {html_mod.escape(links[site])}</a>'
                 for site in records.SITES if site in links]
        return " · ".join(parts) + (f' · <a style="color:{color}" href="find:">换一个</a>' if parts else "")

    def update_facts(self):
        self.update_start()
        work = self.work
        if not work:
            self.facts.setText("选一部作品")
            self.facts.set_tags(())
            self.find_row.hide()
            self.links_label.hide()
            for value, _ in self.stat_values.values():
                value.setText("—")
            for widget in (self.summary, self.notes, self.path, self.archive_pw_row, self.copy_folders):
                widget.hide()
            self._current_archive_password = None
            self.location.hide()
            self.translation_label.hide()
            self.title.set_full_text("")
            self.subtitle.set_full_text("")
            self.route_section.set_work(None)
            self.discover_section.set_work(None)
            return
        page = self.library_page
        t = self.owner.theme
        info = page.infos.get(work.id)
        links = info.links if info else {}
        unbound = not links and not page.links.get(work.id)
        self.find_row.hide()  # kept for compatibility; find_button replaces it
        self.links_label.show()
        self.links_label.setText(self._meta_line())
        self.links_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        lines = []
        brand = self.byline_text()
        release = info.release_date if info else None
        if brand == "社团未整理" and not release:
            subtitle = "—"
        elif release:
            subtitle = f"{brand} · {release}"
        else:
            subtitle = brand
        self.title.set_full_text(work.title)
        wm = page.metas.get(work.id, meta.WorkMeta(work.id, (), ()))
        brand_ids = [bid for bid in wm.brand_ids if bid in page.brands]
        accent = t.roles["ai"] if t.name == "day" else t.roles["beni"]
        if brand_ids:
            brand_html = "、".join(
                f'<a style="color:{accent};text-decoration:none" href="brandpage:{bid}">'
                f'{html_mod.escape(page.brands[bid].name)}</a>'
                for bid in brand_ids
            )
            subtitle_html = f"{brand_html} · {html_mod.escape(release)}" if release else brand_html
            self.subtitle.set_rich_text(subtitle_html, subtitle)
        else:
            self.subtitle.set_full_text(subtitle)
        lines.append("副标题：" + subtitle)
        if release:
            lines.append("发售：" + release)
        key = meta.name_key(meta.clean_developer(work.developer))
        if work.developer and not page.metas.get(work.id, meta.WorkMeta(work.id, (), ())).brand_ids \
                and key not in page.decided_keys:
            lines.append(f"旧社团：{work.developer}（还没整理成品牌）")
        if unbound:
            lines.append("未绑定 · 还没有封面和资料 · 找资料")
        else:
            bound = " · ".join(f"{records.SITE_LABEL[site]} {links[site]}" for site in records.SITES if site in links)
            lines.append((bound + " · " if bound else "已绑定 · ") + "找资料")
        pt = page.playtimes.get(work.id)
        played = play.format_duration(pt.total_seconds) if pt and pt.total_seconds else "—"
        recent = self.short_date(local_played_date(pt) if pt else "—")
        added = self.short_date(work.added_at)
        for key_name, text in (("played", played), ("recent", recent), ("added", added)):
            self.stat_values[key_name][0].setText(text)
        lines += [f"玩过：{played}", f"最近：{recent}", f"加入：{added}"]
        wm = page.metas.get(work.id, meta.WorkMeta(work.id, (), ()))
        tag_names = [page.tags[i].name for i in wm.tag_ids if i in page.tags]
        self.facts.set_tags(wm.tag_ids)
        lines.append("标签：" + ("、".join(tag_names) if tag_names else "还没有标签"))
        summary = info.summary if info else ""
        self.summary.setVisible(bool(summary))
        self.summary.set_full_text(summary or "")
        if summary:
            lines.append("简介：" + summary)
        note = work.notes or ""
        self.notes.setVisible(bool(note))
        self.notes.set_full_text("备注：" + note if note else "")
        if note:
            lines.append("备注：" + note)
        cp = self.current_copy()
        path = cp.path if cp else "没有登记副本"
        fm = QFontMetrics(font("mono", 11))
        missing = cp is not None and cp.availability == "missing"
        prefix = "文件夹找不到了 · " if missing else ""
        available = self.width() - 48 - fm.horizontalAdvance(prefix)
        shown_path = fm.elidedText(path, Qt.TextElideMode.ElideMiddle, max(0, available))
        self.path.show()
        self.path.setText(f'<span style="color:{t.roles["beni"]}">{html_mod.escape(prefix)}</span>'
                          f'{html_mod.escape(shown_path)}')
        checked = f"\n检查：{cp.checked_at or '未检查'} · {STATUS_TEXT[cp.availability]}" if cp else ""
        self.path.setToolTip(path + checked)
        self._update_archive_password(cp)
        folder_lines = []
        for i, copy in enumerate(work.copies, 1):
            name = self.library_page.copy_folder_name(copy)
            stored = self.library_page.copy_storage.get(copy.id)
            state = stored.location if stored is not None else "常用"
            suffix = "" if state == "常用" else f"（{state}）"
            line = html_mod.escape(f"副本 {i}：{name}{suffix}")
            if copy.availability == "missing":
                line = (f'<span style="color:{t.roles["faint"]}">{line}'
                        f' · 文件已不在（程序外删除或移走）</span>')
            folder_lines.append(line)
        self.copy_folders.setVisible(bool(folder_lines))
        self.copy_folders.setText("<br>".join(folder_lines))
        location = self.library_page.location_of(work.id)
        if location == "冷藏":
            self.location.setText(f"冷藏在 {path}")
            self.location.show()
        elif location == "已删除":
            self.location.setText("游戏文件已删除")
            self.location.show()
        else:
            self.location.hide()
        self._update_translation_info(cp)
        lines.append(prefix + path)
        self.facts.setText("\n".join(lines))
        self.route_section.set_work(work)
        self.discover_section.set_work(work)
        self.refresh_mascot()
        self.hero.update()

    def _update_archive_password(self, cp):
        if cp is None or cp.kind != "archive":
            self._current_archive_password = None
            self.archive_pw_row.hide()
            return
        arch_row = self.library_page.copy_archives.get(cp.id)
        if arch_row is None or not arch_row.password:
            self._current_archive_password = None
            self.archive_pw_row.hide()
            return
        t = self.owner.theme
        self._current_archive_password = arch_row.password
        suffix = (
            f'<span style="color:{t.roles["faint"]}">（推测）</span>'
            if arch_row.password_source == "guess"
            else ""
        )
        self.archive_pw_label.setText(f"解压密码：{html_mod.escape(arch_row.password)}{suffix}")
        self.archive_pw_row.show()

    def _copy_archive_password(self):
        if not self._current_archive_password:
            return
        QApplication.clipboard().setText(self._current_archive_password)
        self.owner.status.idle("已复制密码")

    def _update_translation_info(self, cp):
        if cp is None or cp.kind != "folder":
            self.translation_label.hide()
            return
        page = self.library_page
        t = self.owner.theme
        accent = t.roles["ai"] if t.name == "day" else t.roles["beni"]
        trans = page.copy_translations.get(cp.id)
        mode = trans.mode if trans is not None else "off"
        mode_text = translation.MODE_LABELS.get(mode, "关闭")
        parts = [f"翻译：{html_mod.escape(mode_text)}"]
        engine_info = page.engine_cache.get(cp.path)
        if engine_info is not None:
            parts.append(f"引擎：{html_mod.escape(engine_info.name)}（{html_mod.escape(engine_info.method_label)}）")
        elif cp.path not in page.engine_pending and hasattr(self.owner, "check_copy_engine"):
            if cp.availability != "missing":
                page.engine_pending.add(cp.path)
                requested_path = cp.path

                def _engine_done(info, p=requested_path):
                    page.engine_pending.discard(p)
                    page.engine_cache[p] = info
                    cur = self.current_copy()
                    if self.work is not None and cur is not None and cur.path == p:
                        self._update_translation_info(cur)

                if not self.owner.check_copy_engine(requested_path, _engine_done):
                    page.engine_pending.discard(requested_path)
        if trans is not None and trans.note:
            parts.append(f"备忘：{html_mod.escape(trans.note)}")
        links = []
        if self.library_page.writable():
            links.append(f'<a style="color:{accent};text-decoration:none" href="launchopts:">启动设置</a>')
        tr_cfg = getattr(self.owner, "settings", None)
        tr_data = tr_cfg.data.get("translator", {}) if tr_cfg is not None else {}
        if tr_data.get("enabled") is True and str(tr_data.get("exe_path") or "").strip():
            links.append(f'<a style="color:{accent};text-decoration:none" href="companion:">打开翻译伴侣</a>')
        line = " · ".join(parts) + ((" · " + " · ".join(links)) if links else "")
        self.translation_label.setText(line)
        self.translation_label.setToolTip(engine_info.guidance if engine_info is not None else "")
        self.translation_label.show()

    def activate_link(self, href):
        try:
            kind, item_id = href.split(':', 1)
            if kind == 'find' and self.work:
                self.owner.open_find(self.work.id)
            elif kind == 'launchopts' and self.work:
                cp = self.current_copy()
                self.owner.launch_settings(self.work.id, cp.id if cp else None)
            elif kind == 'companion':
                if hasattr(self.owner, 'launch_companion_manual'):
                    self.owner.launch_companion_manual()
            elif kind == 'site' and self.work:
                sid = self.library_page.links.get(self.work.id, {}).get(item_id)
                if sid:
                    self.owner.open_external(records.site_url(item_id, sid))
            elif kind == 'brandpage':
                bid = int(item_id)
                if hasattr(self.owner, 'show_brands'):
                    self.owner.show_brands(bid)
                else:
                    self.library_page.focus_meta('brand', bid)
                    if self.library_page.detail_open():
                        self.library_page.close_detail()
            elif kind in ('brand', 'tag'):
                self.library_page.focus_meta(kind, int(item_id))
                if self.library_page.detail_open():
                    self.library_page.close_detail()
        except (ValueError, TypeError):
            return

    def next_copy(self):
        if self.work and self.work.copies:
            self.copy_index = (self.copy_index + 1) % len(self.work.copies)
            self._rebuild_more_menu()
            self.update_facts()

    def open_folder(self):
        if self.current_copy():
            self.owner.open_copy_folder(self.current_copy())

    def edit(self, focus_notes=False):
        if self.work and not self.owner.busy and not self.owner.screenshot_mode:
            self.owner.edit_work(self.work.id, focus_notes)


class LibraryPage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.works, self.details = [], {}
        self.playtimes = {}
        self.titles, self.links, self.infos = {}, {}, {}
        self.metas, self.brands, self.tags = {}, {}, {}
        self.groups, self.decided_keys, self.search_texts = [], set(), {}
        self.meta_filter = meta.MetaFilter()
        self._meta_order = {k: [] for k in ('brands_in', 'brands_out', 'tags_in', 'tags_out')}
        self.cache = CoverCache()
        self.filter_name = "全部"
        self.segment_counts = {name: 0 for name in SEGMENTS}
        self.shelves = {}
        self.discover = recommend.empty_snapshot()
        self.rec_index = None
        self.routes = {}
        self._detail_history = []
        self.category_name = "全部"
        self.status_name = "全部"
        self.location_name = "全部"
        self.copy_storage = {}
        self.copy_translations = {}
        self.copy_archives = {}
        self.engine_cache = {}
        self.engine_pending = set()
        self.locations = {}
        self.sources = {}
        self.folder_buttons = {}
        self._file_check_at = {}
        self.model = WorkModel(self)
        self.counts = {n: 0 for n in FILTERS}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        # Page 0 holds the wall (floating sidebar + floating main canvas); page 1 is
        # the full-page detail.  Only one of them is visible at a time.
        self.pages = QStackedWidget()
        self.pages.setObjectName("libraryPages")
        wall_page = FrameSurface(owner)
        wall_lay = QHBoxLayout(wall_page)
        wall_lay.setContentsMargins(10, 4, 10, 10)
        wall_lay.setSpacing(10)
        main = FloatingCanvas(owner)
        ml = QVBoxLayout(main)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(0)
        # 54px top editorial bar inside the floating canvas.
        filter_bar = QWidget()
        filter_bar.setObjectName("filterBar")
        filter_bar.setFixedHeight(54)
        bar = QHBoxLayout(filter_bar)
        bar.setContentsMargins(18, 8, 18, 8)
        bar.setSpacing(8)
        self.view_title = QLabel("全部蔵書")
        self.view_title.setObjectName("wallViewTitle")
        self.view_title.setFont(font("editorial", 17, True))
        bar.addWidget(self.view_title)
        bar.addSpacing(4)
        self.segment_bar = SegmentBar(owner, self)
        self.heading = QLabel("")
        self.heading.hide()  # legacy probe target: the COLLECTION title is gone
        self.tidy_link = GhostButton(owner, "整理", owner.show_tidy)
        self.tidy_link.setAccessibleName("整理")
        self.tidy_link.setObjectName("tidyLink")
        bar.addWidget(self.segment_bar)
        self.filter_button = GhostButton(owner, "筛选", self._toggle_filter_row, name="filterButton", arrow=True)
        bar.addWidget(self.filter_button)
        self.batch_link = GhostButton(owner, "全部找资料", self._start_batch, name="batchFindLink")
        self.batch_link.hide()
        bar.addWidget(self.batch_link)
        bar.addStretch(1)
        self.aspect_toggle = AspectToggle(owner, self)
        bar.addWidget(self.aspect_toggle)
        self.order = QComboBox()
        self.order.setObjectName("orderCombo")
        self.order.addItems(["加入顺序", "标题", "最近游玩"])
        self.order.setFixedHeight(30)
        self.order.currentIndexChanged.connect(self._order_changed)
        self.order.setStyleSheet(f"QComboBox {{ background:transparent; color:{owner.theme.roles['sub']}; "
                                 f"border:0; padding:0 22px 0 8px; font-size:12.5px; }} "
                                 f"QComboBox:disabled {{ color:{owner.theme.roles['faint']}; }}")
        bar.addWidget(self.order)
        # Sort direction: newest first for 加入顺序/最近游玩, A→Z for 标题; click to flip.
        self.order_desc = True
        self.order_dir = QPushButton()
        self.order_dir.setObjectName("orderDir")
        self.order_dir.setFixedSize(30, 30)
        self.order_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        self.order_dir.clicked.connect(self._flip_order)
        self.order_dir.setStyleSheet(f"QPushButton {{ background:transparent; color:{owner.theme.roles['sub']}; "
                                     f"border:0; font-size:15px; }} "
                                     f"QPushButton:disabled {{ color:{owner.theme.roles['faint']}; }}")
        self._sync_order_dir()
        bar.addWidget(self.order_dir)
        ml.addWidget(filter_bar)
        # Extra filter row, hidden by default; it stays a descendant of the page.
        self.filter_row = QWidget()
        self.filter_row.setObjectName("filterRow")
        self.filter_row.setFixedHeight(46)
        row = QHBoxLayout(self.filter_row)
        row.setContentsMargins(18, 4, 18, 4)
        row.setSpacing(8)
        self.brand_button = MetaButton(owner, lambda: self.brand_popover.show_for_button())
        self.tag_button = MetaButton(owner, lambda: self.tag_popover.show_for_button())
        self.filter_row_labels = []
        for label, button in (('品牌', self.brand_button), ('标签', self.tag_button)):
            word = QLabel(label)
            word.setFont(font('body', 11))
            word.setStyleSheet(f"color:{owner.theme.roles['sub']}; background:transparent")
            self.filter_row_labels.append(word)
            row.addWidget(word)
            row.addWidget(button)
        self.filter_row_sep = QFrame()
        self.filter_row_sep.setFrameShape(QFrame.Shape.VLine)
        self.filter_row_sep.setStyleSheet(f"color:{owner.theme.roles['line']}")
        row.addWidget(self.filter_row_sep)
        self.state_buttons = {}
        for label, name in STATE_CHIPS:
            b = GhostButton(owner, label, lambda checked=False, n=name: self._toggle_state(n))
            self.state_buttons[name] = b
            row.addWidget(b)
        row.addStretch(1)
        self.filter_row.hide()
        ml.addWidget(self.filter_row)
        self.cond_bar = ConditionBar(owner)
        self.cond_bar.setFixedHeight(34)
        self.cond_layout = FlowLayout(self.cond_bar)
        self.cond_layout.setContentsMargins(12, 5, 8, 5)
        ml.addWidget(self.cond_bar)
        shelf = QWidget()
        self.shelf = shelf
        sl = QVBoxLayout(shelf)
        sl.setContentsMargins(14, 6, 14, 16)
        sl.setSpacing(6)
        self.archive_hint = ArchiveSearchHint(owner, self._jump_to_archives_search, shelf)
        sl.addWidget(self.archive_hint)
        self.view = ShelfView(self)
        self.view.setModel(self.model)
        delegate = CoverDelegate(self)
        init_aspect = owner.settings.data.get("wall_aspect", "portrait") if hasattr(owner, "settings") else "portrait"
        delegate.aspect_mode = "wide" if init_aspect == "wide" else "portrait"
        self.aspect_toggle.sync(delegate.aspect_mode)
        self.view.setItemDelegate(delegate)
        self.view.setViewMode(QListView.ViewMode.IconMode)
        self.view.setResizeMode(QListView.ResizeMode.Adjust)
        self.view.setMovement(QListView.Movement.Static)
        self.view.setUniformItemSizes(True)
        self.view.setGridSize(QSize(172, 292))
        self.view.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.view.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self.context_menu)
        self.view.selectionModel().selectionChanged.connect(self.selection_changed)
        sl.addWidget(self.view, 1)
        self.empty_state = EmptyState(owner, self)
        self.empty = self.empty_state.label  # legacy text probe; the new label is a QLabel too
        self.empty_image = QLabel()
        self.empty_image.hide()
        sl.addWidget(self.empty_image)
        sl.addWidget(self.empty_state, 1, Qt.AlignmentFlag.AlignCenter)
        self.selection_bar = SelectionBar(owner)
        self.selection_bar.buttons["找资料"].clicked.connect(self._selection_find)
        self.selection_bar.buttons["隐藏"].clicked.connect(self.hide_selected)
        self.selection_bar.buttons["检查文件"].clicked.connect(self.check_selected)
        self.selection_bar.buttons["取消"].clicked.connect(self.view.clearSelection)
        self.stack = QHBoxLayout()
        self.stack.setContentsMargins(0, 0, 0, 0)
        self.stack.addStretch(1)
        self.stack.addWidget(self.selection_bar)
        self.stack.addStretch(1)
        sl.addLayout(self.stack)
        ml.addWidget(shelf, 1)
        self.detail = Detail(owner, self)
        self._build_sidebar()
        wall_lay.addWidget(self.sidebar)
        wall_lay.addWidget(main, 1)
        self.pages.addWidget(wall_page)
        self.pages.addWidget(self.detail)
        lay.addWidget(self.pages, 1)
        self.search = QLineEdit()
        self.search.textChanged.connect(self._search_changed)
        self.search.textChanged.connect(self.apply_filter)
        self.search.returnPressed.connect(self._focus_view)
        self.shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        self.shortcut.activated.connect(self.search.setFocus)
        self.search_esc_shortcut = QShortcut(QKeySequence("Escape"), self.search)
        self.search_esc_shortcut.activated.connect(self._clear_search)
        self.brand_popover = MetaPopover(self, 'brand')
        self.tag_popover = MetaPopover(self, 'tag')
        self._update_filter_controls()
        QTimer.singleShot(0, self.update_grid)

    # -------------------------------------------------------------- pages
    def detail_open(self):
        return self.pages.currentIndex() == 1

    def open_detail(self, wid=None, *, push_history=False):
        if wid is None:
            current = self.view.currentIndex()
            w = current.data(Qt.ItemDataRole.UserRole) if current.isValid() else None
            if w is None:
                return
            wid = w.id
        if wid in self.details:
            if push_history and self.detail_open() and self.detail.work is not None and self.detail.work.id != wid:
                self._detail_history.append(self.detail.work.id)
            elif not push_history:
                self._detail_history.clear()
            summary = next((w for w in self.works if w.id == wid), None)
            aggregate = summary.availability if summary is not None else "unknown"
            # Make the detail page current first: set_work uses detail_open() to
            # decide whether this is a real detail visit (not a startup refresh).
            self.pages.setCurrentIndex(1)
            self.detail.back_button.setText("← 返回上一部" if self._detail_history else "← 返回")
            self.detail.set_work(self.details[wid], aggregate)
            self.detail.update_start()  # re-assert 46px height after the page re-polish

    def back_detail(self):
        while self._detail_history:
            prev_id = self._detail_history.pop()
            if prev_id in self.details:
                summary = next((w for w in self.works if w.id == prev_id), None)
                aggregate = summary.availability if summary is not None else "unknown"
                self.pages.setCurrentIndex(1)
                self.detail.back_button.setText("← 返回上一部" if self._detail_history else "← 返回")
                self.detail.set_work(self.details[prev_id], aggregate)
                self.detail.update_start()
                return
        self.close_detail()

    def close_detail(self):
        self._detail_history.clear()
        self.detail.back_button.setText("← 返回")
        self.pages.setCurrentIndex(0)

    def request_work_check(self, work_id):
        """Queue a quiet availability check for the work now shown in detail.

        Returns True when a background check was actually started.  Busy and
        read-only libraries are skipped, and the same work is not checked more
        than once per WORK_CHECK_INTERVAL seconds.
        """
        if not self.detail_open() or not self.writable():
            return False
        owner = self.owner
        if owner.busy or owner.screenshot_mode or getattr(owner, "closing", False):
            return False
        now = time.monotonic()
        if now - self._file_check_at.get(work_id, -float("inf")) < WORK_CHECK_INTERVAL:
            return False
        started = owner.check_work_files(
            work_id, lambda states, wid=work_id: self.apply_work_check(wid, states))
        if started:
            self._file_check_at[work_id] = now
        return bool(started)

    def apply_work_check(self, work_id, states):
        """Fold a background result into one card and the open detail page."""
        detail = self.details.get(work_id)
        if detail is None:
            return
        copies = tuple(replace(copy, availability=states[copy.id]) if copy.id in states else copy
                       for copy in detail.copies)
        detail = replace(detail, copies=copies)
        self.details[work_id] = detail
        aggregate = repo.availability_of(copy.availability for copy in copies)
        summary = next((w for w in self.works if w.id == work_id), None)
        if summary is not None:
            summary = replace(summary, availability=aggregate)
            self.works = [summary if w.id == work_id else w for w in self.works]
            for row, w in enumerate(self.model.works):
                if w.id == work_id:
                    self.model.works[row] = summary
                    index = self.model.index(row, 0)
                    self.model.dataChanged.emit(index, index, [])
                    break
            self.counts = filter_counts(self.works, self.metas)
            self.segment_counts = segment_counts(self.works, self.links, self.playtimes)
            self._refresh_sidebar()
        if self.detail.work is not None and self.detail.work.id == work_id:
            self.detail.set_work(detail, aggregate)
        self.view.viewport().update()

    def keyPressEvent(self, event):
        if self.detail_open() and event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Backspace):
            self.close_detail()
            event.accept()
            return
        super().keyPressEvent(event)

    # -------------------------------------------------------------- sidebar
    def _build_sidebar(self):
        self.sidebar = SidebarWidget(self.owner)
        self.sidebar.setObjectName("wallSidebar")
        self.sidebar.setFixedWidth(200)
        lay = QVBoxLayout(self.sidebar)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(6)

        self.resume_card = MiniResumeCard(self, self.sidebar)
        lay.addWidget(self.resume_card)

        self.sidebar_section_labels = []

        def section(text):
            label = QLabel(text)
            label.setFont(font("body", 10.5))
            label.setStyleSheet(f"color:{self.owner.theme.roles['faint']}; background:transparent; padding-left:4px;")
            self.sidebar_section_labels.append(label)
            lay.addWidget(label)

        section("分类")
        cat_box = QWidget()
        cat_lay = QVBoxLayout(cat_box)
        cat_lay.setContentsMargins(0, 0, 0, 0)
        cat_lay.setSpacing(2)
        cat_icons = {"全部": "all", "日系": "jp", "同人": "doujin", "欧美": "west", "其他": "other", "未分类": "other"}
        self.category_buttons = {}
        for key in ("全部", *shelf.CATEGORIES, "未分类"):
            b = SideButton(self.owner, key, icon_kind=cat_icons.get(key, "other"))
            b.clicked.connect(lambda checked=False, n=key: self.set_category_filter(n))
            self.category_buttons[key] = b
            cat_lay.addWidget(b)
        lay.addWidget(cat_box)

        section("状态")
        self.status_buttons = {}
        dots = {"想玩": "status_want", "在玩": "status_playing", "玩过": "status_done",
                "不玩了": "status_dropped", "未标记": "line"}
        tile_grid_holder = QWidget()
        tile_grid = QGridLayout(tile_grid_holder)
        tile_grid.setContentsMargins(0, 0, 0, 0)
        tile_grid.setSpacing(5)
        for idx, key in enumerate(shelf.STATUSES):
            b = StatusTileButton(self.owner, key, dots[key])
            b.clicked.connect(lambda checked=False, n=key: self._status_button_clicked(n))
            self.status_buttons[key] = b
            tile_grid.addWidget(b, idx // 2, idx % 2)
        lay.addWidget(tile_grid_holder)
        unmarked = SideButton(self.owner, "未标记", dot_role=dots["未标记"], compact=True)
        unmarked.clicked.connect(lambda checked=False, n="未标记": self._status_button_clicked(n))
        self.status_buttons["未标记"] = unmarked
        lay.addWidget(unmarked)

        section("位置")
        self.loc_chip_flow = ChipFlow(180, spacing=5)
        self.location_buttons = {}
        for key in ("全部", *storage.LOCATIONS):
            b = LocationChip(self.owner, key, parent=self.loc_chip_flow)
            b.clicked.connect(lambda checked=False, n=key: self.set_location_filter(n))
            self.location_buttons[key] = b
            self.loc_chip_flow.flow.addWidget(b)
        self.loc_chip_flow.update_height()
        lay.addWidget(self.loc_chip_flow)

        self.folder_box = ChipFlow(180, spacing=5)
        self.folder_layout = self.folder_box.flow
        lay.addWidget(self.folder_box)
        lay.addStretch(1)
        self.shiori_bookplate = ShioriBookplate(self.owner, self.sidebar)
        lay.addWidget(self.shiori_bookplate)

    def _status_button_clicked(self, name):
        self.set_status_filter("全部" if self.status_name == name else name)

    def category_of(self, work_id):
        row = self.shelves.get(work_id)
        if row is not None and row.category:
            return row.category
        detail = self.details.get(work_id)
        if detail is not None:
            for cp in detail.copies:
                guess = shelf.guess_category(cp.path)
                if guess:
                    return guess
        return None

    def status_of(self, work_id):
        row = self.shelves.get(work_id)
        return row.status if row is not None else None

    def _refresh_sidebar(self):
        visible = [w for w in self.works if not w.hidden and not is_packed_only(w)]
        cats = [self.category_of(w.id) for w in visible]
        stats = [self.status_of(w.id) for w in visible]
        locs = [self.location_of(w.id) for w in visible]
        self._sync_folder_buttons()
        folder_counts = {sid: 0 for sid in self.sources}
        for work in visible:
            for sid in self.work_folders(work.id):
                if sid in folder_counts:
                    folder_counts[sid] += 1
        self.category_buttons["全部"].set_count(len(visible))
        for key in shelf.CATEGORIES:
            self.category_buttons[key].set_count(cats.count(key))
        uncategorized = sum(c is None for c in cats)
        self.category_buttons["未分类"].set_count(uncategorized)
        self.category_buttons["未分类"].setVisible(uncategorized > 0)
        for key in shelf.STATUSES:
            self.status_buttons[key].set_count(stats.count(key))
        self.status_buttons["未标记"].set_count(sum(s is None for s in stats))
        self.location_buttons["全部"].set_count(sum(location != "已删除" for location in locs))
        for key in storage.LOCATIONS:
            self.location_buttons[key].set_count(locs.count(key))
        self.loc_chip_flow.update_height()
        for sid, b in self.folder_buttons.items():
            b.set_count(folder_counts.get(sid, 0))
        self.folder_box.update_height()
        for key, b in self.category_buttons.items():
            b.setChecked(key == self.category_name)
        for key, b in self.status_buttons.items():
            b.setChecked(key == self.status_name)
        for key, b in self.location_buttons.items():
            b.setChecked(key == self.location_name)
        self._refresh_resume_and_bookplate(visible)

    def _refresh_resume_and_bookplate(self, visible):
        playing = [w for w in visible if self.status_of(w.id) == "在玩"]
        pool = playing or [w for w in visible if w.id in self.playtimes and self.playtimes[w.id].total_seconds]
        resume = None
        if pool:
            resume = max(
                pool,
                key=lambda w: (
                    _last_played_instant(self.playtimes[w.id]) if w.id in self.playtimes else datetime.min.replace(tzinfo=timezone.utc),
                    w.id,
                ),
            )
        if resume is not None:
            pt = self.playtimes.get(resume.id)
            dur = play.format_duration(pt.total_seconds) if pt and pt.total_seconds else ""
            if dur:
                dur = dur.replace(" 小时 ", "h").replace(" 小时", "h").replace(" 分钟", "m").replace(" 秒", "s").replace(" ", "")
            rec = Detail.short_date(local_played_date(pt)) if pt else ""
            sub = " · ".join(x for x in (dur, rec) if x and x != "—") or self.byline(resume)
            self.resume_card.set_work(resume, sub)
        else:
            self.resume_card.set_work(None)
        bound = sum(bool(self.links.get(w.id)) for w in visible)
        self.shiori_bookplate.set_counts(bound, len(visible))

    def set_category_filter(self, name):
        self.category_name = name
        self._refresh_sidebar()
        self.apply_filter()

    def set_status_filter(self, name):
        self.status_name = name
        self._refresh_sidebar()
        self.apply_filter()

    def _sync_folder_buttons(self):
        """Rebuild the per-game-folder entries under 位置."""
        if not hasattr(self, "folder_layout"):
            return
        clear_layout(self.folder_layout)
        self.folder_buttons = {}
        if self.location_name.startswith("folder:"):
            try:
                selected = int(self.location_name.split(":", 1)[1])
            except ValueError:
                selected = None
            if selected not in self.sources:
                self.location_name = "全部"
        for source in sorted(self.sources.values(), key=lambda item: item.id):
            label = (source.label or "").strip() or source_path_tail(source.path, 2)
            if not label:
                label = source_short_name(source)
            button = LocationChip(self.owner, label, parent=self.folder_box)
            key = folder_key(source.id)
            button.clicked.connect(lambda checked=False, n=key: self.set_location_filter(n))
            self.folder_layout.addWidget(button)
            self.folder_buttons[source.id] = button
        self.folder_box.update_height()
        self.folder_box.setVisible(bool(self.folder_buttons))

    def _copy_folder_ids(self, copy) -> set[int]:
        stored = self.copy_storage.get(copy.id)
        if stored is not None and stored.location != "常用":
            return set()
        ids = set()
        if copy.source_id in self.sources:
            ids.add(copy.source_id)
        try:
            key = storage._key(copy.path)
        except Exception:  # noqa: BLE001 - a malformed legacy path just has no folder
            return ids
        for source in self.sources.values():
            try:
                root = storage._key(source.path)
            except Exception:  # noqa: BLE001
                continue
            if key == root or storage._is_parent(root, key):
                ids.add(source.id)
        return ids

    def work_folders(self, work_id) -> set[int]:
        detail = self.details.get(work_id)
        if detail is None:
            return set()
        out = set()
        for copy in detail.copies:
            out.update(self._copy_folder_ids(copy))
        return out

    def folder_badge(self, work_id) -> str | None:
        detail = self.details.get(work_id)
        if detail is None:
            return None
        return folder_badge_text(detail.copies, self.sources, self.copy_storage)

    def copy_folder_name(self, copy) -> str:
        source = self.sources.get(copy.source_id)
        if source is not None:
            return source_display_name(source)
        letter = _drive_letter(copy.path)
        return letter or str(copy.path)

    def set_location_filter(self, name):
        if name not in ("全部", *storage.LOCATIONS):
            if not name.startswith("folder:"):
                raise ValueError(name)
            try:
                source_id = int(name.split(":", 1)[1])
            except ValueError as error:
                raise ValueError(name) from error
            if source_id not in self.sources:
                raise ValueError(name)
        self.location_name = name
        self._refresh_sidebar()
        self.apply_filter()

    def location_of(self, work_id):
        return self.locations.get(work_id, "常用")

    # -------------------------------------------------------------- helpers
    def _focus_view(self):
        if self.model.works:
            self.view.setFocus()
            if not self.view.currentIndex().isValid():
                self.view.setCurrentIndex(self.model.index(0, 0))
                self.detail.set_work(self.details[self.model.works[0].id], self.model.works[0].availability)

    def _clear_search(self):
        if self.detail_open():
            self.close_detail()
            return
        if self.search.text():
            self.search.clear()
        self.view.setFocus()

    def _search_changed(self, _text):
        if self.detail_open():
            self.close_detail()

    def writable(self):
        return bool(self.owner.lib and not self.owner.lib.readonly)

    def _toggle_filter_row(self):
        self.filter_row.setVisible(not self.filter_row.isVisible())
        self._update_filter_controls()

    def _toggle_state(self, name):
        self.set_filter("全部" if self.filter_name == name else name)

    def _selection_find(self):
        self.owner.start_batch(self.selected_ids())

    def _start_batch(self):
        if self.owner.lib and self.owner.lib.readonly:
            self.owner.notify('只读打开的库不能批量绑定')
            return
        self.owner.start_batch(None)

    def quick_play_work(self, wid: int):
        if wid not in self.details:
            return
        self.owner.start_game(wid, None)

    def set_wall_aspect(self, mode: str):
        mode = "wide" if mode == "wide" else "portrait"
        delegate = self.view.itemDelegate()
        if delegate.aspect_mode != mode:
            delegate.aspect_mode = mode
            self.aspect_toggle.sync(mode)
            self.update_grid()
            self.view.viewport().update()
            if not self.owner.screenshot_mode and hasattr(self.owner, "settings"):
                self.owner.settings.data["wall_aspect"] = mode
                try:
                    self.owner.settings.save()
                except OSError:
                    pass

    def apply_theme(self):
        t = self.owner.theme.roles
        if hasattr(self, "view_title"):
            self.view_title.setFont(font("editorial", 17, True))
            self.view_title.setStyleSheet(f"color:{t['ink']}; background:transparent")
        for lbl in getattr(self, "sidebar_section_labels", ()):
            lbl.setStyleSheet(f"color:{t['faint']}; background:transparent; padding-left:4px;")
        for lbl in getattr(self, "filter_row_labels", ()):
            lbl.setStyleSheet(f"color:{t['sub']}; background:transparent")
        if hasattr(self, "filter_row_sep"):
            self.filter_row_sep.setStyleSheet(f"color:{t['line']}")
        if hasattr(self, "aspect_toggle"):
            self.aspect_toggle.sync(self.view.itemDelegate().aspect_mode)
        if hasattr(self, "shiori_bookplate"):
            self.shiori_bookplate.setVisible(self.owner.show_mascot)
            self.shiori_bookplate.update()
        if hasattr(self, "archive_hint"):
            self.archive_hint.update()
        self._update_filter_controls()

    def update_grid(self):
        delegate = self.view.itemDelegate()
        min_w, max_w = delegate.min_w(), delegate.max_w()
        # IconMode can reserve scrollbar width even before the scrollbar appears.
        scrollbar = self.view.verticalScrollBar().sizeHint().width()
        available = min(self.view.viewport().width(), self.view.maximumViewportSize().width() - scrollbar) - 4
        if available < min_w:
            return
        columns = max(2, available // (min_w + delegate.GAP_X))
        card_w = available // columns - delegate.GAP_X
        while card_w > max_w:
            columns += 1
            card_w = available // columns - delegate.GAP_X
        delegate.card_width = max(min_w, card_w)
        height = delegate.card_height()
        self.view.setGridSize(QSize(delegate.card_width + delegate.GAP_X,
                                    height + delegate.GAP_Y))

    def condition_count(self):
        n = sum(len(v) for v in self._meta_order.values())
        if self.filter_name in FILTERS and self.filter_name != "全部":
            n += 1
        return n

    def _update_filter_controls(self):
        if hasattr(self, "view_title"):
            title = self.status_name if self.status_name != "全部" else (
                "全部蔵書" if self.category_name == "全部" else self.category_name
            )
            self.view_title.setText(title)
            self.view_title.setStyleSheet(f"color:{self.owner.theme.roles['ink']}; background:transparent")
        for name, b in self.segment_bar.buttons.items():
            display = "缺资料" if name == "未绑定" else name
            b.set_label(f"{display} {self.segment_counts.get(name, 0)}")
            b.setChecked(name == self.filter_name)
            b.update()
        n = self.condition_count()
        self.filter_button.setText("筛选" if n == 0 else f"筛选 · {n}")
        self.batch_link.setVisible(self.filter_name == "未绑定" and self.writable())
        self.batch_link.setEnabled(self.writable())
        self.order.setEnabled(self.filter_name != "最近玩")
        self.order_dir.setEnabled(self.filter_name != "最近玩")
        for name, b in self.state_buttons.items():
            b.highlight = self.filter_name == name
            b.update()
        self.order.setStyleSheet(f"QComboBox {{ background:transparent; color:{self.owner.theme.roles['sub']}; "
                                 f"border:0; padding:0 22px 0 8px; font-size:12.5px; }} "
                                 f"QComboBox:disabled {{ color:{self.owner.theme.roles['faint']}; }}")

    def _sync_meta_filter(self):
        self.meta_filter = meta.MetaFilter(**{k: frozenset(v) for k, v in self._meta_order.items()})

    def set_data(self, projection, select=None):
        old_brands = {i: (b.name, b.aliases) for i, b in self.brands.items()}
        old_tags = {i: (t.name, t.group_id) for i, t in self.tags.items()}
        old_groups = self.groups
        self.works, self.details, images, source_list = projection[:4]
        self.sources = {source.id: source for source in source_list}
        self.playtimes = projection[4] if len(projection) > 4 else {}
        self.metas = projection[5] if len(projection) > 5 else {}
        self.brands = {b.id: b for b in projection[6]} if len(projection) > 6 else {}
        self.tags = {t.id: t for t in projection[7]} if len(projection) > 7 else {}
        self.groups = projection[8] if len(projection) > 8 else []
        self.titles = projection[10] if len(projection) > 10 else {}
        self.links = projection[11] if len(projection) > 11 else {}
        self.infos = projection[12] if len(projection) > 12 else {}
        self.shelves = projection[13] if len(projection) > 13 else {}
        self.discover = projection[14] if len(projection) > 14 else recommend.empty_snapshot()
        self.routes = projection[15] if len(projection) > 15 else {}
        self.copy_storage = projection[16] if len(projection) > 16 else {}
        self.copy_translations = projection[17] if len(projection) > 17 else {}
        self.locations = projection[18] if len(projection) > 18 else {}
        self.rec_index = projection[19] if len(projection) > 19 else None
        self.copy_archives = projection[20] if len(projection) > 20 else {}
        self.engine_cache = {}
        self.engine_pending = set()
        self.decided_keys = {t.text_key for t in projection[9] if t.decided is not None} if len(projection) > 9 else set()
        for key in self._meta_order:
            valid = (set(self.brands) | {meta.NO_BRAND}) if key.startswith('brands') else set(self.tags)
            self._meta_order[key] = [i for i in self._meta_order[key] if i in valid]
        self._sync_meta_filter()
        self.search_texts = {}
        for w in self.works:
            wm = self.metas.get(w.id, meta.WorkMeta(w.id, (), ()))
            names = [n for i in wm.brand_ids if i in self.brands for n in (self.brands[i].name, *self.brands[i].aliases)]
            names += [self.tags[i].name for i in wm.tag_ids if i in self.tags]
            self.search_texts[w.id] = '\n'.join((w.title, w.developer, self.details[w.id].notes,
                                                 *names, *self.titles.get(w.id, ()))).casefold()
        self.cache.load(self.works, images)
        self.counts = filter_counts(self.works, self.metas)
        self.segment_counts = segment_counts(self.works, self.links, self.playtimes)
        self._refresh_sidebar()
        if select in self.details and self.details[select].hidden:
            self.filter_name = "隐藏"
        self.apply_filter()
        if self.brand_popover.isVisible() and old_brands != {i: (b.name, b.aliases) for i, b in self.brands.items()}:
            self.brand_popover.rebuild()
        if self.tag_popover.isVisible() and (old_tags != {i: (t.name, t.group_id) for i, t in self.tags.items()} or old_groups != self.groups):
            self.tag_popover.rebuild()
        self.select_work(select)

    def select_work(self, wid=None):
        for i, w in enumerate(self.model.works):
            if wid is None or w.id == wid:
                self.view.setCurrentIndex(self.model.index(i, 0))
                self.view.scrollTo(self.model.index(i, 0))
                self.detail.set_work(self.details[w.id], w.availability)
                return
        if wid is not None and wid in self.details:
            # A deleted work is no longer on the wall, but an open detail page
            # must stay where it is and refresh to the "已删除" state.
            summary = next((w for w in self.works if w.id == wid), None)
            self.detail.set_work(self.details[wid], summary.availability if summary is not None else "unknown")
            return
        self.detail.set_work(None)

    def set_filter(self, name):
        if name not in FILTERS and name not in SEGMENTS:
            raise ValueError(name)
        self.filter_name = name
        self.apply_filter()
        self.select_work()

    def _jump_to_archives_search(self):
        if hasattr(self.owner, "show_archives"):
            if hasattr(self.owner, "archives_page"):
                self.owner.archives_page.set_segment("packed_only")
            self.owner.show_archives(self.search.text())

    def apply_filter(self, *args):
        raw_query = self.search.text()
        query = raw_query.casefold()
        links = self.links
        playtimes = self.playtimes
        if self.filter_name == "未绑定":
            base_filter = lambda w: not w.hidden and not is_packed_only(w) and not links.get(w.id)
        elif self.filter_name == "最近玩":
            base_filter = lambda w: not w.hidden and not is_packed_only(w) and _played_recently(playtimes.get(w.id))
        else:
            base_filter = lambda w: matches_filter(w, self.filter_name, self.metas, self.links)
        def shelf_ok(w):
            cat = self.category_of(w.id)
            st = self.status_of(w.id)
            if self.category_name == "未分类":
                if cat is not None:
                    return False
            elif self.category_name != "全部" and cat != self.category_name:
                return False
            if self.status_name == "未标记":
                if st is not None:
                    return False
            elif self.status_name != "全部" and st != self.status_name:
                return False
            return True
        def location_ok(w):
            location = self.location_of(w.id)
            if self.location_name == "全部":
                return location != "已删除"
            if self.location_name.startswith("folder:"):
                return int(self.location_name.split(":", 1)[1]) in self.work_folders(w.id)
            return location == self.location_name

        wall_works = [w for w in self.works if not is_packed_only(w)]
        base = [w for w in wall_works if base_filter(w) and shelf_ok(w) and location_ok(w) and
                (not query or query in self.search_texts.get(w.id, ''))]
        bc, tc = meta.facet_counts((self.metas.get(w.id, meta.WorkMeta(w.id, (), ())) for w in base), self.meta_filter)
        self.brand_popover.refresh(bc)
        self.tag_popover.refresh(tc)
        self.update_conditions()
        works = [w for w in base if meta.matches(self.metas.get(w.id, meta.WorkMeta(w.id, (), ())), self.meta_filter)]
        if self.filter_name == "最近玩":
            works.sort(key=lambda w: (_last_played_instant(playtimes[w.id]), w.id), reverse=True)
        elif self.order.currentIndex() == 2 and self.filter_name != "隐藏":
            works.sort(key=lambda w: w.id, reverse=True)
            works.sort(key=lambda w: (local_played_date(playtimes[w.id]) if w.id in playtimes else "") or "",
                       reverse=True)
        else:
            works.sort(key=(lambda w: w.title.casefold()) if self.order.currentIndex() else (lambda w: (w.added_at, w.id)))
        if self.filter_name != "最近玩":
            if self.order.currentIndex() == 2 and self.filter_name != "隐藏":
                if not self.order_desc:
                    works.reverse()
            elif self.order_desc:
                works.reverse()
        self.model.reset(works)
        if raw_query.strip():
            q_fold = raw_query.strip().casefold()
            packed_matches = 0
            for w in self.works:
                if w.hidden or not is_packed_only(w) or self.location_of(w.id) == "已删除":
                    continue
                if q_fold in self.search_texts.get(w.id, ""):
                    packed_matches += 1
                    continue
                detail = self.details.get(w.id)
                if detail and any(
                    q_fold in re.split(r"[\\/]", cp.path)[-1].casefold()
                    for cp in detail.copies
                    if cp.kind == "archive"
                ):
                    packed_matches += 1
            if packed_matches:
                self.archive_hint.setText(f"还有 {packed_matches} 部只有压缩包，在「压缩包」页")
                self.archive_hint.show()
            else:
                self.archive_hint.hide()
        else:
            self.archive_hint.hide()
        empty_library = not self.works
        self.empty_state.set_state(empty_library, not works and not empty_library)
        self.view.setVisible(bool(works))
        self._update_filter_controls()
        self.selection_bar.hide()
        self.detail.set_work(None)
        self.select_work()
        self.update_grid()

    def byline(self, work):
        if not work:
            return ''
        names = [self.brands[i].name for i in self.metas.get(work.id, meta.WorkMeta(work.id, (), ())).brand_ids
                 if i in self.brands]
        return '、'.join(names) or work.developer or '社团未整理'

    def meta_state(self, kind, item_id):
        prefix = 'brands' if kind == 'brand' else 'tags'
        return 'in' if item_id in self._meta_order[prefix + '_in'] else 'out' if item_id in self._meta_order[prefix + '_out'] else 'off'

    def set_meta_state(self, kind, item_id, state):
        if kind not in ('brand', 'tag') or state not in ('in', 'out', 'off'):
            raise ValueError('Unknown metadata state')
        valid = (set(self.brands) | {meta.NO_BRAND}) if kind == 'brand' else set(self.tags)
        if item_id not in valid:
            return
        if self.meta_state(kind, item_id) == state:
            return
        prefix = 'brands' if kind == 'brand' else 'tags'
        for suffix in ('in', 'out'):
            values = self._meta_order[prefix + '_' + suffix]
            if item_id in values:
                values.remove(item_id)
        if state != 'off':
            self._meta_order[prefix + '_' + state].append(item_id)
        self._sync_meta_filter()
        self.apply_filter()

    def cycle_meta(self, kind, item_id):
        self.set_meta_state(kind, item_id, {'off': 'in', 'in': 'out', 'out': 'off'}[self.meta_state(kind, item_id)])

    def focus_meta(self, kind: str, item_id: int) -> None:
        """Reset all filters to default and filter exclusively by one brand or tag."""
        if kind not in ('brand', 'tag'):
            raise ValueError(f'Unknown metadata kind: {kind!r}')
        valid = (set(self.brands) | {meta.NO_BRAND}) if kind == 'brand' else set(self.tags)
        if item_id not in valid:
            return
        was_blocked = self.search.blockSignals(True)
        try:
            self.search.clear()
        finally:
            self.search.blockSignals(was_blocked)
        self.filter_name = "全部"
        self.category_name = "全部"
        self.status_name = "全部"
        self.location_name = "全部"
        for key in self._meta_order:
            self._meta_order[key] = []
        prefix = 'brands' if kind == 'brand' else 'tags'
        self._meta_order[prefix + '_in'] = [item_id]
        self._sync_meta_filter()
        self._refresh_sidebar()
        if self.detail_open():
            self.close_detail()
        self.apply_filter()

    def clear_meta_filter(self):
        for key in self._meta_order:
            self._meta_order[key] = []
        self._sync_meta_filter()
        self.apply_filter()

    def _order_changed(self, index):
        self.order_desc = index != 1
        self._sync_order_dir()
        self.apply_filter()

    def _flip_order(self):
        self.order_desc = not self.order_desc
        self._sync_order_dir()
        self.apply_filter()

    def _sync_order_dir(self):
        title = self.order.currentIndex() == 1
        if title:
            text, tip = ("↑", "Z→A，点一下改成 A→Z") if self.order_desc else ("↓", "A→Z，点一下改成 Z→A")
        else:
            text, tip = ("↓", "新→旧，点一下改成旧→新") if self.order_desc else ("↑", "旧→新，点一下改成新→旧")
        self.order_dir.setText(text)
        self.order_dir.setToolTip(tip)
        self.order_dir.setAccessibleName("排序方向：" + tip.split("，")[0])

    def visible_work_ids(self):
        return [w.id for w in self.model.works]

    def meta_name(self, kind, item_id):
        if kind == 'brand' and item_id == meta.NO_BRAND:
            return '（无品牌）'
        return (self.brands if kind == 'brand' else self.tags)[item_id].name

    def cond_text(self):
        parts = []
        for kind, label, prefix, joiner in (('brand', '品牌', 'brands', ' 或 '), ('tag', '标签', 'tags', ' 且 ')):
            ins, outs = self._meta_order[prefix + '_in'], self._meta_order[prefix + '_out']
            if not (ins or outs):
                continue
            part = label + ' ' + joiner.join(self.meta_name(kind, i) for i in ins)
            if outs:
                part += (' 不含 ' if ins else '不含 ') + '、'.join(self.meta_name(kind, i) for i in outs)
            parts.append(part)
        return ' · '.join(parts)

    def update_conditions(self):
        clear_layout(self.cond_layout)
        for kind, label, prefix, button in (('brand', '品牌', 'brands', self.brand_button),
                                            ('tag', '标签', 'tags', self.tag_button)):
            ins, outs = self._meta_order[prefix + '_in'], self._meta_order[prefix + '_out']
            button.active = bool(ins or outs)
            button.setText(f'{len(ins) + len(outs)} 个' if ins or outs else '全部')
            button.update()
            for state, ids in (('in', ins), ('out', outs)):
                for item_id in ids:
                    name = ('不含 ' if state == 'out' else '') + self.meta_name(kind, item_id) + ' ✕'
                    self.cond_layout.addWidget(Pill(self.owner, name,
                        lambda checked=False, k=kind, i=item_id: self.set_meta_state(k, i, 'off')))
        if self.filter_name in FILTERS and self.filter_name != "全部":
            self.cond_layout.addWidget(Pill(self.owner, self.filter_name + " ✕",
                                           lambda checked=False: self.set_filter("全部")))
        if not self.meta_filter.is_empty():
            self.cond_layout.addWidget(Pill(self.owner, "清除 ✕", self.clear_meta_filter))
        self.cond_bar.setVisible(bool(self.cond_layout.count() or
                                      (self.filter_name in FILTERS and self.filter_name != "全部")))
        self.cond_bar.setToolTip(self.cond_text())
        self.cond_bar.adjustSize()

    def meta_context(self, kind, item, pos):
        from .metadialogs import metadata_menu
        metadata_menu(self.owner, kind, item, pos)

    def selected_ids(self):
        return [i.data(Qt.ItemDataRole.UserRole).id for i in self.view.selectionModel().selectedIndexes()]

    def selection_changed(self, *args):
        ids = self.selected_ids()
        self.selection_bar.setVisible(len(ids) > 1)
        self.selection_bar.label.setText(f"已选 {len(ids)} 部")
        self.selection_bar.buttons["找资料"].setEnabled(self.writable())
        self.selection_bar.apply_theme()
        if ids:
            current = self.view.currentIndex()
            w = current.data(Qt.ItemDataRole.UserRole) if current.isValid() else None
            if not w or w.id not in ids:
                w = self.view.selectionModel().selectedIndexes()[0].data(Qt.ItemDataRole.UserRole)
            self.detail.set_work(self.details[w.id], w.availability)
        self.view.viewport().update()

    def _style_batch_link(self):
        """Kept for Window.apply_theme(); the link is now a ghost button."""
        self._update_filter_controls()

    def hide_selected(self):
        self.owner.hide_works(self.selected_ids())

    def check_selected(self):
        self.owner.check_files(self.selected_ids())

    def context_menu(self, pos):
        if self.owner.busy or self.owner.screenshot_mode:
            return
        idx = self.view.indexAt(pos)
        if not idx.isValid():
            return
        w = idx.data(Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        menu.addAction("编辑", lambda: self.owner.edit_work(w.id))
        detail = self.details[w.id]
        cp = self.detail.current_copy() if self.detail.work and self.detail.work.id == w.id else next(iter(detail.copies), None)
        opened = menu.addAction("打开目录", lambda: self.owner.open_copy_folder(cp))
        opened.setEnabled(cp is not None)
        launch = menu.addAction("开始游戏", lambda: self.owner.start_game(w.id, cp.id if cp else None))
        settings = menu.addAction("启动设置…", lambda: self.owner.launch_settings(w.id, cp.id if cp else None))
        launch.setEnabled(bool(cp and cp.kind == "folder") and not self.owner.is_work_playing(w.id))
        settings.setEnabled(bool(cp and cp.kind == "folder"))
        menu.addAction("取消隐藏" if w.hidden else "隐藏", lambda: self.owner.hide_works([w.id], not w.hidden))
        menu.addAction("检查文件", lambda: self.owner.check_files([w.id]))
        allowed = self.writable() and not self.owner.screenshot_mode and not self.owner.is_work_playing(w.id)
        locations = [self.copy_storage.get(cp.id) for cp in detail.copies]
        locations = [item.location for item in locations if item is not None]
        cold_action = menu.addAction("冷藏到机械盘…", lambda: self.owner.cold_works([w.id]))
        cold_action.setEnabled(allowed and "常用" in locations)
        restore_action = menu.addAction("搬回常用盘…", lambda: self.owner.restore_works([w.id]))
        restore_action.setEnabled(allowed and "冷藏" in locations)
        move_action = menu.addAction("移到其他游戏目录…", lambda: self.owner.move_works([w.id]))
        move_action.setEnabled(allowed and "常用" in locations)
        delete_action = menu.addAction("删除游戏文件…", lambda: self.owner.delete_work_files([w.id]))
        delete_action.setEnabled(allowed and any(location != "已删除" for location in locations))
        ids = self.selected_ids()
        if len(ids) > 1 and w.id in ids:
            batch_allowed = (
                self.writable()
                and not self.owner.screenshot_mode
                and not any(self.owner.is_work_playing(wid) for wid in ids)
            )
            action = menu.addAction(f"批量找资料（{len(ids)} 部）", lambda chosen=list(ids): self.owner.start_batch(chosen))
            action.setEnabled(not (self.owner.lib and self.owner.lib.readonly))
            batch_cold = menu.addAction(f"冷藏所选（{len(ids)} 部）…",
                                        lambda chosen=list(ids): self.owner.cold_works(chosen))
            batch_cold.setEnabled(batch_allowed and any(self.location_of(wid) == "常用" for wid in ids))
            batch_move = menu.addAction(f"移到其他游戏目录（{len(ids)} 部）…",
                                        lambda chosen=list(ids): self.owner.move_works(chosen))
            batch_move.setEnabled(batch_allowed and any(self.location_of(wid) == "常用" for wid in ids))
            batch_delete = menu.addAction(f"删除所选的游戏文件（{len(ids)} 部）…",
                                          lambda chosen=list(ids): self.owner.delete_work_files(chosen))
            batch_delete.setEnabled(batch_allowed and any(self.location_of(wid) != "已删除" for wid in ids))
        menu.addSeparator()
        menu.addAction("从书架移除…", lambda: self.owner.remove_work(w.id))
        menu.exec(self.view.viewport().mapToGlobal(pos))


class Editor(QtWidgets.QDialog):
    def __init__(self, owner, work, focus_notes=False):
        super().__init__(owner)
        self.owner, self.work = owner, work
        self.lib=owner.lib
        self.cover_changed = False
        self.cover_path = work.cover_path
        self.saving = False
        self.refresh_needed = False
        self.finished.connect(self.closed)
        self.setWindowTitle("编辑作品")
        self.resize(600, 730)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24,20,24,20);layout.setSpacing(9)
        title=QLabel('编辑作品  <small>EDIT</small>'); title.setFont(font('title',18,True)); layout.addWidget(title)
        form = QFormLayout()
        self.title = QLineEdit(work.title)
        page=owner.library_page
        self.brand_input=TokenInput(owner,'brand',page.brands.values())
        self.tag_input=TokenInput(owner,'tag',page.tags.values(),page.groups)
        wm=page.metas.get(work.id,meta.WorkMeta(work.id,(),()))
        self.brand_input.set_ids(wm.brand_ids);self.tag_input.set_ids(wm.tag_ids)
        self.old_developer=QLabel('旧社团文字：'+(work.developer or '无')+'　·　可以填多个')
        self.old_developer.setFont(font('body',11));self.old_developer.setWordWrap(True)
        self.old_developer.setStyleSheet(f"color:{owner.theme.roles['sub']}")
        self._original_tag_ids = set(wm.tag_ids)
        info = page.infos.get(work.id)
        self.summary = QPlainTextEdit(info.summary or '' if info else '')
        self.summary.setFont(font('body',13))
        self.summary.setFixedHeight(88)
        self.summary.setStyleSheet(f"QPlainTextEdit {{background:{owner.theme.roles['card']};color:{owner.theme.roles['ink']};border:1px solid {owner.theme.roles['sakura']};border-radius:12px;padding:7px;}}")
        self._original_summary = self.summary.toPlainText()
        source = info.summary_source if info else None
        clue = '你改过' if source=='user' else f'来自 {records.SITE_LABEL[source]}；改了以后再绑定也不会覆盖' if source else ''
        self.summary_hint = QLabel(clue)
        self.summary_hint.setFont(font('body',11))
        self.summary_hint.setStyleSheet(f"color:{owner.theme.roles['sub']}")
        self.summary_hint.setVisible(bool(clue))
        if owner.lib.schema_version < 4:
            self.summary.clear(); self.summary.setEnabled(False)
        self.notes = QTextEdit(work.notes)
        self.hidden = QCheckBox("在普通书架中隐藏")
        self.hidden.setChecked(work.hidden)
        self.cover_label = QLabel("已有封面" if work.cover_path else "没有封面")
        for key, field in [("书名", self.title), ("品牌", self.brand_input), ("",self.old_developer),
                           ("标签",self.tag_input), ("简介",self.summary), ("",self.summary_hint), ("备注", self.notes), ("隐藏", self.hidden), ("封面", self.cover_label)]:
            form.addRow(key, field)
            label=form.labelForField(field)
            if label:
                label.setFont(font('body',10,True));label.setStyleSheet(f"color:{owner.theme.roles['beni']}")
        layout.addLayout(form)
        row = QHBoxLayout()
        row.addWidget(Button(owner, "选择图片", self.choose_cover))
        row.addWidget(Button(owner, "清除封面", self.clear_cover))
        layout.addLayout(row)
        self.message = QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        row = QHBoxLayout()
        self.cancel_button = Button(owner, "取消", self.reject)
        self.save_button = Button(owner, "保存", self.save, primary=True)
        row.addWidget(self.cancel_button)
        row.addWidget(self.save_button)
        layout.addLayout(row)
        if not owner.lib or owner.lib.readonly:
            self.brand_input.setEnabled(False);self.tag_input.setEnabled(False);self.save_button.setEnabled(False)
        if focus_notes:
            self.notes.setFocus()

    def paintEvent(self,event):
        p=QPainter(self);p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t=self.owner.theme
        rounded(p,QRectF(self.rect()).adjusted(1,1,-1,-1),t.color('card'),18,t.color('white' if t.name=='day' else 'line'),2)
        rounded(p,QRectF(self.rect()).adjusted(6,6,-6,-6),t.color('card',0),14,t.color('sakura'))

    def choose_cover(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择封面", "", "图片 (*.jpg *.jpeg *.png *.webp *.gif)")
        if path:
            self.cover_path, self.cover_changed = path, True
            self.cover_label.setText(path)

    def clear_cover(self):
        self.cover_path, self.cover_changed = None, True
        self.cover_label.setText("保存时清除封面记录（保留文件）")

    def save(self):
        if self.saving:
            return
        if not self.owner.lib or self.owner.lib.readonly:
            self.message.setText('Library is read-only');return
        if self.owner.lib is not self.lib:
            self.message.setText('库已切换，请重新打开编辑作品');return
        if self.owner.busy:
            self.message.setText("后台任务还在进行，请稍后再保存")
            return
        changes = dict(title=self.title.text(), notes=self.notes.toPlainText(), hidden=self.hidden.isChecked())
        if not changes["title"].strip():
            self.message.setText("书名不能为空")
            return
        self.saving = True
        self.save_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        revision, cover_changed, image = self.work.revision, self.cover_changed, self.cover_path
        brands,tags=self.brand_input.ids(),self.tag_input.ids()
        lib=self.owner.lib
        work_id=self.work.id
        summary=self.summary.toPlainText()
        original_tags=set(self._original_tag_ids)
        self._pending_brands=[v[1] for v in brands if isinstance(v,tuple)]
        self._pending_tags=[v[1] for v in tags if isinstance(v,tuple)]
        def task(cancel):
            with lib.transaction():
                w = repo.edit_work(lib, work_id, revision, **changes)
                bs=[v if isinstance(v,int) else meta.create_brand(lib,v[1]) for v in brands]
                ts=[v if isinstance(v,int) else meta.create_tag(lib,v[1],v[2]) for v in tags]
                current=meta.set_work_meta(lib,w.id,w.revision,bs,ts)
                if lib.schema_version >= 4:
                    if summary != self._original_summary: binding.set_summary(lib,w.id,summary)
                    binding.block_tags(lib,w.id,original_tags-set(ts))
                    binding.unblock_tags(lib,w.id,set(ts)-original_tags)
                if cover_changed:
                    return repo.set_cover(lib,w.id,current,image)
                return repo.get_work(lib,w.id)
        try:
            self.owner.run_job("保存作品", task, self.saved, self.failed, cancellable=False, writes_library=True)
        except Exception as error:
            self.failed(error)

    def saved(self, work):
        self.saving = False
        self.work = work
        self.refresh_needed = True
        self.accept()

    def closed(self, result):
        if self.refresh_needed:
            self.refresh_needed = False
            self.owner.reload_after_editor(self.work.id)

    def failed(self, error):
        self.saving = False
        self.save_button.setEnabled(True)
        self.cancel_button.setEnabled(True)
        if isinstance(error, WriteConflict):
            self.refresh_needed = True
            self.message.setText("这部作品刚被别处改过，已重新载入")
            lib=self.owner.lib
            def read(cancel):
                return repo.get_work(lib,self.work.id),meta.list_work_meta(lib),meta.list_brands(lib),meta.list_tags(lib),binding.get_info(lib,self.work.id)
            def missing(err):
                self.message.setText("这部作品已从书架移除，无法继续编辑")
                self.save_button.setEnabled(False)
            def loaded(data):
                self.work,wm,brands,tags,info=data
                self.summary.setPlainText(info.summary or "")
                self._original_summary=self.summary.toPlainText()
                self._original_tag_ids=set(wm[self.work.id].tag_ids)
                self.title.setText(self.work.title)
                self.notes.setPlainText(self.work.notes)
                self.hidden.setChecked(self.work.hidden)
                self.brand_input.set_items(brands);self.tag_input.set_items(tags)
                self.brand_input.set_ids(wm[self.work.id].brand_ids);self.tag_input.set_ids(wm[self.work.id].tag_ids)
                self.old_developer.setText('旧社团文字：'+(self.work.developer or '无')+'　·　可以填多个')
                self.cover_path, self.cover_changed = self.work.cover_path, False
                self.cover_label.setText(self.cover_path or "没有封面")
            self.owner.run_job('重新载入编辑作品',read,loaded,missing,cancellable=False)
        elif isinstance(error,DuplicateName):
            lib=self.owner.lib
            def loaded(data):
                brands,tags=data
                self.brand_input.set_items(brands);self.tag_input.set_items(tags)
                brand_keys={meta.name_key(n) for b in brands for n in (b.name,*b.aliases)}
                tag_keys={meta.name_key(t.name) for t in tags}
                name=(next((n for n in self._pending_brands if meta.name_key(n) in brand_keys),None)
                      or next((n for n in self._pending_tags if meta.name_key(n) in tag_keys),None) or '这个名字')
                self.message.setText(f'「{name}」已经有了，请从候选里选')
            self.message.setText('这个名字已经有了，请从候选里选')
            self.owner.run_job('重新载入品牌和标签',lambda cancel:(meta.list_brands(lib),meta.list_tags(lib)),loaded,
                               lambda err:self.message.setText(str(err)),cancellable=False)
        else:
            self.message.setText(str(error))

    def reject(self):
        if not self.saving:
            super().reject()

    def closeEvent(self, event):
        if self.saving:
            event.ignore()
        else:
            super().closeEvent(event)
