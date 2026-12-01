"""和风书卷样式的 AI 建议审阅弹窗（需用户勾选确认后执行）."""
from __future__ import annotations

import shiboken6
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from galpanel2.core import proposals, routes, storage
from galpanel2.core.domain import Cancelled
from .theme import font
from .widgets import Button
from .workers import Job

_KIND_LABELS = {
    "shelf_update": "书架分类/状态",
    "tags_update": "作品标签",
    "notes_update": "作品备注",
    "art_style_tags": "封面画风识别",
    "bind_metadata": "绑定外部资料",
    "retitle": "修改标题",
    "merge_works": "合并重复作品",
    "remove_from_library": "移出书架记录",
    "route_save": "剧情路线图",
    "storage_move": "搬盘 / 冷藏",
    "storage_organize": "目录规范整理",
}

_TIER_LABELS = {
    1: "Tier 1 · 轻量",
    2: "Tier 2 · 结构写",
    3: "Tier 3 · 搬盘",
}


class ProposalsDialog(QDialog):
    """Review, select, apply, or reject AI proposals for the currently open library."""

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.setWindowTitle("AI 建议队列")
        self.resize(860, 580)
        self._rows: list[tuple[QCheckBox, dict]] = []
        self._route_warn_labels: dict[str, QLabel] = {}
        self._preview_gen = 0
        self._closed = False
        self._preview_jobs: set[Job] = set()

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        self.header_label = QLabel()
        self.header_label.setFont(font("title", 18, True))
        root.addWidget(self.header_label)

        hint = QLabel("所有结构性变更、资料绑定与磁盘搬移均须由你勾选确认后执行；游戏原文件删除永不开放。")
        hint.setWordWrap(True)
        hint.setFont(font("body", 12))
        root.addWidget(hint)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.list_host = QWidget()
        self.list_layout = QVBoxLayout(self.list_host)
        self.list_layout.setContentsMargins(2, 2, 6, 2)
        self.list_layout.setSpacing(10)
        self.scroll.setWidget(self.list_host)
        root.addWidget(self.scroll, 1)

        self.status_label = QLabel()
        self.status_label.setFont(font("body", 12))
        root.addWidget(self.status_label)

        actions = QHBoxLayout()
        self.select_all_btn = Button(owner, "全选", self._select_all)
        self.clear_sel_btn = Button(owner, "全不选", self._clear_selection)
        self.refresh_btn = Button(owner, "刷新", self.reload_list)
        actions.addWidget(self.select_all_btn)
        actions.addWidget(self.clear_sel_btn)
        actions.addWidget(self.refresh_btn)
        actions.addStretch(1)
        self.reject_btn = Button(owner, "拒绝所选", self.reject_selected)
        self.apply_btn = Button(owner, "应用所选", self.apply_selected, primary=True)
        self.close_btn = Button(owner, "关闭", self.close)
        actions.addWidget(self.reject_btn)
        actions.addWidget(self.apply_btn)
        actions.addWidget(self.close_btn)
        root.addLayout(actions)

        self.reload_list()

    def _store(self) -> proposals.ProposalStore | None:
        lib = getattr(self.owner, "lib", None)
        if lib is None:
            return None
        return proposals.ProposalStore(lib.path, lib.uuid)

    def _clear_cards(self) -> None:
        self._rows.clear()
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def reload_list(self) -> None:
        self._preview_gen += 1
        gen = self._preview_gen
        self._route_warn_labels.clear()
        self._clear_cards()
        pstore = self._store()
        if pstore is None:
            self.header_label.setText("AI 建议队列")
            self.status_label.setText("当前未打开库")
            self.apply_btn.setEnabled(False)
            self.reject_btn.setEnabled(False)
            return

        pending = pstore.list(status="pending", limit=200)
        stale = pstore.list(status="stale", limit=50)
        items = pending + stale
        self.header_label.setText(f"AI 建议队列 · 待处理 {len(pending)} 条" + (f"（已过期 {len(stale)} 条）" if stale else ""))

        if not items:
            empty = QLabel("目前没有待确认的 AI 建议。")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setFont(font("body", 14))
            self.list_layout.addWidget(empty)
            self.list_layout.addStretch(1)
            self.status_label.setText("")
            self.apply_btn.setEnabled(False)
            self.reject_btn.setEnabled(False)
            return

        t = self.owner.theme.roles
        route_props: list[dict] = []
        for prop in items:
            card = QFrame()
            card.setObjectName(f"propCard_{prop['id']}")
            is_stale = prop.get("status") == "stale"
            border = t["yamabuki"] if is_stale else t["line"]
            card.setStyleSheet(
                f"QFrame#propCard_{prop['id']} {{ background:{t['card']}; border:1px solid {border}; border-radius:10px; }}"
            )
            cl = QVBoxLayout(card)
            cl.setContentsMargins(12, 10, 12, 10)
            cl.setSpacing(4)

            top = QHBoxLayout()
            kind = prop.get("kind", "")
            tier = _TIER_LABELS.get(prop.get("risk_tier"), "Tier ?")
            kind_lbl = _KIND_LABELS.get(kind, kind)
            is_tier3 = (
                int(prop.get("risk_tier") or proposals.VALID_KINDS.get(kind, 1)) >= 3
                or kind in ("storage_move", "storage_organize")
            )
            title = f"[{tier} · {kind_lbl}] {prop.get('summary', '')}"
            if is_stale:
                title = "【已过期】" + title
            chk = QCheckBox(title)
            chk.setFont(font("body", 13, True))
            if is_stale:
                chk.setChecked(False)
                chk.setEnabled(False)
            else:
                chk.setChecked(not is_tier3)
            chk.toggled.connect(self._update_buttons)
            top.addWidget(chk, 1)

            if is_stale:
                stale_hint = QLabel("只能拒绝，请让 AI 重新提交")
                stale_hint.setFont(font("body", 11))
                stale_hint.setStyleSheet(f"color:{t['yamabuki']};")
                top.addWidget(stale_hint)
                reject_one_btn = Button(
                    self.owner,
                    "拒绝",
                    lambda checked=False, pid=prop["id"]: self._reject_one(pid),
                )
                top.addWidget(reject_one_btn)

            conf = prop.get("confidence")
            meta_txt = f"ID: {prop['id']}"
            if conf is not None:
                meta_txt = f"置信度 {int(round(conf * 100))}% · " + meta_txt
            meta_lbl = QLabel(meta_txt)
            meta_lbl.setFont(font("mono", 11))
            meta_lbl.setStyleSheet(f"color:{t['sub']};")
            top.addWidget(meta_lbl)
            cl.addLayout(top)

            reason = QLabel(f"理由：{prop.get('reason', '')}")
            reason.setWordWrap(True)
            reason.setFont(font("body", 12))
            reason.setStyleSheet(f"color:{t['sub']};")
            cl.addWidget(reason)

            detail_lines = self._format_payload_preview(prop)
            if detail_lines:
                detail = QLabel(detail_lines)
                detail.setWordWrap(True)
                detail.setFont(font("mono", 11))
                detail.setStyleSheet(f"color:{t['ink']}; background:{t['wall']}; border-radius:6px; padding:6px;")
                cl.addWidget(detail)

            if kind == "route_save":
                warn_lbl = QLabel()
                warn_lbl.setObjectName(f"propRouteWarn_{prop['id']}")
                warn_lbl.setWordWrap(True)
                warn_lbl.setFont(font("body", 12, True))
                warn_lbl.setStyleSheet(f"color:{t['beni']}; background:transparent;")
                payload = prop.get("payload") or {}
                if payload.get("base_route_updated_at"):
                    warn_lbl.setText("会替换现有路线图（正在计算打卡迁移影响…）")
                else:
                    warn_lbl.hide()
                cl.addWidget(warn_lbl)
                self._route_warn_labels[prop["id"]] = warn_lbl
                route_props.append(prop)

            self._rows.append((chk, prop))
            self.list_layout.addWidget(card)

        self.list_layout.addStretch(1)
        self._update_buttons()
        if route_props:
            self._schedule_route_previews(gen, route_props)

    def _schedule_route_previews(self, gen: int, route_props: list[dict]) -> None:
        if self._closed or gen != self._preview_gen:
            return
        lib = getattr(self.owner, "lib", None)
        if lib is None:
            return
        if hasattr(self.owner, "run_job") and getattr(self.owner, "busy", False):
            QTimer.singleShot(25, self, lambda g=gen, rp=route_props: self._schedule_route_previews(g, rp))
            return

        def task(_cancel=None):
            out: dict[str, tuple[bool, int]] = {}
            for prop in route_props:
                payload = prop.get("payload") or {}
                wid = payload.get("work_id")
                if wid is None:
                    continue
                existing = routes.get_route(lib, int(wid))
                if existing is None:
                    out[prop["id"]] = (False, 0)
                else:
                    dropped = routes.estimate_dropped_progress(existing, payload.get("graph") or {})
                    out[prop["id"]] = (True, dropped)
            return out

        def done(results):
            if not shiboken6.isValid(self) or self._closed or gen != self._preview_gen:
                return
            for pid, (will_overwrite, dropped) in (results or {}).items():
                lbl = self._route_warn_labels.get(pid)
                if lbl is None or not shiboken6.isValid(lbl):
                    continue
                if will_overwrite:
                    lbl.setText(f"会替换现有路线图 · 按标题迁移后会丢掉 {dropped} 个打卡")
                    lbl.show()
                else:
                    lbl.hide()
            self._update_buttons()

        def failed(_err):
            if shiboken6.isValid(self) and not self._closed and gen == self._preview_gen:
                self._update_buttons()

        if hasattr(self.owner, "run_job"):
            self.owner.run_job("计算路线图预览", task, done, failed, cancellable=False)
        else:
            job = Job(lambda _cancel: task(None), QApplication.instance())
            self._preview_jobs.add(job)
            job.result.connect(done)
            job.failed.connect(failed)
            job.finished.connect(lambda j=job: (self._preview_jobs.discard(j), j.deleteLater()))
            job.start()

    @staticmethod
    def _format_payload_preview(prop: dict) -> str:
        kind = prop.get("kind")
        payload = prop.get("payload") or {}
        lines: list[str] = []
        wids = proposals.payload_work_ids(prop)
        if wids:
            lines.append(f"涉及作品 ID：{', '.join(str(x) for x in wids)}")
        if kind == "art_style_tags":
            items = payload.get("items") or (
                [{"work_id": payload["work_id"], "tags": payload.get("tags") or []}]
                if "work_id" in payload
                else []
            )
            for it in items[:5]:
                lines.append(f"  作品 {it.get('work_id')} → 画风：{', '.join(it.get('tags') or [])}")
        elif kind == "storage_move":
            est_gb = (payload.get("estimated_bytes") or 0) / storage.GIB
            lines.append(f"动作：{payload.get('action')} · 预计体积：{est_gb:.2f} GB")
            cids = payload.get("copy_ids") or []
            if cids:
                lines.append(f"涉及副本 ID：{', '.join(str(x) for x in cids)}")
            moves = payload.get("planned_moves") or []
            for mv in moves[:8]:
                lines.append(f"  {mv.get('src')}  →  {mv.get('dst')}")
            if len(moves) > 8:
                lines.append(f"  …另有 {len(moves) - 8} 条")
        elif kind == "storage_organize":
            est_gb = (payload.get("estimated_bytes") or 0) / storage.GIB
            lines.append(
                f"将整理 {payload.get('planned_moves_count', 0)} 份副本（约 {est_gb:.2f} GB），"
                f"跳过 {payload.get('skipped_count', 0)} 份"
            )
            cids = payload.get("copy_ids") or []
            if cids:
                lines.append(f"涉及副本 ID：{', '.join(str(x) for x in cids)}")
            moves = payload.get("planned_moves") or payload.get("sample_moves") or []
            for mv in moves[:8]:
                lines.append(f"  {mv.get('src')}  →  {mv.get('dst')}")
            if len(moves) > 8:
                lines.append(f"  …另有 {len(moves) - 8} 条")
        elif kind == "bind_metadata":
            lines.append(f"目标外部引用：{payload.get('ref')}")
        elif kind == "retitle":
            pairs = payload.get("items") or (
                [{"work_id": k, "new_title": v} for k, v in payload["titles"].items()]
                if isinstance(payload.get("titles"), dict)
                else []
            )
            for it in pairs[:4]:
                lines.append(f"  作品 {it.get('work_id')} → 新标题：{it.get('new_title')}")
        elif kind == "merge_works":
            lines.append(f"保留：{payload.get('keep_id')} ← 并入：{payload.get('other_ids')}")
        elif kind == "remove_from_library":
            lines.append(f"仅移除库记录（不删磁盘文件），加入忽略列表：{payload.get('ignore', True)}")
        elif kind == "route_save":
            graph = payload.get("graph") or {}
            nodes = graph.get("nodes") or []
            n_nodes = len(nodes)
            n_choices = sum(1 for n in nodes if isinstance(n, dict) and n.get("kind") == "choice")
            n_endings = sum(1 for n in nodes if isinstance(n, dict) and n.get("kind") == "ending")
            lines.append(f"节点数：{n_nodes} · 选择数：{n_choices} · 结局数：{n_endings}")
        res = prop.get("resolution") or {}
        if prop.get("status") == "stale" and res.get("conflicts"):
            lines.append("冲突：" + "; ".join(str(x) for x in res["conflicts"]))
        return "\n".join(lines)

    def _selected_proposals(self) -> list[dict]:
        return [prop for chk, prop in self._rows if chk.isChecked() and chk.isEnabled()]

    def _update_buttons(self) -> None:
        lib = getattr(self.owner, "lib", None)
        readonly = lib is None or lib.readonly
        selected = self._selected_proposals()
        has_sel = bool(selected)
        self.apply_btn.setEnabled(has_sel and not readonly and not self.owner.busy)
        self.reject_btn.setEnabled(has_sel and not self.owner.busy)
        self.status_label.setText(
            "当前库以只读打开，无法应用提案" if readonly else f"已选 {len(selected)} / {len(self._rows)} 条"
        )

    def _select_all(self) -> None:
        for chk, prop in self._rows:
            if prop.get("status") == "stale" or not chk.isEnabled():
                continue
            chk.setChecked(True)

    def _clear_selection(self) -> None:
        for chk, _ in self._rows:
            chk.setChecked(False)

    def _reject_one(self, proposal_id: str) -> None:
        pstore = self._store()
        if pstore is None:
            return
        try:
            pstore.reject(proposal_id, note="用户在界面拒绝")
        except (KeyError, ValueError):
            pass
        self.owner.refresh_proposals_badge()
        self.reload_list()

    def reject_selected(self) -> None:
        pstore = self._store()
        selected = self._selected_proposals()
        if pstore is None or not selected:
            return
        for prop in selected:
            try:
                pstore.reject(prop["id"], note="用户在界面拒绝")
            except (KeyError, ValueError):
                pass
        self.owner.refresh_proposals_badge()
        self.reload_list()

    def apply_selected(self) -> None:
        lib = getattr(self.owner, "lib", None)
        pstore = self._store()
        selected = self._selected_proposals()
        if lib is None or lib.readonly or pstore is None or not selected or self.owner.busy:
            return

        self.apply_btn.setEnabled(False)
        self.reject_btn.setEnabled(False)
        cold_root_allowed = (
            (getattr(getattr(self.owner, "settings", None), "data", None) or {}).get("cold_root")
            or None
        )

        def task(cancel):
            applied = 0
            errors: list[str] = []
            cancelled = False
            for prop in selected:
                if cancel and cancel():
                    cancelled = True
                    break
                pid = prop["id"]
                try:
                    proposals.apply_proposal(
                        lib,
                        pstore,
                        pid,
                        cold_root_allowed=cold_root_allowed,
                        cancel=cancel,
                    )
                    applied += 1
                except (Cancelled, storage.Cancelled):
                    cancelled = True
                    break
                except Exception as exc:
                    errors.append(f"{pid}: {exc}")
            return applied, errors, cancelled

        def done(result):
            applied, errors, cancelled = result
            self.owner.refresh_proposals_badge()
            self.reload_list()
            page = self.owner.library_page
            select = page.detail.work.id if page.detail_open() and page.detail.work else None
            msg = f"已取消（已应用 {applied} 条）" if cancelled else f"已应用 {applied} 条 AI 建议"
            if errors:
                msg += f"（{len(errors)} 条未成功：{errors[0]}）"
            self.owner.reload_library(
                select=select,
                message=msg,
                message_kind="done" if (not errors and not cancelled) else "info",
            )

        def failed(error):
            self.owner.refresh_proposals_badge()
            self.reload_list()
            self.owner.notify(str(error), kind="error")

        self.owner.run_job(
            "应用 AI 建议",
            task,
            done,
            failed,
            cancellable=True,
            writes_library=True,
        )

    def done(self, result):
        self._closed = True
        self._preview_gen += 1
        super().done(result)

    def closeEvent(self, event):
        self._closed = True
        self._preview_gen += 1
        super().closeEvent(event)
