"""Launch settings use lexical containment; writes run off the UI thread."""
import ntpath
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QComboBox, QLabel,
                               QLineEdit, QFileDialog)

from galpanel2.core import launchopts, translation
from galpanel2.core.domain import path_key
from .widgets import Button


def choose_executable(owner, copy, parent=None):
    path, _ = QFileDialog.getOpenFileName(parent or owner, "选择启动文件", copy.path, "启动文件 (*.exe)")
    if not path:
        return None
    try:
        if not path_key(path).startswith(path_key(copy.path).rstrip("\\") + "\\"):
            raise ValueError("outside copy")
        return ntpath.relpath(path, copy.path)
    except ValueError:
        owner.notify("启动文件必须在这份副本的目录里")
        return None


class LaunchDialog(QDialog):
    def __init__(self, owner, work, options, copy_id=None, translations=None, engines=None):
        super().__init__(owner)
        self.owner, self.lib, self.work = owner, owner.lib, work
        self.copies = [cp for cp in work.copies if cp.kind == "folder"]
        self.options = options
        self.translations = translations or {}
        self.engines = engines or {}
        self.drafts = {cid: [o.exe_relpath, o.args] for cid, o in options.items()}
        self.translation_drafts = {
            cid: [
                self.translations[cid].mode if cid in self.translations else "off",
                self.translations[cid].note if cid in self.translations else "",
            ]
            for cid in options
        }
        self.current_id = None
        self.saving = False
        self.setWindowTitle("启动设置")
        self.resize(640, 440)
        lay = QVBoxLayout(self)
        self.copy_box = QComboBox()
        for cp in self.copies:
            self.copy_box.addItem(cp.path, cp.id)
        self.copy_box.setVisible(len(self.copies) > 1)
        lay.addWidget(self.copy_box)
        self.exe = QLineEdit()
        self.exe.setReadOnly(True)
        self.source = QLabel()
        row = QHBoxLayout()
        row.addWidget(self.exe, 1)
        row.addWidget(Button(owner, "选择…", self.choose))
        form = QFormLayout()
        form.addRow("启动文件", row)
        form.addRow("", self.source)
        self.args = QLineEdit()
        self.args.setMaxLength(2000)
        form.addRow("启动参数", self.args)

        self.trans_mode = QComboBox()
        self.trans_mode.setObjectName("launchTransMode")
        for key in translation.MODES:
            self.trans_mode.addItem(translation.MODE_LABELS[key], key)
        form.addRow("翻译选项", self.trans_mode)

        self.trans_note = QLineEdit()
        self.trans_note.setObjectName("launchTransNote")
        self.trans_note.setMaxLength(500)
        self.trans_note.setPlaceholderText("可选：特殊码 / 外挂备忘（不写入游戏目录）")
        form.addRow("翻译备忘", self.trans_note)

        self.engine_label = QLabel()
        self.engine_label.setObjectName("launchEngineHint")
        self.engine_label.setWordWrap(True)
        form.addRow("引擎识别", self.engine_label)

        lay.addLayout(form)
        lay.addWidget(Button(owner, "用扫描结果", self.use_scan))
        self.message = QLabel()
        self.message.setWordWrap(True)
        lay.addWidget(self.message)
        row = QHBoxLayout()
        row.addStretch()
        self.save_button = Button(owner, "保存", self.save, primary=True)
        self.cancel_button = Button(owner, "取消", self.reject)
        row.addWidget(self.save_button)
        row.addWidget(self.cancel_button)
        lay.addLayout(row)
        self.copy_box.currentIndexChanged.connect(self.switch)
        idx = self.copy_box.findData(copy_id)
        if idx >= 0:
            self.copy_box.setCurrentIndex(idx)
        self.switch()

    def current_copy(self):
        return self.copies[self.copy_box.currentIndex()]

    def _flush_current(self):
        if self.current_id is not None:
            self.drafts[self.current_id][1] = self.args.text()
            self.translation_drafts[self.current_id][0] = self.trans_mode.currentData() or "off"
            self.translation_drafts[self.current_id][1] = self.trans_note.text()

    def switch(self):
        self._flush_current()
        self.current_id = self.current_copy().id
        self.args.setText(self.drafts[self.current_id][1])
        mode, note = self.translation_drafts.get(self.current_id, ["off", ""])
        self.trans_mode.setCurrentIndex(max(0, self.trans_mode.findData(mode)))
        self.trans_note.setText(note)
        self.update_exe()
        self.update_engine_hint()

    def update_exe(self):
        selected = self.drafts[self.current_id][0]
        self.exe.setText((selected if selected is not None else self.options[self.current_id].scan_exe_relpath) or "")
        self.source.setText("来自扫描" if selected is None else "手动指定")

    def update_engine_hint(self):
        info = self.engines.get(self.current_id)
        if info is None:
            self.engine_label.setText("未检测（只读识别，不改动游戏文件）")
            return
        ev = f"（特征：{', '.join(info.evidence)}）" if info.evidence else ""
        self.engine_label.setText(f"{info.name} · {info.method_label}{ev}\n{info.guidance}")

    def choose(self):
        relative = choose_executable(self.owner, self.current_copy(), self)
        if relative is not None:
            self.drafts[self.current_id][0] = relative
            self.update_exe()

    def use_scan(self):
        self.drafts[self.current_id][0] = None
        self.update_exe()

    def save(self):
        if self.saving:
            return
        if self.owner.busy:
            self.message.setText("后台任务还在进行，请稍后再保存")
            return
        self._flush_current()
        changed: list[tuple[int, str | None, str, str, str]] = []
        for cp in self.copies:
            cid = cp.id
            if cid not in self.options:
                continue
            orig_opt = self.options[cid]
            orig_trans = self.translations.get(cid)
            orig_mode = orig_trans.mode if orig_trans is not None else "off"
            orig_note = orig_trans.note if orig_trans is not None else ""
            exe, args = self.drafts[cid]
            mode, note = self.translation_drafts.get(cid, ["off", ""])
            if (exe, args, mode, note) != (orig_opt.exe_relpath, orig_opt.args, orig_mode, orig_note):
                changed.append((cid, exe, args, mode, note))
        if not changed:
            self.accept()
            return
        self.saving = True
        self.save_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.copy_box.setEnabled(False)

        def task(cancel):
            results = []
            with self.lib.transaction():
                for cid, exe, args, mode, note in changed:
                    opts = launchopts.set_launch_options(self.lib, cid, exe, args)
                    trans = translation.set_copy_translation(self.lib, cid, mode, note)
                    results.append((opts, trans))
            return results

        try:
            self.owner.run_job("保存启动设置", task, self.saved, self.failed, cancellable=False)
        except Exception as e:
            self.failed(e)

    def saved(self, value):
        self.saving = False
        if isinstance(value, tuple) and len(value) == 2 and hasattr(value[1], "copy_id"):
            items = [value]
        elif isinstance(value, (list, tuple)):
            items = list(value)
        else:
            items = []
        page = getattr(self.owner, "library_page", None)
        if page is not None and hasattr(page, "copy_translations"):
            work_cids = {c.id for c in page.detail.work.copies} if page.detail.work else set()
            touched_detail = False
            for pair in items:
                if isinstance(pair, tuple) and len(pair) == 2:
                    _, trans = pair
                    if hasattr(trans, "copy_id"):
                        page.copy_translations[trans.copy_id] = trans
                        if trans.copy_id in work_cids:
                            touched_detail = True
            if touched_detail:
                page.detail.update_facts()
        self.accept()

    def failed(self, error):
        self.saving = False
        self.save_button.setEnabled(True)
        self.cancel_button.setEnabled(True)
        self.copy_box.setEnabled(True)
        self.message.setText(str(error))

    def reject(self):
        if not self.saving:
            super().reject()

    def closeEvent(self, event):
        if self.saving:
            event.ignore()
        else:
            super().closeEvent(event)
