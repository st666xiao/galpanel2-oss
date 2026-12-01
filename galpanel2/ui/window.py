import atexit
from datetime import datetime, timezone
import inspect
import os
import ntpath
import shutil
import threading
import time
import weakref
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, QProcess, Slot, QObject, Signal, QTimer, QEvent
from PySide6.QtGui import QPainter, QDesktopServices, QPalette
from PySide6.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QStackedWidget,
    QFileDialog, QMessageBox, QDialog, QCheckBox, QComboBox, QTableWidget, QTableWidgetItem, QTextEdit, QHeaderView)

from galpanel2.core import store, repository as repo, scanning, compare, launchopts, play, batch as BT, records as R
from galpanel2.core import motion_files, storage, merge, recommend, discover_sync, sites as S, translation, engines, proposals
from galpanel2.core.domain import LibraryLocked, Cancelled, WriteConflict, NeedsUpgrade, NotLaunchable, LaunchError
from .theme import DAY, NIGHT, MEDIA, SAKURA, THEMES, stylesheet, font, set_active_theme
from .mascot import MascotWidget
from .widgets import Adv, Header, Button, Status, Paper, WindowControls
from .settings import Settings, default_library_path
from .frame import FrameHelper
from .pager import PagerManager
from .workers import Job, NetJob
from .ipc_bridge import GuiIpcBridge
from .proposals_dialog import ProposalsDialog
from .home_page import HomePage
from .launch_page import LaunchPage
from .motion_dialog import MotionDialog
from .motion_queue import (ALL, GENERATED, MISSING, REASONS, Item as MotionItem, MotionQueue, summary_text,
                           worth_queueing)
from .library import LibraryPage, Editor, load_projection
from .pages import TitlePage, SourcePage, ScanPage, TransferPage
from .record import RecordPage, load_record
from .launchdialog import LaunchDialog, choose_executable
from .metadialogs import BrandTidyDialog, TagManagerDialog
from .externaldialogs import FindDialog, TagMappingDialog, SettingsDialog
from .review import BatchRunner, ReviewPage
from .tidy import TidyPage
from .brands_page import BrandsPage
from .archives_page import ArchivesPage
from .discover_sync_dialog import DiscoverSyncDialog, DiscoverSyncRunner
from .discover_widgets import ExternalWorkDialog, ThumbCache
from galpanel2.launch.tracker import Tracker
from galpanel2.launch.companion import (
    CompanionManager,
    CompanionOutcome,
    GameContext,
    TranslatorConfig,
    _norm_win_path,
)


class TrackingSignals(QObject):
    tick = Signal(object, int)
    ended = Signal(object, object)


class CompanionSignals(QObject):
    done = Signal(object, object)
    failed = Signal(object, object)


class StorageSignals(QObject):
    progress = Signal(str)


