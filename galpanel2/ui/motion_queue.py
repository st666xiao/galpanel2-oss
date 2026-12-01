"""Background queue that makes motion posters one at a time in a worker process."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal, Slot

import galpanel2
from galpanel2.core import motion_files as MF

JOB_LIMIT_MS = 150_000
KILL_WAIT_MS = 3000
INSTALL_TRIES = 25
INSTALL_RETRY_MS = 200

# How far a run may go over clips that already exist.
MISSING, GENERATED, ALL = "missing", "generated", "all"

REASONS = {
    "no_cover": "没有封面",
    "cover_missing": "封面文件不见了",
    "cover_bad": "封面打不开（文件损坏、格式不认识或太大）",
    "cover_small": "封面太小",
    "no_encoder": "这台电脑没有可用的 H.264 视频编码器，无法生成",
    "encode_failed": "视频编码失败",
    "verify_failed": "生成的视频没通过检查",
    "write_failed": "写不进动态海报文件夹（磁盘满了或没有权限）",
    "busy_file": "旧的动态海报正被占用，没有替换",
    "timeout": "超时，已放弃",
    "crashed": "生成程序意外退出",
    "gone": "作品已不在书架上",
}
# Nothing later in the queue can succeed after these.
FATAL = {"no_encoder", "write_failed"}


@dataclass(frozen=True)
class Item:
    work_id: int
    uuid: str
    title: str
    cover: str | None
    replace: bool = False


@dataclass
class Tally:
    total: int = 0
    done: int = 0
    skipped: int = 0
    cancelled: int = 0
    failed: list[tuple[int, str, str]] = field(default_factory=list)  # work id, title, code

    @property
    def finished(self) -> int:
        return self.done + self.skipped + len(self.failed)


def worth_queueing(lib_path: str, work_id: int, scope: str) -> bool:
    kind = MF.clip_kind(lib_path, work_id)
    return kind == "none" or scope == ALL or (scope == GENERATED and kind == "generated")


def worker_command(cover: str, folder: str, work_id: int) -> tuple[str, list[str]]:
    args = ["--motion-worker", cover, folder, str(work_id)]
    if getattr(sys, "frozen", False):
        return sys.executable, args
    return sys.executable, ["-m", "galpanel2", *args]


class MotionQueue(QObject):
    """States: idle, running, pausing (current one still being made), paused."""

    changed = Signal()
    installed = Signal(int)      # work id whose clip is now on disk
    finished = Signal(object)    # Tally of the run that just ended

    def __init__(self, parent=None, *, about_to_install=None, still_there=None, command=worker_command):
        super().__init__(parent)
        self.state = "idle"
        self.tally = Tally()
        self.current: Item | None = None
        self.last_error = ""
        self._lib_path = ""
        self._items: deque[Item] = deque()
        # One QProcess for the queue's whole life. Making and deleting one per work
        # aborted the process in Windows tests (cause not pinned down).
        self._proc = QProcess(self)
        self._proc.setStandardOutputFile(QProcess.nullDevice())
        self._proc.setStandardErrorFile(QProcess.nullDevice())
        self._proc.finished.connect(self._exited)
        self._proc.errorOccurred.connect(self._start_failed)
        self._waiting = False  # a worker is running and its outcome still counts
        self._temp: Path | None = None
        self._about_to_install = about_to_install or (lambda work_id: None)
        self._still_there = still_there or (lambda item: True)
        self._command = command
        self._kick = QTimer(self)
        self._kick.setSingleShot(True)
        self._kick.setInterval(0)
        self._kick.timeout.connect(self._next)
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.setInterval(INSTALL_RETRY_MS)
        self._retry.timeout.connect(self._try_install)
        self._tries = 0
        self._limit = QTimer(self)
        self._limit.setSingleShot(True)
        self._limit.timeout.connect(self._timed_out)

    @property
    def active(self) -> bool:
        return self.state != "idle"

    def contains(self, work_id: int) -> bool:
        return bool(self.current and self.current.work_id == work_id) or any(
            i.work_id == work_id for i in self._items)

    def add(self, lib_path: str, items) -> int:
        """Queue items (skipping ones already queued) and start. Returns how many were added."""
        if not self.active:
            self._lib_path = lib_path
            self.tally = Tally()
            self.last_error = ""
            MF.clean_temps(lib_path)
        elif lib_path != self._lib_path:
            raise ValueError("another library is being processed")
        fresh = []
        for item in items:
            if not self.contains(item.work_id) and all(f.work_id != item.work_id for f in fresh):
                fresh.append(item)
        if not fresh:
            return 0
        self._items.extend(fresh)
        self.tally.total += len(fresh)
        if self.state == "idle":
            self.state = "running"
            self._kick.start()
        self.changed.emit()
        return len(fresh)

    def pause(self) -> None:
        if self.state == "running":
            self.state = "pausing" if self.current else "paused"
            self.changed.emit()

    def resume(self) -> None:
        if self.state in ("pausing", "paused"):
            self.state = "running"
            if self.current is None:
                self._kick.start()
            self.changed.emit()

    def cancel(self) -> None:
        """Stop now. Finished clips stay, the one being made is thrown away."""
        if not self.active:
            return
        self.tally.cancelled += len(self._items) + (1 if self.current else 0)
        self._items.clear()
        self._drop_process()
        self.current = None
        self._end()

    def stop(self) -> None:
        """Used before closing the window or switching libraries."""
        self.cancel()

    # ------------------------------------------------------------ one item
    @Slot()
    def _next(self) -> None:
        if self.state != "running" or self.current is not None:
            return
        while self._items:
            item = self._items.popleft()
            if not self._still_there(item):
                self._fail(item, "gone")
                continue
            if not item.replace and MF.clip_kind(self._lib_path, item.work_id) != "none":
                self.tally.skipped += 1
                continue
            if not item.cover:
                self._fail(item, "no_cover")
                continue
            if not os.path.isfile(item.cover):
                self._fail(item, "cover_missing")
                continue
            try:
                self._temp = MF.make_temp(self._lib_path, item.work_id)
            except OSError as exc:
                self._fail(item, "write_failed", str(exc))
                if self._stop_after("write_failed"):
                    return
                continue
            self._launch(item)
            return
        self._end()

    def _launch(self, item: Item) -> None:
        self.current = item
        env = QProcessEnvironment.systemEnvironment()
        package_root = str(Path(galpanel2.__file__).resolve().parents[1])
        if not getattr(sys, "frozen", False):
            old = env.value("PYTHONPATH")
            env.insert("PYTHONPATH", package_root + (os.pathsep + old if old else ""))
        self._proc.setProcessEnvironment(env)
        self._waiting = True
        self._limit.start(JOB_LIMIT_MS)
        program, args = self._command(item.cover, str(self._temp), item.work_id)
        self._proc.start(program, args)
        self.changed.emit()

    @Slot(QProcess.ProcessError)
    def _start_failed(self, error) -> None:
        # Crashes also arrive through finished(); only a failed start does not.
        if self._waiting and error == QProcess.ProcessError.FailedToStart:
            self._settle("crashed", self._proc.errorString())

    @Slot()
    def _timed_out(self) -> None:
        if self._waiting:
            self._settle("timeout")

    @Slot(int, QProcess.ExitStatus)
    def _exited(self, _code, _status) -> None:
        if not self._waiting:
            return
        try:
            result = json.loads((self._temp / "result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {"ok": False, "code": "crashed"}
        if not isinstance(result, dict):
            result = {"ok": False, "code": "crashed"}
        if result.get("ok") is True:
            self._settle(None)
        else:
            code = result.get("code")
            self._settle(code if code in REASONS else "encode_failed", str(result.get("detail") or ""))

    def _settle(self, code: str | None, detail: str = "") -> None:
        self._drop_process(keep_temp=code is None)
        if code is None:
            self._tries = 0
            self._try_install()
        else:
            self._finish_item(code, detail)

    @Slot()
    def _try_install(self) -> None:
        """Windows keeps a clip locked until its player is really gone, which takes a few
        turns of the event loop; so retry from a timer instead of blocking."""
        if self.current is None or self._temp is None:
            return
        item, temp = self.current, self._temp
        self._tries += 1
        try:
            if not self._still_there(item):
                code = "gone"
            else:
                (temp / "result.json").unlink(missing_ok=True)
                self._about_to_install(item.work_id)
                code = None if MF.install(self._lib_path, item.work_id, temp, replace=item.replace,
                                          tries=1) else "skipped"
        except PermissionError as exc:
            if self._tries < INSTALL_TRIES:
                self._retry.start()
                return
            code, self.last_error = "busy_file" if item.replace else "write_failed", str(exc)
        except OSError as exc:
            code, self.last_error = "write_failed", str(exc)
        MF.discard_temp(temp)
        self._temp = None
        self._finish_item(code)

    def _finish_item(self, code: str | None, detail: str = "") -> None:
        item, self.current = self.current, None
        if code == "skipped":
            self.tally.skipped += 1
        elif code is not None:
            self._fail(item, code, detail)
            if self._stop_after(code):
                return
        else:
            self.tally.done += 1
            self.installed.emit(item.work_id)
        if self.state == "pausing":
            self.state = "paused" if self._items else "running"
        self.changed.emit()
        if self.state == "running":
            self._kick.start()

    def _fail(self, item: Item, code: str, detail: str = "") -> None:
        self.tally.failed.append((item.work_id, item.title, code))
        if detail:
            self.last_error = detail

    def _stop_after(self, code: str) -> bool:
        if code not in FATAL:
            return False
        self.tally.cancelled += len(self._items)
        self._items.clear()
        self._end()
        return True

    def _drop_process(self, keep_temp: bool = False) -> None:
        self._limit.stop()
        self._retry.stop()
        self._waiting = False
        if self._proc.state() != QProcess.ProcessState.NotRunning:
            self._proc.kill()
            self._proc.waitForFinished(KILL_WAIT_MS)
        if not keep_temp and self._temp is not None:
            MF.discard_temp(self._temp)
            self._temp = None

    def _end(self) -> None:
        if not self.active:
            return
        self.state = "idle"
        tally = self.tally
        self.changed.emit()
        self.finished.emit(tally)


def summary_text(tally: Tally) -> str:
    parts = [f"动态海报：生成了 {tally.done} 部"]
    if tally.skipped:
        parts.append(f"{tally.skipped} 部已有，跳过")
    if tally.failed:
        parts.append(f"{len(tally.failed)} 部没做成")
    if tally.cancelled:
        parts.append(f"{tally.cancelled} 部没做")
    return "；".join(parts)
