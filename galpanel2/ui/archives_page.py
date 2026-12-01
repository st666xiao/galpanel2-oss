"""Archives management page: list archive copies, copy/edit passwords & notes."""
from __future__ import annotations

import re
from types import SimpleNamespace

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRectF, Qt
from PySide6.QtGui import QBrush, QFontMetrics, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QRadioButton,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from galpanel2.core import archives, storage
from .discover_widgets import _TabPill
from .library import FloatingCanvas, FrameSurface
from .theme import font
from .widgets import Button

_GIB = 1024 ** 3


def _basename(path: str) -> str:
    parts = [p for p in re.split(r"[\\/]", str(path or "")) if p]
    return parts[-1] if parts else str(path or "")


def _format_size(size_bytes: int | None) -> str:
    if size_bytes is None:
        return "—"
    return f"{max(0, int(size_bytes)) / _GIB:.1f} GB"


def _drive_root(path: str) -> str | None:
    match = re.match(r"^([A-Za-z]:)", str(path or ""))
    if match:
        return match.group(1).upper() + "\\"
    return None


def _archive_location(row: archives.ArchiveRow, details: dict, sources: dict) -> str:
    detail = details.get(row.work_id)
    if detail is not None:
        copy = next((cp for cp in detail.copies if cp.id == row.copy_id), None)
        if copy is not None and copy.source_id in sources:
            return sources[copy.source_id].path

    try:
        key = storage._key(row.path)
    except Exception:  # noqa: BLE001 - malformed or cross-platform path fallback
        key = None

    if key is not None and sources:
        best = None
        for source in sources.values():
            try:
                root_key = storage._key(source.path)
            except Exception:  # noqa: BLE001
                continue
            if key == root_key or storage._is_parent(root_key, key):
                if best is None or len(root_key) > best[0]:
                    best = (len(root_key), source.path)
        if best is not None:
            return best[1]

    drive = _drive_root(row.path)
    if drive:
        return drive
    parts = [p for p in re.split(r"[\\/]", str(row.path or "")) if p]
    return parts[-2] if len(parts) >= 2 else "—"