class CompareDialog(QDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.paths = [None, None]
        self.setWindowTitle("两库只读对比")
        self.resize(820, 630)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("按副本路径配对，只比较保留的旧字段；不合并，不推荐哪边为准。"))
        row = QHBoxLayout()
        self.labels = [QLabel("未选择 A"), QLabel("未选择 B")]
        for i in range(2):
            col = QVBoxLayout()
            col.addWidget(Button(owner, f"选择库 {'AB'[i]}", lambda checked=False, idx=i: self.choose(idx)))
            self.labels[i].setWordWrap(True)
            col.addWidget(self.labels[i])
            row.addLayout(col)
        lay.addLayout(row)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["旧字段", "不同的作品数"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        lay.addWidget(self.table)
        self.paths_text = QTextEdit()
        self.paths_text.setReadOnly(True)
        lay.addWidget(self.paths_text)
        self.compare_button = Button(owner, "只读对比", self.run, primary=True)
        self.compare_button.setEnabled(False)
        lay.addWidget(self.compare_button)

    def choose(self, index):
        if self.owner.busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择 GalPanel 2 库", "", "GalPanel 2 库 (*.galdb)")
        if path:
            self.paths[index] = path
            self.labels[index].setText(path)
        self.compare_button.setEnabled(all(self.paths))

    def run(self):
        if all(self.paths) and not self.owner.busy:
            a, b = self.paths
            self.compare_button.setEnabled(False)
            self.owner.run_job("只读对比两个库", lambda cancel: compare.compare_libraries(a, b), self.done_report, self.failed,
                               cancellable=False)

    def done_report(self, report):
        self.compare_button.setEnabled(True)
        self.table.setRowCount(len(report.field_diffs))
        for row, (field, count) in enumerate(report.field_diffs.items()):
            self.table.setItem(row, 0, QTableWidgetItem(field))
            self.table.setItem(row, 1, QTableWidgetItem(str(count)))
        self.paths_text.setPlainText(f"共同路径：{report.common}\n\n仅 A：\n" + "\n".join(report.only_a) +
                                     "\n\n仅 B：\n" + "\n".join(report.only_b))

    def failed(self, error):
        self.compare_button.setEnabled(True)
        self.paths_text.setPlainText(str(error))


def _queue_ref(text):
    if not isinstance(text, str) or ":" not in text:
        return None
    site, site_id = text.split(":", 1)
    if not site or not site_id:
        return None
    return R.Ref(site, site_id)


def _nearest_existing_dir(path):
    parent = os.path.dirname(path)
    while parent:
        if os.path.isdir(parent):
            return parent
        following = os.path.dirname(parent)
        if following == parent:
            break
        parent = following
    return None


class Window(QMainWindow):
    def __init__(self, theme=None, screenshot_mode=False):
        super().__init__()
        self.settings = Settings()
        name = theme or self.settings.data["theme"]
        self.theme = THEMES.get(name, SAKURA) if isinstance(name, str) else (name or SAKURA)
        set_active_theme(self.theme.name)
        self._show_mascot = self.settings.data["show_mascot"]
        self.screenshot_mode = screenshot_mode
        self.pager = PagerManager(self)
        self.lib = None
        self.trackers: dict[int, Tracker] = {}
        self.companion = CompanionManager()
        self._tracker_titles: dict[object, str] = {}
        self._tracker_seconds: dict[object, int] = {}
        self._stopped_trackers: set = set()
        self._completed_trackers: set = set()
        self._early_ends: dict = {}
        self._tracking_results: dict = {}
        self._launched_companion: dict = {}
        self._managed_companions: dict[str, dict] = {}
        self._pending_companion_trackers: set = set()
        self._pending_companion_keys: dict[object, tuple[str, bool]] = {}
        self._natural_ended_trackers: set = set()
        self.play_refresh = None
        self.tracking_signals = TrackingSignals(self)
        self.tracking_signals.tick.connect(self._tracker_tick, Qt.ConnectionType.QueuedConnection)
        self.tracking_signals.ended.connect(self._tracker_ended, Qt.ConnectionType.QueuedConnection)
        self.companion_signals = CompanionSignals(self)
        self.companion_signals.done.connect(self._companion_done, Qt.ConnectionType.QueuedConnection)
        self.companion_signals.failed.connect(self._companion_failed, Qt.ConnectionType.QueuedConnection)
        self.jobs = set()
        self.slot_jobs = set()
        self.net_jobs = set()
        self.file_jobs = set()
        self.find_dialog = None
        self.find_veil = None
        self.tag_mapping = None
        self.discover_dialog = None
        self.discover_runner = None
        self.discover_refresh = None
        self.batch_runner = None
        self.motion_queue = MotionQueue(self, about_to_install=self.release_motion,
                                        still_there=self._motion_item_there)
        self.motion_queue.changed.connect(self._motion_changed)
        self.motion_queue.installed.connect(self._motion_installed)
        self.motion_queue.finished.connect(self._motion_finished)
        self.active_job = None
        self.fatal_error = None
        self.last_message = ""
        self.closing = False
        self.after_load = None
        self.editor_reload = None
        self._proposals_badge_seq = 0
        self.screen = "title"
        self.native_frame = self.settings.data["native_frame"] is True
        if not self.native_frame:
            self.setWindowFlags(self.windowFlags() | Qt.WindowType.FramelessWindowHint)
        self.setWindowTitle("蔵書帖 · GalPanel 2")
        self.setMinimumSize(1280, 800)
        self.resize(1440, 860)
        central = QWidget()
        self.setCentralWidget(central)
        lay = QVBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.header = Header(self)
        lay.addWidget(self.header)
        self.pages = QStackedWidget()
        self.thumb_cache = ThumbCache(self)
        self.title_page = TitlePage(self)
        self.launch_page = LaunchPage(self)
        self.home_page = HomePage(self)
        self.library_page = LibraryPage(self)
        self.header.set_search(self.library_page.search)
        self.source_page = SourcePage(self)
        self.scan_page = ScanPage(self)
        self.transfer_page = TransferPage(self)
        self.record_page = RecordPage(self)
        self.review_page = ReviewPage(self)
        self.tidy_page = TidyPage(self)
        self.brands_page = BrandsPage(self)
        self.archives_page = ArchivesPage(self)
        for page in (self.title_page, self.launch_page, self.home_page, self.library_page, self.source_page,
                     self.scan_page, self.transfer_page, self.record_page, self.review_page,
                     self.tidy_page, self.brands_page, self.archives_page):
            self.pages.addWidget(page)
        lay.addWidget(self.pages, 1)
        self.status = Status(self)
        lay.addWidget(self.status)
        self.ipc_bridge = GuiIpcBridge(self)
        _bridge_ref = weakref.ref(self.ipc_bridge)
        atexit.register(lambda ref=_bridge_ref: ref() and ref().stop())
        self.frame_helper = FrameHelper(self) if not self.native_frame else None
        self.apply_theme()
        self.show_title()
        self.pager.set_enabled(
            (not screenshot_mode) and (self.settings.data.get("page_buttons", True) is not False)
        )
        if not screenshot_mode:
            position = self.settings.data["window_position"]
            if position:
                x, y, w, h = position
                self.resize(max(1280, min(3000, w)), max(800, min(2000, h)))
                self.move(x, y)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.WindowStateChange:
            welcome = getattr(self, "title_page", None)
            launch = getattr(self, "launch_page", None)
            home = getattr(self, "home_page", None)
            header = getattr(self, "header", None)
            if welcome is not None:
                welcome.welcome_controls.sync_state()
            if launch is not None:
                launch.window_controls.sync_state()
                launch.set_active(self.screen == "launch" and not self.isMinimized())
            if home is not None:
                home.set_active(self.screen == "home" and not self.isMinimized())
            if header is not None:
                header.window_controls.sync_state()
            if getattr(self, "frame_helper", None) is not None:
                self.frame_helper.sync_state()
            for mascot in self.findChildren(MascotWidget):
                mascot.refresh_animation()
        super().changeEvent(event)

    def resizeEvent(self, event):
        if getattr(self, "frame_helper", None) is not None:
            self.frame_helper.layout()
            self.frame_helper.sync_state()
        if getattr(self, 'find_dialog', None) is not None and self.find_dialog.isVisible():
            self.find_dialog.align_to_owner()
        super().resizeEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        if getattr(self, 'find_dialog', None) is not None and self.find_dialog.isVisible():
            self.find_dialog.align_to_owner()

    @property
    def busy(self):
        return self.active_job is not None

    @property
    def tracker(self):
        if not self.trackers:
            return None
        return next(reversed(self.trackers.values()))

    @property
    def _playing_title(self) -> str:
        tracker = self.tracker
        return self._tracker_title(tracker) if tracker is not None else ""

    def is_work_playing(self, work_id) -> bool:
        return work_id is not None and work_id in self.trackers

    def _tracker_title(self, tracker) -> str:
        if tracker is None:
            return ""
        title = getattr(tracker, "title", None) or self._tracker_titles.get(tracker)
        if title:
            return str(title)
        wid = getattr(tracker, "work_id", None)
        if wid is not None:
            details = getattr(getattr(self, "library_page", None), "details", {})
            if wid in details:
                return details[wid].title
            return str(wid)
        return ""

    @staticmethod
    def _format_hms(seconds: int) -> str:
        h, remainder = divmod(max(0, int(seconds)), 3600)
        m, s = divmod(remainder, 60)
        return f"{h}:{m:02d}:{s:02d}"

    def _refresh_playing_status(self) -> None:
        if not self.trackers:
            self.status.playing.clear()
            self.status.playing.setToolTip("")
            self.status.playing.hide()
            return
        entries = []
        for tracker in self.trackers.values():
            title = self._tracker_title(tracker)
            secs = self._tracker_seconds.get(tracker, getattr(tracker, "seconds", 0))
            entries.append(f"「{title}」 {self._format_hms(secs)}")
        if len(entries) == 1:
            text = f"游玩中{entries[0]}"
            tooltip = ""
        else:
            full = f"游玩中 {len(entries)} 部：{'、'.join(entries)}"
            tooltip = "\n".join(entries)
            text = full if len(full) <= 60 else full[:59] + "…"
        self.status.playing.setText(text)
        self.status.playing.setToolTip(tooltip)
        self.status.playing.show()

    def _prune_completed_trackers(self) -> None:
        self._completed_trackers = {
            t for t in self._completed_trackers
            if getattr(getattr(t, "_thread", None), "is_alive", lambda: False)()
        }

    @property
    def show_mascot(self):
        return self._show_mascot

    @show_mascot.setter
    def show_mascot(self, visible):
        if visible != self._show_mascot:
            self._show_mascot = visible
            self._refresh_mascots()

    @property
    def pending_jobs(self):
        return len(self.jobs) + len(self.slot_jobs) + len(self.net_jobs) + len(self.file_jobs)

    def run_net(self, label, task, callback, error_callback=None):
        if self.closing:
            raise ValueError("Window is closing")
        job = NetJob(task, self)
        job.label, job.callback, job.error_callback = label, callback, error_callback
        self.net_jobs.add(job)
        job.result.connect(self._net_result)
        job.failed.connect(self._net_error)
        job.finished.connect(self._net_finished)
        try:
            job.start()
        except Exception:
            self.net_jobs.discard(job)
            job.deleteLater()
            raise
        return job

    @Slot(object)
    def _net_result(self, value):
        job = self.sender()
        if not self.closing:
            try:
                job.callback(value)
            except Exception as error:
                if job.error_callback: job.error_callback(error)
                else: self.status.idle(str(error))

    @Slot(object)
    def _net_error(self, error):
        job = self.sender()
        if not self.closing and job.error_callback:
            job.error_callback(error)

    @Slot()
    def _net_finished(self):
        job = self.sender()
        self.net_jobs.discard(job)
        job.deleteLater()
        if self.closing and not self.net_jobs and not self.jobs:
            self.close()

    def _stop_net(self):
        jobs = [job for job in list(self.net_jobs) if job is not self.batch_runner and job is not self.discover_runner]
        for job in jobs: job.cancel()
        deadline = time.monotonic() + 5
        for job in jobs:
            if job.isRunning(): job.wait(max(0, int((deadline - time.monotonic()) * 1000)))
        return not any(job.isRunning() for job in jobs)

    def _stop_discover(self):
        runner = self.discover_runner
        if runner is None or not runner.isRunning():
            return True
        runner.cancel()
        runner.wait(5000)
        return not runner.isRunning()

    def _stop_file_checks(self):
        """Wait for quiet stat checks before the library file is released."""
        jobs = list(self.file_jobs)
        deadline = time.monotonic() + 5
        for job in jobs:
            if job.isRunning():
                job.wait(max(0, int((deadline - time.monotonic()) * 1000)))
        return not any(job.isRunning() for job in jobs)

    def _close_metadata_dialogs(self):
        import shiboken6
        for name in ('find_dialog', 'tag_mapping', 'discover_dialog'):
            dialog = getattr(self, name, None)
            if dialog is not None and shiboken6.isValid(dialog):
                dialog.close()
        detail = getattr(getattr(self, 'library_page', None), 'detail', None)
        route_sec = getattr(detail, 'route_section', None)
        if route_sec is not None:
            for attr in ('_viewer', '_fetch_dialog'):
                dlg = getattr(route_sec, attr, None)
                if dlg is not None and shiboken6.isValid(dlg):
                    dlg.close()
                setattr(route_sec, attr, None)
        for job in list(self.net_jobs): job.cancel()

    def open_external(self, url):
        if not self.screenshot_mode:
            QDesktopServices.openUrl(QUrl(url))

    def open_find(self, work_id, preset=None, query=None):
        if not self.lib or self.busy: return
        if self.find_dialog is not None and self.find_dialog.isVisible():
            self.find_dialog.set_work(work_id)
        else:
            self.find_dialog = FindDialog(self, work_id)
        self.find_dialog.present()
        if query:
            self.find_dialog.query.setText(query)
            if not self.screenshot_mode:
                self.find_dialog.search()
        elif preset is None:
            self.find_dialog.search()
        else:
            self.find_dialog.show_preset(preset)

    def ask_continue_batch(self, n) -> bool:
        answer = QMessageBox.question(self, "批量找资料", f"上次的批量还有 {n} 部没搜完，继续吗？")
        return answer == QMessageBox.StandardButton.Yes

    def start_batch(self, ids, refs=None):
        if not self.lib or self.busy:
            return
        if self.lib.readonly:
            self.notify("只读打开的库不能批量绑定")
            return
        if self.batch_runner is not None and self.batch_runner.isRunning():
            self.show_review()
            return
        store = BT.QueueStore(self.lib.path, self.lib.uuid)
        existing = store.load()
        if existing and existing.get("todo"):
            if not self.ask_continue_batch(len(existing["todo"])):
                existing = None
        if not existing or not existing.get("todo"):
            work_ids = self._unbound_ids() if ids is None else list(ids)
            if not work_ids:
                self.notify("没有需要找资料的作品")
                return
            encoded = None
            if refs:
                encoded = {wid: f"{ref.site}:{ref.site_id}" for wid, ref in refs.items()}
            store.start(work_ids, encoded)
        self._launch_runner(store)

    def _unbound_ids(self):
        page = self.library_page
        return [w.id for w in sorted(page.works, key=lambda w: w.id) if not w.hidden and not page.links.get(w.id)]

    def _batch_works(self, ids, queue=None):
        raw = {}
        if queue is not None:
            stored = queue.snapshot().get("refs") or {}
            if isinstance(stored, dict):
                raw = stored
        works = {}
        for wid in ids:
            detail = self.library_page.details.get(wid)
            if detail is None:
                detail = repo.get_work(self.lib, wid)
            path = detail.copies[0].path if detail.copies else ""
            works[wid] = {"title": detail.title, "paths": [c.path for c in detail.copies], "path": path}
            ref = _queue_ref(raw.get(str(wid)))
            if ref is not None:
                works[wid]["ref"] = ref
        return works

    def _missing_todo(self, ids):
        missing = []
        for wid in ids:
            if wid in self.library_page.details:
                continue
            try:
                repo.get_work(self.lib, wid)
            except KeyError:
                missing.append(wid)
        return missing

    def _launch_runner(self, store):
        data = store.snapshot()
        todo = list(data.get("todo") or [])
        missing = self._missing_todo(todo)
        if missing:
            store.drop(missing)
            todo = list(store.snapshot().get("todo") or [])
        if missing and not todo:
            store.set_state("done")
            self.review_page.store = store
            self.review_page.refresh()
            self.status.idle(f"{len(missing)} 部已经不在书架上，从队列里拿掉了")
            return
        if data.get("state") != "running":
            store.set_state("running")
        runner = BatchRunner(store, self._batch_works(todo, store), BT.Reachability(), self)
        self.batch_runner = runner
        self.net_jobs.add(runner)
        self.review_page.store = store
        self.review_page.attach(runner)
        runner.advanced.connect(self.review_page.on_advanced)
        runner.notice.connect(self.review_page.on_notice)
        runner.finished.connect(self._batch_finished)
        runner.start()
        self.show_review()
        if missing:
            self.status.idle(f"{len(missing)} 部已经不在书架上，从队列里拿掉了")

    def _batch_finished(self):
        job = self.sender()
        self.net_jobs.discard(job)
        if self.batch_runner is job:
            self.batch_runner = None
        job.deleteLater()
        if self.closing and not self.net_jobs and not self.jobs:
            self.close()
            return
        if not self.closing:
            self.review_page.refresh()

    def _pause_batch(self):
        runner = self.batch_runner
        if runner is None or not runner.isRunning():
            return True
        runner.pause()
        runner.wait(5000)
        return not runner.isRunning()

    def show_review(self):
        if not self.lib:
            return
        self.review_page.bind_store()
        if self.batch_runner is not None and self.batch_runner.isRunning() and getattr(self.batch_runner, "reach", None) is not None:
            self.review_page.reach = self.batch_runner.reach
        self.review_page.refresh()
        self._set_page("review", self.review_page)

    def open_tag_mapping(self):
        if not self.lib or self.busy: return
        if self.tag_mapping is not None: self.tag_mapping.close()
        self.tag_mapping = TagMappingDialog(self)
        self.tag_mapping.present()
        self.tag_mapping.reload()

    def track_slot_check(self, job):
        """Count a title-slot existence check for screenshots. It must not block close."""
        self.slot_jobs.add(job)
        try:
            job.finished.connect(self._slot_job_finished)
            job.start()
        except Exception:
            self._drop_slot_job(job)
            raise

    def _drop_slot_job(self, job):
        self.slot_jobs.discard(job)
        for signal in (job.result, job.failed, job.finished):
            try:
                signal.disconnect()
            except RuntimeError:
                pass
        if not job.isRunning():
            job.deleteLater()

    def _slot_job_finished(self):
        job = self.sender()
        self.slot_jobs.discard(job)
        job.deleteLater()

    def _stop_slot_checks(self):
        for job in list(self.slot_jobs):
            job.cancel()
            self.slot_jobs.discard(job)
            for signal in (job.result, job.failed):
                try:
                    signal.disconnect()
                except RuntimeError:
                    pass
            if job.isFinished() and not job.isRunning():
                job.deleteLater()

    def notify(self, message, kind="info"):
        self.last_message = message
        self.status.notice(message, kind)
        if self.screenshot_mode:
            if kind != "done":
                self.fatal_error = message
        else:
            QMessageBox.information(self, "蔵書帖", message)

    def run_job(self, label, task, callback, error_callback=None, cancellable=True, *, writes_library=False):
        if self.busy:
            raise ValueError("Another operation is already running")
        job = Job(task, self)
        job.callback = callback
        job.error_callback = error_callback
        job.label = label
        job.cancellable = cancellable
        job.writes_library = writes_library
        self.jobs.add(job)
        self.active_job = job
        try:
            self.pages.setEnabled(False)
            self.header.setEnabled(False)
            self.status.busy(label, cancellable)
            job.result.connect(self._job_result)
            job.failed.connect(self._job_error)
            job.finished.connect(self._job_finished)
            job.start()
        except Exception as error:
            self.jobs.discard(job)
            self._unlock_job(job)
            job.deleteLater()
            self.status.notice(f"无法启动任务：{error}", "error")
            raise
        return job

    def _unlock_job(self, job):
        if self.active_job is job:
            self.active_job = None
        self.pages.setEnabled(True)
        self.header.setEnabled(True)

    @Slot(object)
    def _job_result(self, value):
        job = self.sender()
        self._unlock_job(job)
        self.status.notice(job.label + " · 完成", "done")
        if self.closing:
            if isinstance(value, store.Library):
                value.close()
            # A launch cannot be cancelled. Attach its tracker normally, then
            # let _job_finished re-enter closeEvent after this job leaves jobs.
            if job.label != "启动游戏":
                return
        try:
            job.callback(value)
        except Exception as e:
            if self.closing:
                self.last_message = str(e)
                self.status.notice(str(e), "error")
            else:
                self.notify(str(e), kind="error")

    @Slot(object)
    def _job_error(self, error):
        job = self.sender()
        self._unlock_job(job)
        message = ("已取消，库没有改变" if job.writes_library else "已取消") if isinstance(error, Cancelled) else str(error)
        self.last_message = message
        if isinstance(error, Cancelled):
            self.status.idle(message)
        else:
            self.status.notice(message, "error")
        if self.screenshot_mode:
            self.fatal_error = f"{type(error).__name__}: {error}"
        if job.error_callback and (not self.closing or job.label == "启动游戏"):
            job.error_callback(error)
        elif not isinstance(error, Cancelled) and not self.closing:
            self.notify(str(error), kind="error")

    @Slot()
    def _job_finished(self):
        job = self.sender()
        self.jobs.discard(job)
        if self.active_job is job:
            self._unlock_job(job)
        job.deleteLater()
        if self.closing and not self.jobs:
            self.close()
        elif not self.closing and not self.busy and self.editor_reload:
            lib, select = self.editor_reload
            self.editor_reload = None
            if self.lib is lib:
                self.reload_library(select)
        elif not self.closing and not self.busy and self.play_refresh:
            lib, select, message = self.play_refresh
            self.play_refresh = None
            if self.lib is lib:
                self.refresh_play_views(select, message=message)
        elif not self.closing and not self.busy and self.discover_refresh:
            lib, message, message_kind = self.discover_refresh
            self.discover_refresh = None
            if self.lib is lib:
                self.refresh_discover_views(message=message, message_kind=message_kind)
        if not self.closing and not self.busy:
            self.ipc_bridge.drain()

    def cancel_job(self):
        if self.active_job and self.active_job.cancellable:
            self.active_job.cancel()
            self.status.cancel.setEnabled(False)
            self.status.message.setText("正在取消，等待回滚完成" if self.active_job.writes_library else "正在取消")

    def _set_page(self, name, page):
        self.screen = name
        self.pages.setCurrentWidget(page)
        self.header.setVisible(name not in ("title", "transfer", "launch"))
        self.status.setVisible(name not in ("title", "launch"))
        self.header.set_library_path(self.lib.path if self.lib else "")
        self.header.set_page(name)
        if self.header.search is not None:
            self.header.search.setVisible(name == "library")
        self.title_page.welcome_controls.sync_state()
        self.launch_page.window_controls.sync_state()
        minimized = self.isMinimized()
        self.home_page.set_active(name == "home" and not minimized)
        self.launch_page.set_active(name == "launch" and not minimized)

    def auto_open(self):
        """Startup: reopen the remembered library, or refresh the welcome page."""
        recent = self.settings.data.get("recent") or []
        if recent and os.path.isfile(recent[0]):
            show_launch = self.settings.data.get("show_launch", True) is not False
            mode = "launch" if show_launch else "home"
            if show_launch:
                prev = (self.settings.data.get("last_opened") or {}).get(recent[0])
                self.launch_page.prepare_loading(recent[0], prev)
                self._set_page("launch", self.launch_page)
            self.open_library_path(recent[0], _startup_mode=mode)
        else:
            self.show_title()

    def _create_library_file(self, path):
        """Creation logic shared by 「开始使用」 and the ⚙ 「新建库…」 action."""
        return store.create_library(path)

    def show_title(self):
        if self.busy or not self._stop_tracking("title"):
            return
        if not self._pause_batch():
            self.notify("后台找资料还在停下，请稍后再试")
            return
        if not self._stop_discover():
            self.notify("后台推荐同步还在停下，请稍后再试")
            return
        self._close_metadata_dialogs()
        self.ipc_bridge.stop()
        self._proposals_badge_seq += 1
        self.status.set_proposals_count(0)
        if self.lib:
            self.motion_queue.stop()
            self.lib.close()
            self.lib = None
            self.review_page.clear_library_queue()
        self.home_page.clear_card_caches()
        self._prune_completed_trackers()
        self.play_refresh = None
        self.discover_refresh = None
        self.scan_page.plan = None
        self.title_page.refresh()
        self._set_page("title", self.title_page)

    def show_home(self):
        if not self.lib or self.busy:
            return
        self.home_page.refresh()
        self._set_page("home", self.home_page)

    def show_library(self):
        if not self.busy and self.lib:
            self.library_page.close_detail()
            self._set_page("library", self.library_page)

    def show_brands(self, brand_id=None, tab="brands"):
        if not self.lib or self.busy:
            return
        if isinstance(brand_id, bool):
            brand_id = None
        self.brands_page.refresh()
        self.brands_page.set_tab(tab)
        if brand_id is not None and brand_id in self.library_page.brands:
            self.brands_page.select_brand(brand_id)
        self._set_page("brands", self.brands_page)

    def show_archives(self, query: str = ""):
        if not self.lib or self.busy:
            return
        if isinstance(query, bool) or query is None:
            query = ""
        self.archives_page.refresh()
        self.archives_page.set_search(str(query))
        self._set_page("archives", self.archives_page)

    def _discover_inputs(self):
        lp = self.library_page
        return (
            list(lp.works),
            dict(lp.metas),
            dict(lp.brands),
            dict(lp.tags),
            dict(lp.infos),
            dict(lp.links),
        )

    @staticmethod
    def _load_discover_bundle(lib, inputs):
        snap = recommend.load_discover_snapshot(lib)
        idx = recommend.build_rec_index(*inputs, snap)
        return snap, idx

    def apply_discover_snapshot(self, snap, rec_index=None):
        if not self.lib or self.closing:
            return
        if isinstance(snap, tuple) and len(snap) == 2 and rec_index is None:
            snap, rec_index = snap
        self.library_page.discover = snap
        self.library_page.rec_index = rec_index
        if self.library_page.detail.work is not None:
            self.library_page.detail.discover_section.set_work(self.library_page.detail.work)
        self.brands_page.refresh()
        self.header.set_brands_dot(self.brands_page.unread_radar_count() > 0)

    def open_external_work(self, item):
        if not self.lib:
            return
        dlg = ExternalWorkDialog(self, item)
        if self.screenshot_mode:
            dlg.present()
        else:
            dlg.exec()

    def set_discover_feedback(self, site: str, site_id: str, state: str | None):
        if not self.lib or self.lib.readonly or self.busy or self.screenshot_mode:
            return
        lib = self.lib
        inputs = self._discover_inputs()
        def task(cancel):
            recommend.set_feedback(lib, site, site_id, state)
            return self._load_discover_bundle(lib, inputs)
        def done(bundle):
            if self.lib is not lib or self.closing:
                return
            snap, idx = bundle
            self.apply_discover_snapshot(snap, idx)
            if state == "wishlist":
                self.status.idle("已加入站外想玩清单")
            elif state == "dismissed":
                self.status.idle("已隐藏该推荐")
            else:
                self.status.idle("已取消想玩标记")
        self.run_job("更新推荐标记", task, done, cancellable=False, writes_library=True)

    def mark_brands_seen(self, brand_id: int | None = None):
        if not self.lib or self.lib.readonly or self.busy or self.screenshot_mode:
            return
        lib = self.lib
        inputs = self._discover_inputs()
        def task(cancel):
            recommend.mark_brand_seen(lib, brand_id)
            return self._load_discover_bundle(lib, inputs)
        def done(bundle):
            if self.lib is not lib or self.closing:
                return
            snap, idx = bundle
            self.apply_discover_snapshot(snap, idx)
            self.status.idle("已标记新作动态为已读")
        self.run_job("标记新作已读", task, done, cancellable=False, writes_library=True)

    def _can_start_discover_sync(self, *, dialog=None):
        if not self.lib or self.busy or self.closing or self.screenshot_mode:
            return False
        if self.lib.readonly:
            self.notify("只读打开的库不能写入推荐同步缓存")
            return False
        if self.discover_runner is not None and self.discover_runner.isRunning():
            self.status.idle("已有推荐同步任务在运行")
            if dialog is not None and dialog.isVisible():
                dialog._sync_running_state()
            return False
        return True

    def _plan_and_start_discover_sync(
        self,
        plan_label: str,
        sync_label: str,
        planner,
        *,
        empty_message: str,
        download_thumbs: bool = True,
        max_thumbs: int = 80,
        dialog=None,
    ):
        if not self._can_start_discover_sync(dialog=dialog):
            return
        lib = self.lib

        def done(tasks):
            if self.lib is not lib or self.closing:
                return
            if not tasks:
                if dialog is not None and dialog.isVisible():
                    dialog.start_btn.setEnabled(True)
                    dialog.cancel_btn.setEnabled(False)
                    dialog.status_label.setText(empty_message)
                self.status.idle(empty_message)
                return
            self.start_discover_sync(
                tasks,
                label=sync_label,
                download_thumbs=download_thumbs,
                max_thumbs=max_thumbs,
                dialog=dialog,
            )

        def failed(error):
            if dialog is not None and dialog.isVisible():
                dialog._on_failed(error)
            else:
                self.notify(str(error), kind="error")

        self.run_job(plan_label, lambda cancel: planner(lib), done, failed, cancellable=False)

    def start_discover_sync(
        self,
        tasks,
        *,
        label="同步推荐缓存",
        download_thumbs=True,
        max_thumbs=80,
        dialog=None,
    ):
        if not self._can_start_discover_sync(dialog=dialog):
            return
        if not tasks:
            return
        runner = DiscoverSyncRunner(
            self.lib.path,
            self.lib.uuid,
            tasks,
            download_thumbs=download_thumbs,
            max_thumbs=max_thumbs,
            token=S.read_token(),
            parent=self,
        )
        self.discover_runner = runner
        self.net_jobs.add(runner)
        runner.progressed.connect(self._discover_progressed, Qt.ConnectionType.QueuedConnection)
        runner.finished_summary.connect(self._discover_finished, Qt.ConnectionType.QueuedConnection)
        runner.failed.connect(self._discover_failed, Qt.ConnectionType.QueuedConnection)
        runner.finished.connect(self._discover_thread_finished)
        if dialog is not None and dialog.isVisible():
            dialog.attach_runner(runner)
        elif self.discover_dialog is not None and self.discover_dialog.isVisible():
            self.discover_dialog.attach_runner(runner)
        self.status.idle(f"{label}（0/{len(tasks)}）")
        runner.start()

    @Slot(object)
    def _discover_progressed(self, prog):
        if self.closing:
            return
        if not self.busy:
            self.status.idle(f"同步：{prog.label}（{prog.done}/{prog.total}）")

    @Slot(object)
    def _discover_finished(self, summary):
        if self.closing or not self.lib:
            return
        if hasattr(self, "thumb_cache"):
            self.thumb_cache.clear()
        if summary.cancelled:
            msg = f"同步已取消（已完成 {summary.tasks_done}/{summary.tasks_total}，新增 {summary.new_items} 部）"
            kind = "done"
        else:
            msg = (
                f"同步完成：新增 {summary.new_items} 部 · 更新 {summary.updated_items} 部 · "
                f"新作 +{summary.new_radar}"
            )
            if summary.skipped_sites:
                msg += f" · 跳过 {', '.join(R.SITE_LABEL.get(s, s) for s in summary.skipped_sites)}"
            kind = "warn" if (summary.tasks_total and summary.tasks_failed >= summary.tasks_total) else "done"
        self.refresh_discover_views(message=msg, message_kind=kind)

    @Slot(object)
    def _discover_failed(self, error):
        if self.closing:
            return
        self.status.notice(f"同步出错：{error}", "warn")

    @Slot()
    def _discover_thread_finished(self):
        job = self.sender()
        self.net_jobs.discard(job)
        if self.discover_runner is job:
            self.discover_runner = None
        job.deleteLater()
        if self.closing and not self.net_jobs and not self.jobs:
            self.close()

    def start_full_discover_sync(self, options: discover_sync.SyncOptions, *, dialog=None):
        self._plan_and_start_discover_sync(
            "规划全量推荐同步",
            "全量推荐同步",
            lambda lib: discover_sync.plan_full_sync(lib, options),
            empty_message="缓存均在有效期内，没有需要同步的任务（可勾选「强制刷新」）",
            download_thumbs=options.download_thumbs,
            max_thumbs=options.max_thumbs,
            dialog=dialog,
        )

    def sync_brand_discover(self, brand_id: int):
        self._plan_and_start_discover_sync(
            "规划厂商同步",
            "同步厂商新作",
            lambda lib: discover_sync.plan_brand_sync(lib, brand_id, force=True),
            empty_message="该厂商暂无已绑定的站外链接，无法同步新作",
            download_thumbs=True,
        )

    def sync_radar_discover(self):
        opts = discover_sync.SyncOptions(
            followed_brands=True,
            top_brands=False,
            tag_combos=False,
            relations=False,
            download_thumbs=True,
            force=True,
        )
        self._plan_and_start_discover_sync(
            "规划新作雷达同步",
            "检查关注厂商新作",
            lambda lib: discover_sync.plan_full_sync(lib, opts),
            empty_message="已关注厂商暂无可同步的站外链接",
            download_thumbs=True,
        )

    def open_discover_sync(self):
        if not self.lib or self.busy:
            return
        if self.lib.readonly:
            self.notify("只读打开的库不能写入推荐同步缓存")
            return
        if self.discover_dialog is not None and self.discover_dialog.isVisible():
            self.discover_dialog.refresh_proxy_summary()
            self.discover_dialog._sync_running_state()
            self.discover_dialog.present()
            return
        self.discover_dialog = DiscoverSyncDialog(self)
        self.discover_dialog.present()

    def refresh_discover_views(self, *, message=None, message_kind="done"):
        if not self.lib or self.closing:
            return
        if self.busy:
            self.discover_refresh = (self.lib, message, message_kind)
            return
        lib = self.lib
        inputs = self._discover_inputs()
        def loaded(bundle):
            if self.lib is not lib or self.closing:
                return
            snap, idx = bundle
            self.apply_discover_snapshot(snap, idx)
            if message:
                self.status.notice(message, message_kind)
        self.run_job("刷新推荐缓存", lambda cancel: self._load_discover_bundle(lib, inputs), loaded, cancellable=False)

    def toggle_brand_follow(self, brand_id: int):
        if not self.lib or self.lib.readonly or self.busy or self.screenshot_mode:
            return
        lib = self.lib
        snap = self.library_page.discover
        followed = brand_id in snap.follows
        inputs = self._discover_inputs()
        def task(cancel):
            recommend.set_brand_follow(lib, brand_id, not followed)
            return self._load_discover_bundle(lib, inputs)
        def done(bundle):
            if self.lib is not lib or self.closing:
                return
            new_snap, idx = bundle
            self.apply_discover_snapshot(new_snap, idx)
            name = self.library_page.brands.get(brand_id)
            label = name.name if name else str(brand_id)
            self.status.idle(("已取消关注：" if followed else "已关注厂商：") + label)
        self.run_job("更新关注厂商", task, done, cancellable=False, writes_library=True)

    def sync_work_discover(self, work_id: int):
        self._plan_and_start_discover_sync(
            "规划单作推荐同步",
            "刷新相似推荐",
            lambda lib: discover_sync.plan_work_sync(lib, work_id, force=True),
            empty_message="该作品暂无可同步的站外关联或标签",
            download_thumbs=True,
        )

    def show_tidy(self):
        if not self.lib or self.busy:
            return
        self._set_page("tidy", self.tidy_page)
        self.tidy_page.reload()

    def show_sources(self):
        if not self.busy and self.lib:
            self._set_page("source", self.source_page)

    def show_scan(self):
        if not self.busy and self.lib:
            self._set_page("scan", self.scan_page)

    def show_transfer(self):
        if not self.busy:
            self._set_page("transfer", self.transfer_page)

    def choose_library(self):
        if self.busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择库文件", "", "GalPanel 2 库 (*.galdb)")
        if path:
            self.open_library_path(path)

    def new_library(self):
        if self.busy:
            return
        path, _ = QFileDialog.getSaveFileName(self, "选择新库位置", "", "GalPanel 2 库 (*.galdb)")
        if path:
            if not self._stop_tracking("library"):
                return
            self.ipc_bridge.stop()
            self._proposals_badge_seq += 1
            self.status.set_proposals_count(0)
            if self.lib:
                self.motion_queue.stop()
                self.lib.close()
                self.lib = None
            self.run_job("新建库", lambda cancel: self._create_library_file(path), self._opened,
                         lambda error: self._open_failed(error, path), cancellable=False)

    def open_library_path(self, path, select=None, after_load=None, *, _startup_mode=None):
        if not path or self.busy or not self._stop_tracking("library"):
            return
        if not self._pause_batch():
            self.notify("后台找资料还在停下，请稍后再试")
            return
        if not self._stop_discover():
            self.notify("后台推荐同步还在停下，请稍后再试")
            return
        self.motion_queue.stop()
        self.discover_refresh = None
        self._close_metadata_dialogs()
        self.ipc_bridge.stop()
        self._proposals_badge_seq += 1
        self.status.set_proposals_count(0)
        if self.lib:
            self.lib.close()
            self.lib = None
            self.review_page.clear_library_queue()
        self.home_page.clear_card_caches()
        self._prune_completed_trackers()
        self.scan_page.plan = None
        self.after_load = after_load
        self.run_job("打开库", lambda cancel: store.open_library(path, readonly=self.screenshot_mode, wait=5.0),
                     lambda lib: self._opened(lib, select, _startup_mode=_startup_mode),
                     lambda error: self._open_failed(error, path, select, _startup_mode=_startup_mode),
                     cancellable=False)

    def _record_last_opened(self, path: str) -> str | None:
        raw = self.settings.data.get("last_opened")
        last_map = dict(raw) if isinstance(raw, dict) else {}
        prev = last_map.pop(path, None)
        if not self.screenshot_mode:
            last_map[path] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            while len(last_map) > 16:
                del last_map[next(iter(last_map))]
            self.settings.data["last_opened"] = last_map
        return prev

    def _opened(self, lib, select=None, _startup_mode=None):
        self.lib = lib
        if not lib.readonly:
            motion_files.clean_temps(lib.path)
        self.home_page.clear_card_caches()
        self.status.right.setText(f"库版本 {lib.schema_version} · GalPanel 2")
        prev_opened = self._record_last_opened(lib.path)
        if not self.screenshot_mode:
            self.settings.remember(lib.path)
            if not lib.readonly:
                self.ipc_bridge.start(lib)
        self.refresh_proposals_badge()
        if _startup_mode == "launch":
            self.launch_page.prepare_loading(lib.path, prev_opened)
            self._set_page("launch", self.launch_page)
        elif _startup_mode == "home":
            self._set_page("home", self.home_page)
        else:
            self._set_page("library", self.library_page)
        self.reload_library(select)

    def _open_failed(self, error, path=None, select=None, _startup_mode=None):
        if isinstance(error, NeedsUpgrade) and path:
            self.upgrade_from_version = error.version
            if self.confirm_upgrade(path):
                def upgraded(result):
                    message = "已升级。备份在：" + result.backup_path
                    after = self.after_load
                    def ready():
                        self.status.notice(message, "done")
                        if after:
                            after()
                    self.open_library_path(path, select, after_load=ready, _startup_mode=_startup_mode)
                self.run_job("备份并升级库", lambda cancel: store.upgrade_library(path), upgraded,
                             lambda err: self._open_failed(err, path, select, _startup_mode=_startup_mode),
                             cancellable=False)
            else:
                self.after_load = None
                self.show_title()
            return
        self.show_title()
        if isinstance(error, LibraryLocked):
            self.notify("这个库已经在另一个窗口里打开了")
        else:
            self.notify(str(error), kind="error")

    def reload_library(self, select=None, *, message=None, message_kind=None):
        if not self.lib or self.busy:
            return
        lib = self.lib
        def loaded(projection):
            if select is not None and select not in projection[1] and self.screenshot_mode:
                raise KeyError(f"没有作品 {select}")
            self.library_page.set_data(projection, select)
            self.source_page.set_data(projection[3], projection[1])
            self.brands_page.refresh()
            self.header.set_brands_dot(self.brands_page.unread_radar_count() > 0)
            if self.screen == "archives":
                self.archives_page.refresh()
            elif self.screen == "home":
                self.home_page.refresh()
            elif self.screen == "launch":
                self.launch_page.on_library_loaded()
            if message:
                self.status.notice(message, message_kind)
            callback, self.after_load = self.after_load, None
            if callback:
                callback()
        label = message + " · 正在载入书架与封面" if message else "载入书架与封面"
        def failed(error):
            detail = "已取消" if isinstance(error, Cancelled) else "书架载入失败：" + str(error)
            text = message + " · " + detail if message else detail
            self.status.idle(text)
            if not isinstance(error, Cancelled):
                self.notify(text, kind="error")
        self.run_job(label, lambda cancel: load_projection(lib, cancel), loaded, failed, cancellable=False)

    def reload_after_editor(self, select):
        if not self.lib or self.closing:
            return
        if self.busy:
            self.editor_reload = (self.lib, select)
        else:
            self.reload_library(select)

    def confirm_upgrade(self, path: str) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle("升级库文件")
        version = getattr(self,'upgrade_from_version',None)
        if version not in (1,2,3,4,5):
            self.notify('无法确认库的版本', kind="error");return False
        text = {1:'一', 2:'二', 3:'三', 4:'四', 5:'五'}[version]
        extra = '（以及游玩记录）' if version==1 else ''
        box.setText(f"这个库是第{text}版格式。要使用书架整理{extra}，需要先升级到第六版。\n"
                    f"升级前会在同一个目录存一份备份（<文件名>.v{version}-<时间>.bak）。\n"
            "升级后，第五版及更老的蔵書帖就打不开它了。")
        yes = box.addButton("备份并升级", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        return box.clickedButton() is yes

    def confirm_stop_tracking(self, title: str, action: str) -> bool:
        words, button = {"close": ("关闭蔵書帖", "停止计时并关闭"),
                         "title": ("返回标题画面", "停止计时并返回"),
                         "library": ("打开别的库", "停止计时并打开")}[action]
        box = QMessageBox(self)
        box.setWindowTitle("还在游玩")
        box.setText(f"「{title}」还在运行。{words}会停止计时，游戏本身不会被关掉。")
        yes = box.addButton(button, QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        return box.clickedButton() is yes

    def _stop_tracking(self, action):
        if not self.trackers:
            return True
        active = list(self.trackers.items())
        titles = [self._tracker_title(t) for _, t in active]
        title_arg = titles[0] if len(titles) == 1 else "」、「".join(titles)
        if not self.confirm_stop_tracking(title_arg, action):
            return False
        for _, tracker in active:
            tracker.stop()
        still_alive = []
        for wid, tracker in active:
            tracker.join(3)
            thread = getattr(tracker, "_thread", None)
            if thread and thread.is_alive():
                still_alive.append((wid, tracker))
                continue
            result = self._tracking_results.get(tracker)
            if result is not None:
                self._tracker_ended(tracker, result, refresh=False)
            else:
                self._stopped_trackers.add(tracker)
                if self.trackers.get(wid) is tracker:
                    del self.trackers[wid]
                self._tracker_seconds.pop(tracker, None)
                self._tracker_titles.pop(tracker, None)
                self._handle_companion_on_tracker_end(tracker, natural=False)
        self._refresh_playing_status()
        self.library_page.detail.update_start()
        self.library_page.view.viewport().update()
        self.home_page.sync_play_state()
        if still_alive:
            # The library remains open until the final write has actually returned.
            self.status.idle("正在保存计时，请稍后再试")
            return False
        return True

    @Slot(object, object)
    def _companion_done(self, callback, result):
        if callable(callback):
            callback(result)

    @Slot(object, object)
    def _companion_failed(self, callback, error):
        if callable(callback):
            callback(error)

    def _run_companion_async(self, fn, on_done=None, on_error=None):
        """Run companion process operations on a daemon thread without blocking DB jobs or closeEvent."""
        signals = self.companion_signals

        def worker():
            try:
                res = fn()
            except Exception as exc:  # noqa: BLE001
                if not self.closing:
                    try:
                        signals.failed.emit(on_error, exc)
                    except RuntimeError:
                        pass
                return
            if not self.closing:
                try:
                    signals.done.emit(on_done, res)
                except RuntimeError:
                    pass

        thread = threading.Thread(target=worker, name="GalPanel2 companion", daemon=True)
        thread.start()
        return thread

    def _stop_companion_async(self, pid: int, exe_path: str) -> None:
        self._run_companion_async(lambda: self.companion.stop_launched(pid, exe_path))

    def _call_companion_ensure_running(self, cfg: TranslatorConfig, *, force_launch: bool = False, game: GameContext | None = None):
        fn = self.companion.ensure_running
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_game = "game" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            accepts_game = True
        if accepts_game:
            return fn(cfg, force_launch=force_launch, game=game)
        return fn(cfg, force_launch=force_launch)

    def _has_other_pending_companion(self, exe_key: str, exclude_tracker) -> bool:
        if not exe_key:
            return False
        for t, (k, close_with_game) in self._pending_companion_keys.items():
            if t is not exclude_tracker and k == exe_key and close_with_game:
                return True
        return False

    def _is_tracker_active(self, tracker) -> bool:
        return any(t is tracker for t in self.trackers.values())

    def _handle_companion_on_tracker_end(self, tracker, *, natural: bool) -> None:
        comp = self._launched_companion.pop(tracker, None)
        handled = False
        for exe_key, entry in list(self._managed_companions.items()):
            if tracker not in entry["trackers"]:
                continue
            handled = True
            entry["trackers"].discard(tracker)
            entry["trackers"] = {t for t in entry["trackers"] if self._is_tracker_active(t)}
            if not entry["trackers"] and not self._has_other_pending_companion(exe_key, tracker):
                self._managed_companions.pop(exe_key, None)
                if natural and entry["pid"] is not None:
                    self._stop_companion_async(entry["pid"], entry["exe_path"])
        if not handled and comp is not None:
            if natural and not any(v == comp for v in self._launched_companion.values()):
                self._stop_companion_async(comp[0], comp[1])
        if natural and tracker in self._pending_companion_trackers:
            self._natural_ended_trackers.add(tracker)

    def _launch_companion_for_game(self, tracker, translator_cfg: TranslatorConfig, game_ctx: GameContext | None) -> None:
        exe_key = _norm_win_path(translator_cfg.exe_path.strip()) if translator_cfg.exe_path.strip() else ""
        self._pending_companion_trackers.add(tracker)
        if exe_key:
            self._pending_companion_keys[tracker] = (exe_key, translator_cfg.close_with_game)

        def on_done(outcome):
            self._pending_companion_trackers.discard(tracker)
            self._pending_companion_keys.pop(tracker, None)
            natural_ended = tracker in self._natural_ended_trackers
            self._natural_ended_trackers.discard(tracker)
            if self.closing:
                return
            if outcome is not None and outcome.message:
                self.last_message = outcome.message
                self.status.notice(outcome.message, "done" if outcome.ok else "info")
            if outcome is None or not exe_key or not translator_cfg.close_with_game:
                return
            if outcome.status == "launched" and outcome.pid is not None:
                entry = self._managed_companions.get(exe_key)
                if entry is None:
                    entry = {"pid": outcome.pid, "exe_path": translator_cfg.exe_path, "trackers": set()}
                else:
                    entry["pid"] = outcome.pid
                    entry["exe_path"] = translator_cfg.exe_path
                entry["trackers"] = {t for t in entry["trackers"] if self._is_tracker_active(t)}
                for active_t in entry["trackers"]:
                    self._launched_companion[active_t] = (outcome.pid, translator_cfg.exe_path)
                if self._is_tracker_active(tracker):
                    entry["trackers"].add(tracker)
                    self._launched_companion[tracker] = (outcome.pid, translator_cfg.exe_path)
                    self._managed_companions[exe_key] = entry
                elif entry["trackers"] or self._has_other_pending_companion(exe_key, tracker):
                    self._managed_companions[exe_key] = entry
                elif natural_ended:
                    self._managed_companions.pop(exe_key, None)
                    self._stop_companion_async(outcome.pid, translator_cfg.exe_path)
            elif outcome.status in ("reused_process", "reused_api", "reused_cooldown"):
                entry = self._managed_companions.get(exe_key)
                if entry is None and self._has_other_pending_companion(exe_key, tracker):
                    entry = {"pid": None, "exe_path": translator_cfg.exe_path, "trackers": set()}
                    self._managed_companions[exe_key] = entry
                if entry is not None:
                    entry["trackers"] = {t for t in entry["trackers"] if self._is_tracker_active(t)}
                    if self._is_tracker_active(tracker):
                        entry["trackers"].add(tracker)
                        if entry["pid"] is not None:
                            self._launched_companion[tracker] = (entry["pid"], entry["exe_path"])
                    elif (
                        natural_ended
                        and not entry["trackers"]
                        and not self._has_other_pending_companion(exe_key, tracker)
                        and entry["pid"] is not None
                    ):
                        self._managed_companions.pop(exe_key, None)
                        self._stop_companion_async(entry["pid"], entry["exe_path"])

        def on_error(exc):
            self._pending_companion_trackers.discard(tracker)
            self._pending_companion_keys.pop(tracker, None)
            self._natural_ended_trackers.discard(tracker)
            if exe_key and exe_key in self._managed_companions:
                entry = self._managed_companions[exe_key]
                entry["trackers"] = {t for t in entry["trackers"] if self._is_tracker_active(t)}
                if (
                    not entry["trackers"]
                    and not self._has_other_pending_companion(exe_key, tracker)
                    and not self.closing
                    and entry["pid"] is not None
                ):
                    self._managed_companions.pop(exe_key, None)
                    self._stop_companion_async(entry["pid"], entry["exe_path"])
            if self.closing:
                return
            msg = f"翻译伴侣联动异常：{exc}（游戏与计时正常运行）"
            self.last_message = msg
            self.status.notice(msg, "info")

        self._run_companion_async(
            lambda: self._call_companion_ensure_running(translator_cfg, game=game_ctx),
            on_done,
            on_error,
        )

    def start_game(self, work_id: int, copy_id: int | None = None) -> None:
        if work_id in self.trackers:
            running_title = self._tracker_title(self.trackers[work_id])
            self.notify(f"「{running_title}」已经在运行了")
            return
        if not self.lib or self.lib.readonly or self.busy:
            return
        lib = self.lib
        title = self.library_page.details[work_id].title if work_id in self.library_page.details else str(work_id)
        translator_cfg = TranslatorConfig.from_dict(self.settings.data.get("translator"))

        def task(cancel):
            cid = copy_id if copy_id is not None else launchopts.default_copy(lib, work_id)
            spec = launchopts.resolve_launch(lib, cid)
            if spec.work_id != work_id:
                raise ValueError("副本不属于这部作品")
            try:
                copy_trans = translation.get_copy_translation(lib, cid)
            except Exception:
                copy_trans = translation.CopyTranslation(cid, "off", "")

            def ended(result):
                # Pure Python result storage lets confirmed close show a write error after join,
                # even before Qt delivers the queued signal. Widgets are only touched by slots.
                self._tracking_results[tracker] = result
                self.tracking_signals.ended.emit(tracker, result)

            tracker = Tracker(
                lib,
                spec,
                on_tick=lambda seconds: self.tracking_signals.tick.emit(tracker, seconds),
                on_end=ended,
            )
            tracker.start()
            return tracker, spec, copy_trans

        def started(result):
            if isinstance(result, tuple) and len(result) == 3:
                tracker, spec, copy_trans = result
            elif isinstance(result, tuple) and len(result) == 2:
                tracker, copy_trans = result[0], None
                spec = getattr(tracker, "spec", None)
            else:
                tracker = result
                spec = getattr(tracker, "spec", None)
                copy_trans = None
            self._tracker_titles[tracker] = title
            try:
                tracker.title = title
            except Exception:
                pass
            self.trackers[work_id] = tracker
            self._tracker_seconds[tracker] = getattr(tracker, "seconds", 0)
            self.library_page.detail.update_start()
            self.library_page.view.viewport().update()
            self.home_page.sync_play_state()
            self._tracker_tick(tracker, tracker.seconds)
            if tracker in self._early_ends:
                self._tracker_ended(tracker, self._early_ends.pop(tracker))
                return
            if not self.closing and copy_trans is not None:
                if copy_trans.mode == "companion":
                    pid = getattr(getattr(tracker, "process", None), "pid", None)
                    game_ctx = GameContext(pid, spec.exe_path, spec.cwd, title) if spec is not None else None
                    self._launch_companion_for_game(tracker, translator_cfg, game_ctx)
                elif copy_trans.mode == "guide":
                    msg = "当前作品使用「仅引擎外挂指引」模式，未自动拉起翻译伴侣"
                    self.last_message = msg
                    self.status.notice(msg, "done")

        self.run_job(
            "启动游戏",
            task,
            started,
            lambda error: self._launch_failed(error, work_id, copy_id),
            cancellable=False,
        )

    def _launch_failed(self, error, work_id, copy_id):
        if self.closing:
            self.last_message = str(error)
            self.status.idle(str(error))
            return
        if not isinstance(error, NotLaunchable):
            self.notify(str(error), kind="error")
            return
        work = self.library_page.details.get(work_id)
        cp = next((c for c in work.copies if c.id == copy_id), None) if work else None
        if cp is None and work and work.copies:
            cp = work.copies[0]
        messages = {"archive": "压缩包不能直接启动", "copy_missing": f"这份副本的目录不在了：{cp.path if cp else ''}",
                    "bad_exe_path": "启动文件不在这份副本的目录里，请在「启动设置」里重新选",
                    "no_copy": "这部作品没有登记副本"}
        if error.reason == "no_exe" and cp:
            relative = choose_executable(self, cp)
            if relative is not None:
                lib = self.lib
                self.run_job("保存启动文件", lambda cancel: launchopts.set_launch_options(lib, cp.id, relative,
                             launchopts.get_launch_options(lib, cp.id).args),
                             lambda _: self.start_game(work_id, cp.id), cancellable=False)
            return
        if error.reason == "exe_missing" and cp:
            lib = self.lib
            def options_read(opts):
                rel = opts.exe_relpath if opts.exe_relpath is not None else opts.scan_exe_relpath
                exe = ntpath.join(cp.path, rel or "")
                self.notify(f"启动文件不见了：{exe}。在「启动设置」里重新选一个吧。", kind="error")
            self.run_job("读取启动设置", lambda cancel: launchopts.get_launch_options(lib, cp.id), options_read,
                         cancellable=False)
            return
        self.notify(messages.get(error.reason, str(error)), kind="error")

    @Slot(object, int)
    def _tracker_tick(self, tracker, seconds):
        if self._is_tracker_active(tracker):
            self._tracker_seconds[tracker] = seconds
            self._refresh_playing_status()

    @Slot(object, object)
    def _tracker_ended(self, tracker, result, *, refresh=True):
        if tracker in self._completed_trackers:
            return
        is_active = self._is_tracker_active(tracker)
        is_stopped = tracker in self._stopped_trackers
        if not is_active and not is_stopped:
            if self.busy and self.active_job.label == "启动游戏":
                self._early_ends[tracker] = result
            return
        title = self._tracker_title(tracker)
        self._completed_trackers.add(tracker)
        self._tracking_results.pop(tracker, None)
        self._stopped_trackers.discard(tracker)
        self._tracker_seconds.pop(tracker, None)
        self._tracker_titles.pop(tracker, None)
        for wid, active in list(self.trackers.items()):
            if active is tracker:
                del self.trackers[wid]
        self._refresh_playing_status()
        self.library_page.detail.update_start()
        self.library_page.view.viewport().update()
        self.home_page.sync_play_state()
        self._handle_companion_on_tracker_end(tracker, natural=(refresh and not self.closing))
        if isinstance(result, Exception):
            message = f"计时没能写进库：{result}。下次打开这个库时会按最后一次记录恢复。"
            if self.closing:
                self.last_message = message
                self.status.idle(message)
            else:
                self.notify(message, kind="error")
            return
        message = f"「{title}」本次游玩 {play.format_duration(result.seconds)}"
        self.last_message = message
        self.status.idle(message)
        if refresh and self.lib is tracker.lib and not self.closing:
            self.refresh_play_views(message=message)

    def launch_settings(self, work_id, copy_id=None):
        if not self.lib or self.lib.readonly or self.busy:
            return
        work = self.library_page.details.get(work_id)
        if not work or not any(cp.kind == "folder" for cp in work.copies):
            return
        lib = self.lib

        def read(cancel):
            folders = [cp for cp in work.copies if cp.kind == "folder"]
            options = {cp.id: launchopts.get_launch_options(lib, cp.id) for cp in folders}
            translations = {cp.id: translation.get_copy_translation(lib, cp.id) for cp in folders}
            detected = {cp.id: engines.detect_engine(cp.path) for cp in folders}
            return options, translations, detected

        def loaded(data):
            options, translations, detected = data
            self.launch_dialog = LaunchDialog(
                self, work, options, copy_id, translations=translations, engines=detected
            )
            self.launch_dialog.open()

        self.run_job("读取启动设置", read, loaded, cancellable=False)

    def launch_companion_manual(self):
        if self.screenshot_mode or self.closing:
            return
        cfg = TranslatorConfig.from_dict(self.settings.data.get("translator"))

        def done(outcome):
            if self.closing:
                return
            self.last_message = outcome.message
            self.status.notice(outcome.message, "done" if outcome.ok else "error")

        def failed(err):
            if self.closing:
                return
            self.notify(str(err), kind="error")

        self._run_companion_async(
            lambda: self._call_companion_ensure_running(cfg, force_launch=True),
            done,
            failed,
        )

    def check_copy_engine(self, path, callback=None):
        """Quiet read-only engine detection off the UI thread."""
        if not path or self.screenshot_mode or self.closing:
            return False
        lib = self.lib
        job = Job(lambda cancel: engines.detect_engine(path), self)
        job.library = lib
        job.file_callback = callback
        self.file_jobs.add(job)
        job.result.connect(self._file_result)
        job.failed.connect(self._file_failed)
        job.finished.connect(self._file_finished)
        try:
            job.start()
        except Exception:
            self.file_jobs.discard(job)
            job.deleteLater()
            return False
        return True

    def show_record(self):
        if self.lib and not self.busy:
            self._set_page("record", self.record_page)
            self.reload_record()

    def reload_record(self):
        if not self.lib or self.busy:
            return
        lib = self.lib
        self.run_job("载入游玩记录", lambda cancel: load_record(lib), self.record_page.set_data, cancellable=False)

    def refresh_play_views(self, select=None, *, message=None):
        if not self.lib or self.closing:
            return
        if select is None and self.library_page.detail.work:
            select = self.library_page.detail.work.id
        if self.busy:
            self.play_refresh = (self.lib, select, message)
            return
        lib = self.lib
        def loaded(data):
            projection, record = data
            self.library_page.set_data(projection, select)
            self.source_page.set_data(projection[3], projection[1])
            self.record_page.set_data(record)
            if self.screen == "home":
                self.home_page.refresh()
            if message:
                self.status.idle(message)
        self.run_job("刷新游玩记录", lambda cancel: (load_projection(lib,cancel), load_record(lib)), loaded,
                     cancellable=False)

    def start_scan(self, source_id):
        if not self.lib or self.busy:
            return
        lib = self.lib
        self._set_page("scan", self.scan_page)
        self.scan_page.notice.setText("正在扫描。计划完成前不会写入库。")
        self.run_job("计划扫描（尚未写入）", lambda cancel: scanning.plan_scan(lib, source_id, cancel=cancel),
                     self.scan_page.set_plan)

    def check_files(self, work_ids=None):
        if not self.lib or self.busy or self.screenshot_mode:
            return
        lib = self.lib
        def completed(result):
            message = f"检查 {result.checked} 份 · 可访问 {result.ok} · 不在 {result.missing} · 错误 {result.error}"
            self.reload_library(message=message)
        self.run_job("检查已登记副本", lambda cancel: scanning.check_availability(lib, work_ids, cancel=cancel), completed,
                     writes_library=True)

    def check_work_files(self, work_id, callback=None):
        """Quiet per-work stat check; never consumes the busy slot or reloads."""
        if not self.lib or self.lib.readonly or self.busy or self.screenshot_mode or self.closing:
            return False
        lib = self.lib
        job = Job(lambda cancel: scanning.check_work_copies(lib, work_id), self)
        job.library = lib
        job.work_id = work_id
        job.file_callback = callback
        self.file_jobs.add(job)
        job.result.connect(self._file_result)
        job.failed.connect(self._file_failed)
        job.finished.connect(self._file_finished)
        try:
            job.start()
        except Exception:
            self.file_jobs.discard(job)
            job.deleteLater()
            return False
        return True

    @Slot(object)
    def _file_result(self, states):
        job = self.sender()
        if self.closing or job.library is not self.lib or job.file_callback is None:
            return
        try:
            job.file_callback(states)
        except Exception as error:
            # The user asked for this to stay silent; keep a trace for tests
            # and for the status line's last message, not a popup.
            self.last_message = f"文件自检失败：{error}"

    @Slot(object)
    def _file_failed(self, error):
        self.last_message = f"文件自检失败：{error}"

    @Slot()
    def _file_finished(self):
        job = self.sender()
        self.file_jobs.discard(job)
        job.deleteLater()
        if self.closing and not self.file_jobs and not self.jobs:
            self.close()

    def edit_work(self, work_id, focus_notes=False):
        if not self.lib or self.busy or self.screenshot_mode:
            return
        from galpanel2.core import meta
        lib=self.lib
        def read(cancel):
            from galpanel2.core import binding
            return (repo.get_work(lib,work_id),meta.list_work_meta(lib),meta.list_brands(lib),meta.list_tags(lib),meta.list_tag_groups(lib),binding.get_info(lib,work_id))
        def loaded(data):
            work,metas,brands,tags,groups,info=data
            self.library_page.infos[work_id]=info
            dialog=Editor(self,work,focus_notes)
            dialog.brand_input.set_items(brands);dialog.tag_input.set_items(tags,groups)
            dialog.brand_input.set_ids(metas[work_id].brand_ids);dialog.tag_input.set_ids(metas[work_id].tag_ids)
            self.editor=dialog
            dialog.show()
        self.run_job('载入编辑作品',read,loaded,lambda error:self.reload_library() if isinstance(error,KeyError) else self.notify(str(error), kind="error"),cancellable=False)

    def open_brand_tidy(self):
        if not self.lib or self.busy:return
        if getattr(self,'brand_tidy',None) is not None:
            self.brand_tidy.close()
        self.brand_tidy=BrandTidyDialog(self)
        self.brand_tidy.present();self.brand_tidy.reload()

    def open_tag_manager(self):
        if not self.lib or self.busy:return
        if getattr(self,'tag_manager',None) is not None:
            self.tag_manager.close()
        self.tag_manager=TagManagerDialog(self)
        self.tag_manager.present();self.tag_manager.reload()

    def hide_works(self, ids, hidden=True):
        if not ids or not self.lib or self.busy or self.screenshot_mode:
            return
        expected = {wid: self.library_page.details[wid].revision for wid in ids}
        lib = self.lib
        def task(cancel):
            with lib.transaction():
                for wid, revision in expected.items():
                    repo.edit_work(lib, wid, revision, hidden=hidden)
        self.run_job("隐藏作品" if hidden else "取消隐藏", task, lambda _: self.reload_library(),
                     self._mutation_failed, cancellable=False)

    def _mutation_failed(self, error):
        if isinstance(error, WriteConflict):
            self.notify("这部作品刚被别处改过，已重新载入")
        else:
            self.notify(str(error), kind="error")
        self.reload_library()

    def remove_work(self, work_id):
        if self.is_work_playing(work_id):
            self.notify("这部作品正在游玩，结束后再移除。")
            return
        if self.busy or self.screenshot_mode:
            return
        expected = self.library_page.details[work_id].revision
        if QMessageBox.question(self, "从书架移除", "只删除库里的记录，不删除磁盘上的文件。确定移除？") == QMessageBox.StandardButton.Yes:
            self.release_motion(work_id)
            self.run_job("移除作品记录", lambda cancel: repo.remove_work(self.lib, work_id, expected),
                         lambda _: self.reload_library(), self._mutation_failed, cancellable=False)

    # ---------------------------------------------------------- cold storage
    @staticmethod
    def _gb(size):
        return f"{max(0, int(size or 0)) / storage.GIB:.1f}"

    def _storage_items(self, work_ids, action):
        if not self.lib:
            return []
        state = storage.list_storage(self.lib)
        items, seen = [], set()
        for work_id in work_ids:
            detail = self.library_page.details.get(work_id)
            if detail is None:
                continue
            for copy in detail.copies:
                if copy.id in seen:
                    continue
                item = state.get(copy.id)
                location = item.location if item is not None else "常用"
                if action in ("cold", "move") and location != "常用":
                    continue
                if action == "restore" and location != "冷藏":
                    continue
                if action == "delete" and location == "已删除":
                    continue
                seen.add(copy.id)
                items.append({"copy_id": copy.id, "work_id": work_id, "title": detail.title,
                              "path": copy.path, "kind": copy.kind,
                              "size_bytes": int(copy.size_bytes or 0), "location": location,
                              "source_id": copy.source_id})
        return items

    def cold_works(self, work_ids):
        self._storage_action("cold", work_ids)

    def restore_works(self, work_ids):
        self._storage_action("restore", work_ids)

    def delete_work_files(self, work_ids):
        self._storage_action("delete", work_ids)

    def _storage_action(self, action, work_ids):
        if not self.lib or self.busy or self.screenshot_mode or any(self.is_work_playing(wid) for wid in work_ids):
            return
        items = self._storage_items(work_ids, action)
        if not items:
            return
        chosen = self.ask_storage(action, items)
        if not chosen:
            return
        item_ids = {item["copy_id"] for item in items}
        chosen = [copy_id for copy_id in dict.fromkeys(chosen) if copy_id in item_ids]
        if not chosen:
            return
        selected = [item for item in items if item["copy_id"] in set(chosen)]
        if not selected:
            return
        lib = self.lib
        page = self.library_page
        select = page.detail.work.id if page.detail_open() and page.detail.work else None
        log_path = os.path.join(os.path.dirname(lib.path), "storage-log.jsonl")
        if action in ("cold", "restore"):
            cold_root = self.settings.data.get("cold_root") or storage.DEFAULT_COLD_ROOT
            try:
                moves = storage.plan_moves(lib, chosen, action, cold_root if action == "cold" else None)
            except storage.StorageError as error:
                QMessageBox.warning(self, "冷藏到机械盘" if action == "cold" else "搬回常用盘", str(error))
                return
            label = "冷藏" if action == "cold" else "搬回常用盘"
            signals = StorageSignals(self)
            titles = {item["path"]: item["title"] for item in selected}
            verb = "冷藏中" if action == "cold" else "搬回中"
            signals.progress.connect(self._storage_progress, Qt.ConnectionType.QueuedConnection)

            def progress(done, total, src):
                signals.progress.emit(f"{verb} {done / storage.GIB:.1f} / {total / storage.GIB:.1f} GB"
                                      f" · {titles.get(src, '')}")

            left = []

            def task(cancel):
                return storage.run_moves(lib, moves, cancel=cancel, progress=progress,
                                         log_path=log_path, left=left)

            def completed(result):
                count = len({item["work_id"] for item in selected if item["copy_id"] in set(result)})
                message = f"已冷藏 {count} 部" if action == "cold" else f"已搬回 {count} 部"
                if left:
                    message += f"；有 {len(left)} 部原文件没删干净，详见 storage-log.jsonl"
                self.reload_library(select, message=message, message_kind=None if left else "done")

            self.run_job(label, task, completed,
                         lambda error: self._storage_failed(action, chosen, select, left, error),
                         cancellable=True, writes_library=True)
            return

        def task(cancel):
            return storage.delete_copies(lib, chosen, log_path=log_path)

        def completed(result):
            count = len({item["work_id"] for item in selected if item["copy_id"] in set(result)})
            self.reload_library(select, message=f"已删除 {count} 部的游戏文件", message_kind="done")

        self.run_job("删除游戏文件", task, completed,
                     lambda error: self._storage_failed(action, chosen, select, None, error),
                     cancellable=False, writes_library=True)

    def _storage_done_count(self, action, copy_ids):
        if not self.lib:
            return 0
        try:
            state = storage.list_storage(self.lib)
        except Exception:  # noqa: BLE001 - only used to make a message
            return 0
        wanted = {"cold": "冷藏", "restore": "常用", "delete": "已删除"}.get(action)
        if wanted is None:
            return 0
        return sum(1 for copy_id in copy_ids
                   if copy_id in state and state[copy_id].location == wanted)

    def _storage_failed(self, action, copy_ids, select, left, error):
        done = self._storage_done_count(action, copy_ids)
        self.reload_library(select)
        cancelled = isinstance(error, storage.Cancelled)
        if cancelled:
            text = f"已取消：已完成 {done} 部，其余没动"
        else:
            text = f"{error}（已完成 {done} 部，其余没动）"
        if left:
            text += f"；有 {len(left)} 部原文件没删干净，详见 storage-log.jsonl"
        self.notify(text, kind="info" if cancelled else "error")

    def _storage_progress(self, text):
        self.status.message.setText(text)

    # ---------------------------------------------------------- move folders
    @staticmethod
    def _source_label(source):
        return (source.label or "").strip() or source.path

    def _free_gb(self, path):
        try:
            return shutil.disk_usage(path).free
        except OSError:
            return None

    def move_works(self, work_ids):
        """Move common copies of the selected works to another game folder."""
        if not self.lib or self.busy or self.screenshot_mode or any(self.is_work_playing(wid) for wid in work_ids):
            return
        items = self._storage_items(work_ids, "move")
        if not items:
            return
        target_id = self.ask_move_target(items)
        if target_id is None:
            return
        chosen = [item["copy_id"] for item in items]
        lib = self.lib
        try:
            moves = storage.plan_moves(lib, chosen, "move", target_source_id=target_id)
        except storage.StorageError as error:
            QMessageBox.warning(self, "移到其他游戏目录", str(error))
            return
        if not moves or not self.confirm_moves(moves):
            return
        target = next((source for source in repo.list_sources(lib) if source.id == target_id),
                      None)
        target_name = self._source_label(target) if target is not None else f"目录 {target_id}"
        page = self.library_page
        select = page.detail.work.id if page.detail_open() and page.detail.work else None
        log_path = os.path.join(os.path.dirname(lib.path), "storage-log.jsonl")
        signals = StorageSignals(self)
        titles = {item["path"]: item["title"] for item in items}
        work_by_copy = {item["copy_id"]: item["work_id"] for item in items}
        signals.progress.connect(self._storage_progress, Qt.ConnectionType.QueuedConnection)

        def progress(done, total, src):
            signals.progress.emit(f"移动中 {done / storage.GIB:.1f} / {total / storage.GIB:.1f} GB"
                                  f" · {titles.get(src, '')}")

        left = []

        def task(cancel):
            return storage.run_moves(lib, moves, cancel=cancel, progress=progress,
                                     log_path=log_path, left=left)

        def completed(result):
            done = set(result)
            count = len({work_by_copy[move.copy_id] for move in moves
                         if move.copy_id in done and move.copy_id in work_by_copy})
            message = f"已把 {count} 部移到 {target_name}"
            if left:
                message += f"；有 {len(left)} 部原文件没删干净，详见 storage-log.jsonl"
            self.reload_library(select, message=message, message_kind=None if left else "done")

        self.run_job("移到其他游戏目录", task, completed,
                     lambda error: self._move_failed(moves, select, left, error),
                     cancellable=True, writes_library=True)

    def ask_move_target(self, items):
        """Pick one of the other game folders; returns its source id or None."""
        if not self.lib:
            return None
        current = {item.get("source_id") for item in items if item.get("source_id") is not None}
        sources = [source for source in repo.list_sources(self.lib) if source.id not in current]
        if not sources:
            QMessageBox.information(self, "移到其他游戏目录",
                                    "库里还没有另一个游戏目录。先在「游戏目录」页添加一个。")
            return None
        dialog = QDialog(self)
        dialog.setWindowTitle("移到其他游戏目录")
        dialog.resize(680, 220)
        box = QVBoxLayout(dialog)
        box.addWidget(QLabel(f"把 {len({item['work_id'] for item in items})} 部作品的 "
                             f"{len(items)} 份副本移到："))
        combo = QComboBox()
        for source in sources:
            free = self._free_gb(source.path)
            room = f"剩余 {self._gb(free)} GB" if free is not None else "剩余空间未知"
            label = (source.label or "").strip()
            text = f"{label + ' · ' if label else ''}{source.path}  ·  {room}"
            combo.addItem(text, source.id)
        box.addWidget(combo)
        note = QLabel("会保留游戏目录里的相对路径；冷藏中或已删除的副本不能移动。")
        note.setWordWrap(True)
        box.addWidget(note)
        box.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = Button(self, "取消", dialog.reject)
        confirm = Button(self, "下一步：确认搬移", primary=True)
        confirm.clicked.connect(dialog.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(confirm)
        box.addLayout(buttons)
        if not dialog.exec():
            return None
        return combo.currentData()

    def confirm_moves(self, moves) -> bool:
        total = sum(move.size_bytes for move in moves)
        lines = [f"{move.src}\n  →  {move.dst}" for move in moves[:12]]
        if len(moves) > 12:
            lines.append(f"…… 还有 {len(moves) - 12} 份")
        box = QMessageBox(self)
        box.setWindowTitle("移到其他游戏目录")
        box.setText(f"移动 {len(moves)} 份副本，共 {self._gb(total)} GB？")
        box.setInformativeText("\n\n".join(lines))
        move = box.addButton("开始搬移", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(move)
        box.exec()
        return box.clickedButton() is move

    def _moved_count(self, moves):
        if not self.lib:
            return 0
        try:
            state = storage.list_storage(self.lib)
        except Exception:  # noqa: BLE001 - only used to make a message
            return 0
        return sum(1 for move in moves if move.copy_id in state
                   and state[move.copy_id].path == move.dst)

    def _move_failed(self, moves, select, left, error):
        done = self._moved_count(moves)
        self.reload_library(select)
        cancelled = isinstance(error, storage.Cancelled)
        if cancelled:
            text = f"已取消：已移动 {done} 份，其余没动"
        else:
            text = f"{error}（已移动 {done} 份，其余没动）"
        if left:
            text += f"；有 {len(left)} 部原文件没删干净，详见 storage-log.jsonl"
        self.notify(text, kind="info" if cancelled else "error")

    # ---------------------------------------------------------- merge library
    def merge_library(self, src_path):
        if not self.lib or self.busy or self.screenshot_mode or self.lib.readonly:
            return
        lib = self.lib
        select = self.library_page.detail.work.id \
            if self.library_page.detail_open() and self.library_page.detail.work else None
        signals = StorageSignals(self)
        signals.progress.connect(self._storage_progress, Qt.ConnectionType.QueuedConnection)

        def progress(done, total, title):
            signals.progress.emit(f"合并中 {done}/{total} · {title}")

        def task(cancel):
            return merge.merge_library(lib, src_path, cancel=cancel, progress=progress)

        def completed(result):
            message = (f"已合并：新增 {result.works_created} 部作品，"
                       f"{result.copies_attached} 份副本挂到已有作品，"
                       f"跳过 {result.copies_skipped} 份已存在的副本，"
                       f"新增 {result.sources_added} 个目录、{result.covers_copied} 张封面。"
                       f"备份：{result.backup_path}")
            self.reload_library(select, message=message, message_kind="done")

        self.run_job("合并另一个库", task, completed, None,
                     cancellable=True, writes_library=True)

    def ask_storage(self, action, items):
        """Ask the user which copies to move/delete; [] or None means cancel."""
        if action not in ("cold", "restore", "delete"):
            raise ValueError(action)
        if not items:
            return []
        grouped = {}
        for item in items:
            grouped.setdefault(item["work_id"], []).append(item)
        multiple_copies = any(len(group) > 1 for group in grouped.values())
        if action == "delete":
            if len(grouped) == 1 and not multiple_copies:
                return self._ask_delete_single(items[0])
            if not multiple_copies:
                return self._ask_delete_batch(items, grouped)
            return self._ask_storage_choice(action, items, grouped)
        if multiple_copies:
            return self._ask_storage_choice(action, items, grouped)
        return self._ask_move(action, items, grouped)

    def _ask_delete_single(self, item):
        box = QMessageBox(self)
        box.setWindowTitle("删除游戏文件")
        box.setText(f"永久删除《{item['title']}》的游戏文件？")
        box.setInformativeText(f"{item['path']}\n{self._gb(item['size_bytes'])} GB\n"
                               "删了找不回。卡片、封面和游玩记录会保留，标为“已删除”。")
        delete = box.addButton("删除", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        delete.setStyleSheet("color:#e2557b")
        box.exec()
        return [item["copy_id"]] if box.clickedButton() is delete else []

    def _ask_delete_batch(self, items, grouped):
        total = sum(item["size_bytes"] for item in items)
        lines = []
        for group in grouped.values():
            item = group[0]
            lines.append(f"《{item['title']}》\n{item['path']} · {self._gb(item['size_bytes'])} GB")
        box = QMessageBox(self)
        box.setWindowTitle("删除游戏文件")
        box.setText(f"永久删除以下 {len(grouped)} 部作品的游戏文件？\n\n" + "\n\n".join(lines))
        box.setInformativeText(f"合计 {self._gb(total)} GB。删了找不回。卡片、封面和游玩记录会保留，"
                               "标为“已删除”。")
        delete = box.addButton(f"全部删除（{len(grouped)} 部，{self._gb(total)} GB）",
                               QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        delete.setStyleSheet("color:#e2557b")
        box.exec()
        return [item["copy_id"] for item in items] if box.clickedButton() is delete else []

    def _ask_storage_choice(self, action, items, grouped):
        titles = {"cold": "冷藏到机械盘", "restore": "搬回常用盘", "delete": "删除游戏文件"}
        cold_root = self.settings.data.get("cold_root") or storage.DEFAULT_COLD_ROOT
        state = storage.list_storage(self.lib) if self.lib else {}
        first_target = None
        dialog = QDialog(self)
        dialog.setWindowTitle(titles[action])
        dialog.resize(780, 460)
        box = QVBoxLayout(dialog)
        box.addWidget(QLabel("选择要对哪些副本操作："))
        checks = []
        for group in grouped.values():
            title = QLabel(f"《{group[0]['title']}》")
            title.setFont(font("body", 13, True))
            box.addWidget(title)
            for item in group:
                check = QCheckBox(f"{item['path']}  ·  {self._gb(item['size_bytes'])} GB  ·  {item['location']}")
                check.setChecked(action != "delete")
                checks.append((check, item))
                box.addWidget(check)
                if action != "delete":
                    try:
                        if action == "cold":
                            target = storage.cold_target(item["path"], cold_root)
                        else:
                            stored = state.get(item["copy_id"])
                            target = stored.home_path if stored is not None else None
                            if not target:
                                target = "（没有记录原来的位置）"
                    except storage.StorageError:
                        target = "（路径里没有 Games 段）"
                    if first_target is None:
                        first_target = target
                    direction = QLabel(f"    →  {target}")
                    direction.setWordWrap(True)
                    box.addWidget(direction)
        summary = QLabel()
        box.addWidget(summary)
        if action != "delete":
            parent = _nearest_existing_dir(first_target) if first_target else None
            try:
                free = shutil.disk_usage(parent).free if parent else None
            except OSError:
                free = None
            box.addWidget(QLabel(f"目标盘剩余 {self._gb(free)} GB" if free is not None
                                 else "无法读取目标盘剩余空间"))
        box.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        confirm = Button(self, "删除" if action == "delete" else "开始搬", primary=True)
        cancel = Button(self, "取消", dialog.reject)
        buttons.addWidget(cancel)
        buttons.addWidget(confirm)
        box.addLayout(buttons)

        def refresh():
            chosen = [item for check, item in checks if check.isChecked()]
            summary.setText(f"合计 {self._gb(sum(item['size_bytes'] for item in chosen))} GB")
            confirm.setEnabled(bool(chosen))

        for check, _item in checks:
            check.toggled.connect(refresh)
        confirm.clicked.connect(dialog.accept)
        refresh()
        if not dialog.exec():
            return []
        return [item["copy_id"] for check, item in checks if check.isChecked()]

    def _ask_move(self, action, items, grouped):
        cold_root = self.settings.data.get("cold_root") or storage.DEFAULT_COLD_ROOT
        state = storage.list_storage(self.lib) if self.lib else {}
        first_target = None
        dialog = QDialog(self)
        dialog.setWindowTitle("冷藏到机械盘" if action == "cold" else "搬回常用盘")
        dialog.resize(760, 420)
        box = QVBoxLayout(dialog)
        box.addWidget(QLabel("从下面的位置搬到哪里："))
        total = 0
        for group in grouped.values():
            item = group[0]
            try:
                if action == "cold":
                    target = storage.cold_target(item["path"], cold_root)
                else:
                    stored = state.get(item["copy_id"])
                    target = stored.home_path if stored is not None else None
                    if not target:
                        target = "（没有记录原来的位置）"
            except storage.StorageError:
                target = "（路径里没有 Games 段）"
            if first_target is None:
                first_target = target
            total += item["size_bytes"]
            label = QLabel(f"《{item['title']}》\n{item['path']}  →  {target}")
            label.setWordWrap(True)
            box.addWidget(label)
        box.addWidget(QLabel(f"合计 {self._gb(total)} GB"))
        parent = _nearest_existing_dir(first_target) if first_target else None
        try:
            free = shutil.disk_usage(parent).free if parent else None
        except OSError:
            free = None
        box.addWidget(QLabel(f"目标盘剩余 {self._gb(free)} GB" if free is not None
                             else "无法读取目标盘剩余空间"))
        box.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        confirm = Button(self, "开始搬", primary=True)
        cancel = Button(self, "取消", dialog.reject)
        buttons.addWidget(cancel)
        buttons.addWidget(confirm)
        box.addLayout(buttons)
        confirm.clicked.connect(dialog.accept)
        if not dialog.exec():
            return []
        return [item["copy_id"] for item in items]

    def open_copy_folder(self, copy):
        if self.screenshot_mode:
            return
        if os.name == "nt" and copy.kind == "archive":
            ok, _ = QProcess.startDetached("explorer.exe", ["/select," + copy.path])
            if not ok:
                self.notify("资源管理器未能打开目录", kind="error")
        else:
            folder = copy.path if copy.kind == "folder" else str(Path(copy.path).parent)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(folder)):
                self.notify("未能打开目录", kind="error")

    def open_compare(self):
        if not self.busy:
            CompareDialog(self).exec()

    def refresh_proposals_badge(self, on_done=None) -> None:
        self._proposals_badge_seq += 1
        seq = self._proposals_badge_seq
        if not self.lib or self.screenshot_mode or self.closing:
            self.status.set_proposals_count(0)
            if on_done is not None:
                on_done(0)
            return
        lib = self.lib
        lib_path = lib.path
        lib_uuid = lib.uuid

        def task(_cancel=None):
            try:
                return proposals.ProposalStore(lib_path, lib_uuid).count_pending()
            except Exception:
                return 0

        def done(count):
            if self.closing or self.lib is not lib or seq != self._proposals_badge_seq:
                return
            self.status.set_proposals_count(count)
            if on_done is not None:
                on_done(count)

        self.run_net("刷新 AI 建议角标", task, done, lambda _err: None)

    def open_proposals(self):
        if self.lib and not self.busy:
            self.release_motion()  # approving a removal moves clip folders
            ProposalsDialog(self).exec()
            self.home_page.set_active(self.screen == "home" and not self.isMinimized())
            self.refresh_proposals_badge()

    # ------------------------------------------------------- motion posters
    def release_motion(self, work_id=None):
        """Let go of the clip files of a work (or all), so they can be moved on Windows."""
        for page in (self.home_page.hero, self.launch_page):
            page.release_motion_files(work_id)

    def _motion_item_there(self, item) -> bool:
        if self.lib is None:
            return False
        try:
            return repo.get_work(self.lib, item.work_id).uuid == item.uuid
        except (KeyError, ValueError):
            return False

    def confirm_replace_motion(self, count: int) -> bool:
        answer = QMessageBox.question(
            self, "替换动态海报",
            f"有 {count} 部的动态海报不是本程序生成的（自己放进去的视频）。\n"
            f"继续会用新生成的替换，旧的移到 {os.path.basename(self.lib.path)}.motion\\_replaced 里，不会删除。\n\n确定替换？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def queue_motion(self, work_ids, scope=MISSING) -> int:
        if not self.lib or self.lib.readonly or self.screenshot_mode or self.closing:
            return 0
        items = []
        for wid in work_ids:
            detail = self.library_page.details.get(wid)
            if detail is not None and worth_queueing(self.lib.path, wid, scope):
                items.append(MotionItem(wid, detail.uuid, detail.title, detail.cover_path, scope != MISSING))
        return self.motion_queue.add(self.lib.path, items) if items else 0

    def generate_motion(self, work_id):
        """Single work, from its detail page."""
        if not self.lib or self.busy or self.screenshot_mode:
            return
        if self.lib.readonly:
            self.notify("只读打开的库不能生成动态海报")
            return
        detail = self.library_page.details.get(work_id)
        if detail is None:
            return
        if self.motion_queue.contains(work_id):
            self.notify("这部已经在生成了")
            return
        if not detail.cover_path:
            self.notify("这部作品没有封面。先加一张封面，再生成动态海报。")
            return
        kind = motion_files.clip_kind(self.lib.path, work_id)
        scope = MISSING
        if kind == "custom":
            if not self.confirm_replace_motion(1):
                return
            scope = ALL
        elif kind == "generated":
            if QMessageBox.question(self, "重新生成动态海报", "这部已经有动态海报了，重新生成一次？") != QMessageBox.StandardButton.Yes:
                return
            scope = GENERATED
        if self.queue_motion([work_id], scope):
            paused = self.motion_queue.state in ("pausing", "paused")
            self.status.idle(("已排队，队列暂停中：" if paused else "正在后台生成动态海报：") + detail.title)

    def open_motion_dialog(self):
        if not self.screenshot_mode:
            MotionDialog(self).exec()

    def _motion_changed(self):
        q = self.motion_queue
        self.status.set_motion_progress(q.tally.finished, q.tally.total, q.state)

    def _motion_installed(self, work_id):
        for page in (self.home_page.hero, self.launch_page):
            page.on_motion_installed(work_id)

    def _motion_finished(self, tally):
        if self.closing:
            return
        text = summary_text(tally)
        if tally.failed:
            _, title, code = tally.failed[0]
            text += f"（{title}：{REASONS[code]}）" if len(tally.failed) == 1 else f"（如 {title}：{REASONS[code]}）"
        self.last_message = text
        if not self.busy:
            self.status.notice(text, "error" if tally.failed and not tally.done else "done")

    def make_settings_dialog(self):
        return SettingsDialog(self)

    def configure(self):
        if not self.busy:
            self.make_settings_dialog().exec()

    def toggle_theme(self):
        if not self.busy:
            order = ("sakura", "media", "day", "night")
            current = self.theme.name if self.theme.name in order else "sakura"
            self.theme = THEMES[order[(order.index(current) + 1) % len(order)]]
            self.settings.data["theme"] = self.theme.name
            if not self.screenshot_mode:
                self.settings.save()
            self.apply_theme()

    def apply_theme(self):
        set_active_theme(self.theme.name)
        self.setFont(font())
        palette = self.palette()
        roles = [(QPalette.ColorRole.Window, "paper"), (QPalette.ColorRole.Base, "card"),
                 (QPalette.ColorRole.WindowText, "ink"), (QPalette.ColorRole.Text, "ink"),
                 (QPalette.ColorRole.Button, "card"), (QPalette.ColorRole.ButtonText, "ink"),
                 (QPalette.ColorRole.Highlight, "usube"), (QPalette.ColorRole.HighlightedText, "ink"),
                 (QPalette.ColorRole.Link, "beni"), (QPalette.ColorRole.LinkVisited, "sakura")]
        if hasattr(QPalette.ColorRole, "Accent"):
            roles.append((QPalette.ColorRole.Accent, "beni"))
        for role, color in roles:
            palette.setColor(role, self.theme.color(color))
        self.setPalette(palette)
        self.setStyleSheet(stylesheet(self.theme))
        self.header.apply_theme()
        self.title_page.apply_theme()
        self.launch_page.apply_theme()
        self.home_page.apply_theme()
        if self.tidy_page.snap is not None:
            self.tidy_page.rebuild()
        if self.review_page.store is not None:
            self.review_page.refresh()
        self.library_page.apply_theme()
        self.library_page.detail.apply_theme()
        self.brands_page.apply_theme()
        self.archives_page.apply_theme()
        if self.find_dialog is not None:
            self.find_dialog.apply_theme()
        self.library_page.selection_bar.apply_theme()
        self.library_page.empty_state.apply_theme()
        self.library_page._style_batch_link()
        self.library_page.empty_image.hide()
        self._refresh_mascots()
        for widget in self.findChildren(QWidget):
            widget.update()
        if hasattr(self, "pager"):
            self.pager.refresh_theme()

    def _refresh_mascots(self):
        self.status.refresh_avatar()
        self.library_page.empty_state.mascot.refresh()
        self.library_page.shiori_bookplate.setVisible(self.show_mascot)
        self.library_page.detail.refresh_mascot()
        self.scan_page.pair.mascot.refresh()
        self.transfer_page.mascot.refresh()
        self.review_page.adv.setVisible(self.show_mascot)
        self.record_page.chart.refresh_mascot()
        for advisor in self.findChildren(Adv):
            advisor.refresh_animation()
            advisor.update()

    def closeEvent(self, event):
        if not self._pause_batch():
            self.closing = True
            self.status.idle("正在等后台找资料停下，停下后会自动关闭")
            event.ignore()
            return
        if not self._stop_discover():
            self.closing = True
            self.status.idle("正在等后台推荐同步停下，停下后会自动关闭")
            event.ignore()
            return
        if not self._stop_net():
            self.closing = True
            self.status.idle("正在取消联网任务，请稍后再试")
            event.ignore()
            return
        if any(job.label == "启动游戏" for job in self.jobs):
            self.closing = True
            self._stop_slot_checks()
            event.ignore()
            return
        if not self._stop_tracking("close"):
            self.closing = False
            event.ignore()
            return
        # on_end is emitted just before the timer thread exits. Even an early
        # end must finish returning before close releases its lib, including
        # retries after a deferred close's join timed out.
        for completed in list(self._completed_trackers):
            if getattr(completed, "lib", None) is self.lib:
                thread = getattr(completed, "_thread", None)
                if thread and thread.is_alive():
                    completed.join(3)
                    if thread.is_alive():
                        self.closing = False
                        self.status.idle("正在保存计时，请稍后再试")
                        event.ignore()
                        return
        self._stop_slot_checks()
        if not self._stop_file_checks():
            self.closing = False
            self.status.idle("正在等文件自检停下，请稍后再试")
            event.ignore()
            return
        if self.jobs:
            self.closing = True
            self.cancel_job()
            event.ignore()
            return
        self.motion_queue.stop()
        if self.frame_helper is not None:
            self.frame_helper.uninstall()
        if hasattr(self, "pager"):
            self.pager.stop()
        self.home_page.cleanup()
        self.launch_page.cleanup()
        self.thumb_cache.shutdown()
        self.closing = False
        self._close_metadata_dialogs()
        detail = getattr(getattr(self, 'library_page', None), 'detail', None)
        if detail is not None and hasattr(detail, 'route_section'):
            detail.route_section.canvas.cleanup()
        self.ipc_bridge.stop()
        self._proposals_badge_seq += 1
        self.status.set_proposals_count(0)
        if self.lib:
            self.lib.close()
            self.lib = None
        self._prune_completed_trackers()
        if not self.screenshot_mode:
            self.settings.data["window_position"] = [self.x(), self.y(), self.width(), self.height()]
            try:
                self.settings.save()
            except OSError:
                pass
        event.accept()
