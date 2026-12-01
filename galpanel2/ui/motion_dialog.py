"""Button-only control panel for making motion posters in bulk."""
from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QLabel, QProgressBar, QRadioButton

from galpanel2.core import motion_files as MF
from . import motion_queue as Q
from .metadialogs import MetaDialog
from .theme import font
from .widgets import Button

SHOW_FAILED = 6


class MotionDialog(MetaDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.queue = owner.motion_queue
        self.setObjectName("motionDialog")
        self.setWindowTitle("生成动态海报 · MOTION POSTER")
        self.resize(600, 470)
        title = QLabel("生成动态海报")
        title.setFont(font("title", 19, True))
        self.layout_box.addWidget(title)
        intro = QLabel("用封面做一段 8 秒的循环视频：轻微镜头推拉、粒子、扫光，不改封面本身。"
                       "在后台一部一部做，关掉这个窗口也会继续；退出程序会停下，做好的保留。")
        intro.setWordWrap(True)
        intro.setFont(font("body", 11.5))
        self.layout_box.addWidget(intro)

        self.counts = QLabel()
        self.counts.setObjectName("motionCounts")
        self.counts.setWordWrap(True)
        self.layout_box.addWidget(self.counts)

        self.scope = QButtonGroup(self)
        self.scope_buttons = {}
        for name, text in ((Q.MISSING, "只做还没有的（推荐）"),
                           (Q.GENERATED, "程序生成过的也重做（换过封面时用）"),
                           (Q.ALL, "全部重做，包括自己放进去的视频（旧的会移到备份夹）")):
            button = QRadioButton(text)
            button.setObjectName("motionScope_" + name)
            button.setMinimumHeight(32)
            button.setProperty("scope", name)
            button.setChecked(name == Q.MISSING)
            button.toggled.connect(lambda on: on and self.refresh())
            self.scope.addButton(button)
            self.scope_buttons[name] = button
            self.layout_box.addWidget(button)

        self.bar = QProgressBar()
        self.bar.setObjectName("motionProgress")
        self.bar.setTextVisible(False)  # the count is in the line below, readable in every theme
        self.bar.setFixedHeight(8)
        self.layout_box.addWidget(self.bar)
        self.state = QLabel()
        self.state.setObjectName("motionState")
        self.state.setWordWrap(True)
        self.layout_box.addWidget(self.state)
        self.layout_box.addStretch(1)

        row = QHBoxLayout()
        self.start_button = Button(owner, "开始生成", self.start)
        self.pause_button = Button(owner, "暂停", self.toggle_pause)
        self.cancel_button = Button(owner, "取消剩下的", self.cancel)
        self.close_button = Button(owner, "关闭", self.accept)
        for button, name in ((self.start_button, "motionStart"), (self.pause_button, "motionPause"),
                             (self.cancel_button, "motionCancel"), (self.close_button, "motionClose")):
            button.setObjectName(name)
            button.setMinimumHeight(40)
            row.addWidget(button)
        self.layout_box.addLayout(row)
        self._plan = []
        self.queue.changed.connect(self._queue_changed)
        self.refresh()

    def chosen_scope(self) -> str:
        return self.scope.checkedButton().property("scope")

    def _queue_changed(self) -> None:
        if self.isVisible():
            QTimer.singleShot(0, self.refresh)

    def refresh(self) -> None:
        lib = self.owner.lib
        active, tally = self.queue.active, self.queue.tally
        writable = lib is not None and not lib.readonly and not self.owner.screenshot_mode
        if not active:
            works = list(self.owner.library_page.details.values()) if lib is not None else []
            scope = self.chosen_scope()
            kinds = {w.id: MF.clip_kind(lib.path, w.id) for w in works}
            covered = [w for w in works if w.cover_path]
            self._plan = [w for w in covered
                          if kinds[w.id] == "none" or scope == Q.ALL
                          or (scope == Q.GENERATED and kinds[w.id] == "generated")]
            have = sum(kind != "none" for kind in kinds.values())
            text = f"共 {len(works)} 部作品，{have} 部已有动态海报"
            if len(works) > len(covered):
                text += f"，{len(works) - len(covered)} 部没有封面做不了"
            self.counts.setText(text + f"。这次要做 {len(self._plan)} 部。")
        for button in self.scope_buttons.values():
            button.setEnabled(not active)
        self.start_button.setEnabled(writable and not active and bool(self._plan))
        self.pause_button.setEnabled(active)
        self.pause_button.setText("继续" if self.queue.state in ("pausing", "paused") else "暂停")
        self.cancel_button.setEnabled(active)
        self.bar.setRange(0, max(1, tally.total))
        self.bar.setValue(tally.finished)
        self.bar.setVisible(active)
        self.state.setText(self._state_text(lib, writable))

    def _state_text(self, lib, writable) -> str:
        q, tally = self.queue, self.queue.tally
        lines = []
        if lib is None:
            lines.append("还没有打开库。")
        elif not writable:
            lines.append("库是只读打开的，不能生成。")
        elif q.state == "running":
            lines.append(f"第 {min(tally.finished + 1, tally.total)} / {tally.total} 部"
                         + (f"：{q.current.title}" if q.current else ""))
        elif q.state == "pausing":
            lines.append("做完手上这部就暂停。")
        elif q.state == "paused":
            lines.append(f"已暂停，{tally.finished} / {tally.total}。")
        elif tally.total:
            lines.append(Q.summary_text(tally) + "。")
        codes = {code for _, _, code in tally.failed}
        for code in ("no_encoder", "write_failed"):
            if code in codes:
                lines.append(Q.REASONS[code] + "。")
        for _, title, code in tally.failed[:SHOW_FAILED]:
            if code not in Q.FATAL:
                lines.append(f"· {title}：{Q.REASONS[code]}")
        if len(tally.failed) > SHOW_FAILED:
            lines.append(f"……另有 {len(tally.failed) - SHOW_FAILED} 部没做成")
        return "\n".join(lines)

    def start(self) -> None:
        if not self.start_button.isEnabled():
            return
        scope = self.chosen_scope()
        custom = sum(MF.clip_kind(self.owner.lib.path, w.id) == "custom" for w in self._plan)
        if custom and not self.owner.confirm_replace_motion(custom):
            return
        self.owner.queue_motion([w.id for w in self._plan], scope)
        self.refresh()

    def toggle_pause(self) -> None:
        if self.queue.state == "running":
            self.queue.pause()
        else:
            self.queue.resume()
        self.refresh()

    def cancel(self) -> None:
        self.queue.cancel()
        self.refresh()

    def done(self, result) -> None:
        try:
            self.queue.changed.disconnect(self._queue_changed)
        except (RuntimeError, TypeError):
            pass
        super().done(result)