class ArchiveTableModel(QAbstractTableModel):
    """Sortable table model for archive copies."""

    COLUMNS = ("作品", "文件", "大小", "位置", "密码", "备注")

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        self._rows: list[archives.ArchiveRow] = []
        self._locations: dict[int, str] = {}
        self._sort_col = 0
        self._sort_order = Qt.SortOrder.AscendingOrder

    def set_rows(self, rows: list[archives.ArchiveRow], locations: dict[int, str]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._locations = dict(locations)
        self._sort_in_place()
        self.endResetModel()

    def row_at(self, row_idx: int) -> archives.ArchiveRow | None:
        if 0 <= row_idx < len(self._rows):
            return self._rows[row_idx]
        return None

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if 0 <= section < len(self.COLUMNS):
                return self.COLUMNS[section]
        return None

    @staticmethod
    def _password_display(row: archives.ArchiveRow) -> str:
        if row.password_source == "none":
            return "不需要"
        if row.password:
            if row.password_source == "guess":
                return f"{row.password}  推测"
            return row.password
        return "—"

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.UserRole:
            return row
        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return row.title
            if col == 1:
                return _basename(row.path)
            if col == 2:
                return _format_size(row.size_bytes)
            if col == 3:
                return self._locations.get(row.copy_id, "—")
            if col == 4:
                return self._password_display(row)
            if col == 5:
                return row.note
        if role == Qt.ItemDataRole.ToolTipRole:
            if col == 0:
                return row.title
            if col == 1:
                return row.path
            if col == 3:
                return self._locations.get(row.copy_id, "")
            if col == 5:
                return row.note
        if role == Qt.ItemDataRole.ForegroundRole:
            t = self.owner.theme
            if row.availability == "missing":
                return QBrush(t.color("faint"))
            if col == 4 and (row.password_source == "none" or not row.password):
                return QBrush(t.color("faint"))
            return QBrush(t.color("ink"))
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col == 2:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        return None

    def _cell_sort_key(self, row: archives.ArchiveRow, col: int):
        if col == 0:
            return (archives._sort_key(row.title), archives._sort_key(row.path))
        if col == 1:
            return archives._sort_key(_basename(row.path))
        if col == 2:
            return (-1 if row.size_bytes is None else int(row.size_bytes),)
        if col == 3:
            return archives._sort_key(self._locations.get(row.copy_id, ""))
        if col == 4:
            return archives._sort_key(self._password_display(row))
        return archives._sort_key(row.note)

    def _sort_in_place(self) -> None:
        self._rows.sort(
            key=lambda r: self._cell_sort_key(r, self._sort_col),
            reverse=(self._sort_order == Qt.SortOrder.DescendingOrder),
        )

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        self.layoutAboutToBeChanged.emit()
        self._sort_col = column
        self._sort_order = order
        self._sort_in_place()
        self.layoutChanged.emit()


class ArchiveTableDelegate(QStyledItemDelegate):
    """Paints the password cell with muted gray '推测' tag and avoids system blue."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def paint(self, painter, option, index):
        row = index.data(Qt.ItemDataRole.UserRole)
        if (
            index.column() == 4
            and isinstance(row, archives.ArchiveRow)
            and row.password
            and row.password_source == "guess"
        ):
            t = self.owner.theme
            painter.save()
            selected = bool(option.state & option.state.State_Selected)
            if selected:
                painter.fillRect(option.rect, t.color("usube"))
            rect = QRectF(option.rect).adjusted(8, 0, -8, 0)
            pw_color = t.color("faint" if row.availability == "missing" else "ink")
            guess_color = t.color("faint")
            tag = "推测"
            tag_font = font("body", 10.5)
            tag_w = QFontMetrics(tag_font).horizontalAdvance(tag)
            pw_font = font("mono", 12)
            pw_fm = QFontMetrics(pw_font)
            max_pw_w = max(12, int(rect.width() - tag_w - 8))
            pw_text = pw_fm.elidedText(row.password, Qt.TextElideMode.ElideRight, max_pw_w)
            pw_w = pw_fm.horizontalAdvance(pw_text)

            painter.setFont(pw_font)
            painter.setPen(pw_color)
            painter.drawText(
                QRectF(rect.left(), rect.top(), pw_w + 2, rect.height()),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                pw_text,
            )
            painter.setFont(tag_font)
            painter.setPen(guess_color)
            painter.drawText(
                QRectF(rect.left() + pw_w + 6, rect.top(), max(0.0, rect.width() - pw_w - 6), rect.height()),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                tag,
            )
            painter.restore()
            return
        super().paint(painter, option, index)


class ArchiveInfoDialog(QDialog):
    """Edit password, password source, and note for one archive copy."""

    def __init__(self, owner, row: archives.ArchiveRow):
        super().__init__(owner)
        self.owner = owner
        self.row = row
        self.setWindowTitle("改密码 / 备注")
        self.setModal(True)
        self.resize(480, 340)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(12)

        header = QLabel(f"《{row.title}》 · {_basename(row.path)}")
        header.setFont(font("body", 13, True))
        header.setWordWrap(True)
        lay.addWidget(header)

        pw_lbl = QLabel("解压密码")
        pw_lbl.setFont(font("body", 11.5, True))
        lay.addWidget(pw_lbl)

        self.password_edit = QLineEdit(row.password or "")
        self.password_edit.setObjectName("archivePasswordEdit")
        self.password_edit.setPlaceholderText("留空表示清除密码")
        lay.addWidget(self.password_edit)

        src_row = QHBoxLayout()
        src_row.setSpacing(14)
        self.source_group = QButtonGroup(self)
        self.radio_user = QRadioButton("需要这个密码")
        self.radio_guess = QRadioButton("推测的")
        self.radio_none = QRadioButton("不需要密码")
        self.radio_user.setObjectName("archiveSourceUser")
        self.radio_guess.setObjectName("archiveSourceGuess")
        self.radio_none.setObjectName("archiveSourceNone")
        for btn in (self.radio_user, self.radio_guess, self.radio_none):
            self.source_group.addButton(btn)
            src_row.addWidget(btn)
        src_row.addStretch(1)
        lay.addLayout(src_row)

        if row.password_source == "none":
            self.radio_none.setChecked(True)
        elif row.password_source == "guess":
            self.radio_guess.setChecked(True)
        else:
            self.radio_user.setChecked(True)
        self.radio_none.toggled.connect(self._sync_pw_enabled)
        self._sync_pw_enabled()

        note_lbl = QLabel("备注")
        note_lbl.setFont(font("body", 11.5, True))
        lay.addWidget(note_lbl)

        self.note_edit = QPlainTextEdit(row.note or "")
        self.note_edit.setObjectName("archiveNoteEdit")
        self.note_edit.setFixedHeight(78)
        lay.addWidget(self.note_edit)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.cancel_btn = Button(owner, "取消", self.reject, variant="secondary")
        self.save_btn = Button(owner, "保存", self.accept, primary=True)
        self.save_btn.setObjectName("archiveInfoSave")
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.save_btn)
        lay.addLayout(btn_row)

    def _sync_pw_enabled(self) -> None:
        self.password_edit.setEnabled(not self.radio_none.isChecked())

    def result_values(self) -> tuple[str | None, str, str]:
        if self.radio_none.isChecked():
            source = "none"
            pw: str | None = None
        elif self.radio_guess.isChecked():
            source = "guess"
            pw = self.password_edit.text()
        else:
            source = "user"
            pw = self.password_edit.text()
        return pw, source, self.note_edit.toPlainText()


class ArchivesPage(FrameSurface):
    """Top-level '压缩包' page listing archive copies with password management."""

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.active_segment = "packed_only"
        self._all_rows: list[archives.ArchiveRow] = []
        self._locations: dict[int, str] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 4, 10, 10)
        outer.setSpacing(0)

        self.canvas = FloatingCanvas(owner)
        outer.addWidget(self.canvas, 1)

        root = QVBoxLayout(self.canvas)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.top_bar = QWidget()
        self.top_bar.setObjectName("archivesTopBar")
        self.top_bar.setFixedHeight(54)
        bar = QHBoxLayout(self.top_bar)
        bar.setContentsMargins(18, 8, 18, 8)
        bar.setSpacing(8)

        self.view_title = QLabel("压缩包")
        self.view_title.setObjectName("archivesViewTitle")
        self.view_title.setFont(font("editorial", 17, True))
        bar.addWidget(self.view_title)
        bar.addSpacing(4)

        self.tab_packed = _TabPill(
            owner,
            "只有压缩包 (0)",
            lambda: self.set_segment("packed_only"),
            "archivesTabPacked",
        )
        self.tab_unpacked = _TabPill(
            owner,
            "已解压，还留着压缩包 (0)",
            lambda: self.set_segment("unpacked"),
            "archivesTabUnpacked",
        )
        self.tab_packed.setChecked(True)
        bar.addWidget(self.tab_packed)
        bar.addWidget(self.tab_unpacked)
        bar.addStretch(1)

        self.search = QLineEdit()
        self.search.setObjectName("archivesSearch")
        self.search.setPlaceholderText("搜索作品标题或文件名")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedSize(260, 32)
        self.search.textChanged.connect(self._apply_filter)
        bar.addWidget(self.search)
        root.addWidget(self.top_bar)

        self.bar_line = QWidget()
        self.bar_line.setFixedHeight(1)
        root.addWidget(self.bar_line)

        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(18, 14, 18, 16)
        bl.setSpacing(8)

        self.model = ArchiveTableModel(owner, self)
        self.table = QTableView()
        self.table.setObjectName("archivesTable")
        self.table.setModel(self.model)
        self.table.setItemDelegate(ArchiveTableDelegate(owner, self.table))
        self.table.setFrameShape(QFrame.Shape.NoFrame)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.doubleClicked.connect(self._on_double_clicked)

        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 260)
        self.table.setColumnWidth(1, 240)
        self.table.setColumnWidth(3, 180)
        self.table.setColumnWidth(4, 190)

        bl.addWidget(self.table, 1)

        self.empty_label = QLabel("库里没有压缩包")
        self.empty_label.setObjectName("archivesEmpty")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setFont(font("body", 14))
        self.empty_label.hide()
        bl.addWidget(self.empty_label, 1)

        root.addWidget(body, 1)
        self.apply_theme()

    def writable(self) -> bool:
        return bool(self.owner.lib and not self.owner.lib.readonly)

    def apply_theme(self) -> None:
        t = self.owner.theme
        self.view_title.setFont(font("editorial", 17, True))
        self.view_title.setStyleSheet(f"color:{t.roles['ink']}; background:transparent")
        self.bar_line.setStyleSheet(f"background:{t.roles['line']}")
        self.empty_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.search.setStyleSheet(
            f"QLineEdit {{ background:{t.roles['card']}; color:{t.roles['ink']}; "
            f"border:1px solid {t.roles['line']}; border-radius:16px; padding:0 12px; "
            f"selection-background-color:{t.roles['usube']}; }} "
            f"QLineEdit:focus {{ border:1px solid {t.roles['beni']}; }} "
            f"QLineEdit::placeholder {{ color:{t.roles['faint']}; }}"
        )
        pal = self.table.palette()
        pal.setColor(QPalette.ColorRole.Base, t.color("paper"))
        pal.setColor(QPalette.ColorRole.Text, t.color("ink"))
        pal.setColor(QPalette.ColorRole.Highlight, t.color("usube"))
        pal.setColor(QPalette.ColorRole.HighlightedText, t.color("ink"))
        self.table.setPalette(pal)
        self.table.setStyleSheet(
            f"QTableView {{ background:transparent; color:{t.roles['ink']}; border:0; outline:0; "
            f"selection-background-color:{t.roles['usube']}; selection-color:{t.roles['ink']}; }} "
            f"QTableView::item {{ padding:6px 8px; border-bottom:1px solid {t.roles['line']}; }} "
            f"QTableView::item:selected {{ background:{t.roles['usube']}; color:{t.roles['ink']}; }} "
            f"QHeaderView::section {{ background:{t.roles['wall']}; color:{t.roles['sub']}; "
            f"border:0; border-bottom:1px solid {t.roles['line']}; padding:8px; }}"
        )
        self.table.viewport().update()
        for w in self.findChildren(QWidget):
            w.update()

    def refresh(self) -> None:
        if not self.owner.lib:
            self._all_rows = []
            self._locations = {}
        else:
            lp = self.owner.library_page
            self._all_rows = archives.list_archives(self.owner.lib)
            self._locations = {
                r.copy_id: _archive_location(r, lp.details, lp.sources)
                for r in self._all_rows
            }
            if hasattr(lp, "copy_archives"):
                lp.copy_archives = {r.copy_id: r for r in self._all_rows}

        packed_count = sum(1 for r in self._all_rows if r.packed_only)
        unpacked_count = len(self._all_rows) - packed_count
        self.tab_packed.setText(f"只有压缩包 ({packed_count})")
        self.tab_unpacked.setText(f"已解压，还留着压缩包 ({unpacked_count})")
        self._apply_filter()

    def set_segment(self, segment: str) -> None:
        if segment not in ("packed_only", "unpacked"):
            segment = "packed_only"
        self.active_segment = segment
        self.tab_packed.setChecked(segment == "packed_only")
        self.tab_unpacked.setChecked(segment == "unpacked")
        self._apply_filter()

    def set_search(self, query: str) -> None:
        text = str(query or "")
        self.search.setText(text)
        if text.strip() and self.model.rowCount() == 0 and self._all_rows:
            other = "unpacked" if self.active_segment == "packed_only" else "packed_only"
            if self._matching_rows(other, text):
                self.set_segment(other)

    def _matching_rows(self, segment: str, query: str) -> list[archives.ArchiveRow]:
        want_packed = segment == "packed_only"
        q = query.strip().casefold()
        out = []
        for r in self._all_rows:
            if r.packed_only != want_packed:
                continue
            if q and q not in r.title.casefold() and q not in _basename(r.path).casefold():
                continue
            out.append(r)
        return out

    def _apply_filter(self, *_args) -> None:
        rows = self._matching_rows(self.active_segment, self.search.text())
        self.model.set_rows(rows, self._locations)
        if not self._all_rows:
            self.empty_label.setText("库里没有压缩包")
            self.empty_label.show()
            self.table.hide()
        elif not rows:
            self.empty_label.setText("当前筛选下没有压缩包")
            self.empty_label.show()
            self.table.hide()
        else:
            self.empty_label.hide()
            self.table.show()

    def current_row(self) -> archives.ArchiveRow | None:
        idx = self.table.currentIndex()
        if not idx.isValid():
            return None
        return self.model.row_at(idx.row())

    def copy_password(self, row: archives.ArchiveRow | None = None) -> bool:
        row = row or self.current_row()
        if row is None or not row.password:
            return False
        QApplication.clipboard().setText(row.password)
        self.owner.status.idle("已复制密码")
        return True

    def edit_archive_info(self, row: archives.ArchiveRow | None = None) -> bool:
        row = row or self.current_row()
        if row is None or not self.writable():
            return False
        dlg = ArchiveInfoDialog(self.owner, row)
        if not dlg.exec():
            return False
        pw, source, note = dlg.result_values()
        lib = self.owner.lib
        with lib.transaction():
            archives.set_password(lib, row.copy_id, pw, source=source)
            archives.set_note(lib, row.copy_id, note)
        self.refresh()
        lp = self.owner.library_page
        if lp.detail.work is not None and lp.detail.work.id == row.work_id:
            lp.detail.update_facts()
        self.owner.status.idle("已更新压缩包密码与备注")
        return True

    def open_archive_folder(self, row: archives.ArchiveRow | None = None) -> None:
        row = row or self.current_row()
        if row is None:
            return
        self.owner.open_copy_folder(SimpleNamespace(kind="archive", path=row.path))

    def view_work(self, row: archives.ArchiveRow | None = None) -> None:
        row = row or self.current_row()
        if row is None:
            return
        self.owner.show_library()
        self.owner.library_page.open_detail(row.work_id)

    def _context_menu(self, pos) -> None:
        idx = self.table.indexAt(pos)
        if not idx.isValid():
            return
        self.table.selectRow(idx.row())
        row = self.model.row_at(idx.row())
        if row is None:
            return
        menu = QMenu(self)
        copy_act = menu.addAction("复制密码", lambda r=row: self.copy_password(r))
        copy_act.setEnabled(bool(row.password))
        edit_act = menu.addAction("改密码 / 备注…", lambda r=row: self.edit_archive_info(r))
        edit_act.setEnabled(self.writable())
        menu.addAction("打开所在文件夹", lambda r=row: self.open_archive_folder(r))
        menu.addAction("查看作品", lambda r=row: self.view_work(r))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _on_double_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        row = self.model.row_at(index.row())
        if row is None:
            return
        if index.column() == 4 and row.password:
            self.copy_password(row)
        elif self.writable():
            self.edit_archive_info(row)
        elif row.password:
            self.copy_password(row)
        else:
            self.view_work(row)
