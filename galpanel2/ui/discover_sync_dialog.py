"""Explicit incremental discover sync runner thread and dialog."""
from __future__ import annotations

import os
import threading

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QProgressBar, QVBoxLayout

from galpanel2.core import discover_sync, records as R, sites as S
from .metadialogs import MetaDialog
from .theme import font
from .widgets import Button


class DiscoverSyncRunner(QThread):
    """Background sync thread; never opens or holds a .galdb connection."""

    progressed = Signal(object)
    finished_summary = Signal(object)
    failed = Signal(object)

    def __init__(
        self,
        lib_path: str,
        lib_uuid: str,
        tasks: list[discover_sync.SyncTask],
        *,
        download_thumbs: bool = True,
        max_thumbs: int = 80,
        token: str | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.lib_path = lib_path
        self.lib_uuid = lib_uuid
        self.tasks = list(tasks)
        self.download_thumbs = download_thumbs
        self.max_thumbs = max_thumbs
        self.token = token
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            client = S.SiteClient(
                S.default_transport(),
                token=self.token,
                cancel=self._cancel.is_set,
            )
            summary = discover_sync.run_sync(
                self.lib_path,
                self.lib_uuid,
                self.tasks,
                client,
                download_thumbs=self.download_thumbs,
                max_thumbs=self.max_thumbs,
                cancel=self._cancel.is_set,
                on_progress=self.progressed.emit,
            )
        except Exception as exc:  # noqa: BLE001 - delivered to UI slot
            self.failed.emit(exc)
        else:
            self.finished_summary.emit(summary)


class DiscoverSyncDialog(MetaDialog):
    """Explicit control center for incremental sync of recommendations and brand radar."""

    def __init__(self, owner):
        super().__init__(owner)
        self.setWindowTitle("同步推荐与新作 · DISCOVER SYNC")
        self.setObjectName("discoverSyncDialog")
        self.resize(620, 520)
        self._attached_runner: DiscoverSyncRunner | None = None

        title = QLabel("同步站外推荐与新作动态")
        title.setFont(font("title", 19, True))
        self.layout_box.addWidget(title)

        sub = QLabel("仅在你点击「开始同步」时联网；日常浏览详情页与厂商页 100% 读本地离线缓存。")
        sub.setFont(font("body", 11.5))
        sub.setWordWrap(True)
        sub.setStyleSheet(f"color:{owner.theme.roles['sub']}; background:transparent")
        self.layout_box.addWidget(sub)

        # Proxy bar
        prow = QHBoxLayout()
        prow.setSpacing(8)
        self.proxy_label = QLabel()
        self.proxy_label.setObjectName("syncProxySummary")
        self.proxy_label.setFont(font("body", 12))
        prow.addWidget(self.proxy_label, 1)
        self.settings_btn = Button(owner, "代理设置…", self._open_settings)
        self.probe_btn = Button(owner, "测试连通性", self._probe)
        self.probe_btn.setObjectName("syncProbeBtn")
        prow.addWidget(self.settings_btn)
        prow.addWidget(self.probe_btn)
        self.layout_box.addLayout(prow)

        self.probe_label = QLabel()
        self.probe_label.setFont(font("body", 11))
        self.probe_label.setWordWrap(True)
        self.probe_label.setStyleSheet(f"color:{owner.theme.roles['sub']}; background:transparent")
        self.probe_label.hide()
        self.layout_box.addWidget(self.probe_label)

        # Options
        opts_box = QVBoxLayout()
        opts_box.setSpacing(6)
        self.chk_followed = QCheckBox("关注厂商新作雷达（1 天内不重复）")
        self.chk_top = QCheckBox("本地高频厂商（Top 15 · 7 天内不重复）")
        self.chk_tags = QCheckBox("高区分度 Tag 组合发现（14 天内不重复）")
        self.chk_rels = QCheckBox("已绑定作品关联与官方推荐（30 天内不重复）")
        self.chk_thumbs = QCheckBox("下载站外推荐缩略图到本地离线缓存")
        self.chk_force = QCheckBox("强制刷新（忽略缓存有效期）")
        for chk in (self.chk_followed, self.chk_top, self.chk_tags, self.chk_rels, self.chk_thumbs):
            chk.setChecked(True)
            opts_box.addWidget(chk)
        opts_box.addWidget(self.chk_force)
        self.layout_box.addLayout(opts_box)

        # Progress
        self.progress = QProgressBar()
        self.progress.setObjectName("syncProgressBar")
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.layout_box.addWidget(self.progress)

        self.status_label = QLabel("准备就绪")
        self.status_label.setObjectName("syncStatusLabel")
        self.status_label.setFont(font("body", 12))
        self.status_label.setWordWrap(True)
        self.layout_box.addWidget(self.status_label)

        self.summary_label = QLabel("")
        self.summary_label.setObjectName("syncSummaryLabel")
        self.summary_label.setFont(font("body", 11.5))
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet(f"color:{owner.theme.roles['sub']}; background:transparent")
        self.layout_box.addWidget(self.summary_label)

        self.layout_box.addWidget(self.message)
        self.layout_box.addStretch(1)

        # Footer buttons
        btns = QHBoxLayout()
        btns.addStretch(1)
        self.cancel_btn = Button(owner, "取消同步", self._cancel_sync)
        self.cancel_btn.setObjectName("syncCancelBtn")
        self.cancel_btn.setEnabled(False)
        self.close_btn = Button(owner, "关闭", self.reject)
        self.close_btn.setObjectName("syncCloseBtn")
        self.start_btn = Button(owner, "开始同步", self._start_sync, primary=True)
        self.start_btn.setObjectName("syncStartBtn")
        btns.addWidget(self.cancel_btn)
        btns.addWidget(self.close_btn)
        btns.addWidget(self.start_btn)
        self.layout_box.addLayout(btns)

        self.refresh_proxy_summary()
        self._sync_running_state()

    def refresh_proxy_summary(self) -> None:
        mode, url = S.read_proxy_config()
        if mode == "manual":
            text = f"代理：手动 HTTP ({url})"
        elif mode == "direct":
            text = "代理：直连（不使用代理）"
        else:
            text = "代理：跟随系统代理"
        self.proxy_label.setText(text)

    def _open_settings(self) -> None:
        self.owner.configure()
        self.refresh_proxy_summary()

    def _probe(self) -> None:
        self.probe_btn.setEnabled(False)
        self.probe_label.setText("正在测试站外连通性…")
        self.probe_label.show()
        token = S.read_token()
        fake = os.environ.get("GALPANEL2_FAKE_SITES")

        def task(cancel):
            transport = S.FileTransport(fake) if fake else S.default_transport()
            client = S.SiteClient(transport, token=token, cancel=cancel)
            return client.probe_sites()

        def done(res):
            if not self.isVisible():
                return
            self.probe_btn.setEnabled(True)
            parts = []
            for site in ("vndb", "dlsite", "f95", "bangumi"):
                r = res.get(site)
                if not r:
                    continue
                name = R.SITE_LABEL[site]
                parts.append(f"{name} ✓ {r['ms']}ms" if r["ok"] else f"{name} ✗")
            self.probe_label.setText(" · ".join(parts) or "没有返回结果")

        def failed(err):
            if not self.isVisible():
                return
            self.probe_btn.setEnabled(True)
            self.probe_label.setText(str(err))

        self.owner.run_net("测试站点连通性", task, done, failed)

    def _options(self) -> discover_sync.SyncOptions:
        return discover_sync.SyncOptions(
            followed_brands=self.chk_followed.isChecked(),
            top_brands=self.chk_top.isChecked(),
            tag_combos=self.chk_tags.isChecked(),
            relations=self.chk_rels.isChecked(),
            download_thumbs=self.chk_thumbs.isChecked(),
            force=self.chk_force.isChecked(),
        )

    def _sync_running_state(self) -> None:
        runner = self.owner.discover_runner
        running = runner is not None and runner.isRunning()
        self.start_btn.setEnabled(not running and bool(self.owner.lib))
        self.cancel_btn.setEnabled(running)
        for chk in (
            self.chk_followed,
            self.chk_top,
            self.chk_tags,
            self.chk_rels,
            self.chk_thumbs,
            self.chk_force,
        ):
            chk.setEnabled(not running)
        if running and runner is not self._attached_runner:
            self.attach_runner(runner)

    def attach_runner(self, runner: DiscoverSyncRunner) -> None:
        self._attached_runner = runner
        runner.progressed.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        runner.finished_summary.connect(self._on_finished, Qt.ConnectionType.QueuedConnection)
        runner.failed.connect(self._on_failed, Qt.ConnectionType.QueuedConnection)
        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress.setRange(0, max(1, len(runner.tasks)))
        self.status_label.setText("同步任务已启动…")

    def _start_sync(self) -> None:
        if not self.owner.lib or self.owner.busy:
            return
        self.message.setText("")
        self.summary_label.setText("")
        opts = self._options()
        self.start_btn.setEnabled(False)
        self.status_label.setText("正在规划增量同步队列…")
        self.owner.start_full_discover_sync(opts, dialog=self)

    def _cancel_sync(self) -> None:
        runner = self.owner.discover_runner
        if runner is not None and runner.isRunning():
            runner.cancel()
            self.cancel_btn.setEnabled(False)
            self.status_label.setText("正在取消，等待当前请求收尾…")

    def _on_progress(self, prog: discover_sync.SyncProgress) -> None:
        self.progress.setRange(0, max(1, prog.total))
        self.progress.setValue(min(prog.done, max(1, prog.total)))
        self.status_label.setText(prog.label)
        extra = f" · 跳过不可达：{'、'.join(prog.skipped_sites)}" if prog.skipped_sites else ""
        self.summary_label.setText(
            f"新增 {prog.new_items} 部 · 更新 {prog.updated_items} 部 · "
            f"新作动态 +{prog.new_radar} · 缩略图 {prog.thumbs_done} 张{extra}"
        )

    def _on_finished(self, summary: discover_sync.SyncSummary) -> None:
        self._attached_runner = None
        self.progress.setRange(0, max(1, summary.tasks_total))
        self.progress.setValue(summary.tasks_done)
        self.cancel_btn.setEnabled(False)
        self.start_btn.setEnabled(bool(self.owner.lib))
        for chk in (
            self.chk_followed,
            self.chk_top,
            self.chk_tags,
            self.chk_rels,
            self.chk_thumbs,
            self.chk_force,
        ):
            chk.setEnabled(True)
        state = "已取消" if summary.cancelled else "同步完成"
        self.status_label.setText(state)
        self.summary_label.setText(
            f"任务 {summary.tasks_done}/{summary.tasks_total}（失败 {summary.tasks_failed}） · "
            f"新增 {summary.new_items} 部 · 更新 {summary.updated_items} 部 · "
            f"新作动态 +{summary.new_radar} · 缩略图 {summary.thumbs_done} 张"
        )
        if summary.skipped_sites:
            self.message.setText(
                f"以下站点连续不可达已自动跳过：{'、'.join(R.SITE_LABEL.get(s, s) for s in summary.skipped_sites)}"
            )

    def _on_failed(self, error) -> None:
        self._attached_runner = None
        self.cancel_btn.setEnabled(False)
        self.start_btn.setEnabled(bool(self.owner.lib))
        for chk in (
            self.chk_followed,
            self.chk_top,
            self.chk_tags,
            self.chk_rels,
            self.chk_thumbs,
            self.chk_force,
        ):
            chk.setEnabled(True)
        self.status_label.setText("同步出错")
        self.message.setText(str(error))

    def _detach_runner(self) -> None:
        runner = self._attached_runner
        if runner is not None:
            for sig, slot in (
                (runner.progressed, self._on_progress),
                (runner.finished_summary, self._on_finished),
                (runner.failed, self._on_failed),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            self._attached_runner = None

    def reject(self) -> None:
        self._detach_runner()
        super().reject()

    def closeEvent(self, event) -> None:
        self._detach_runner()
        super().closeEvent(event)
