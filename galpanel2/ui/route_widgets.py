"""Interactive story route graph canvas, detail section, viewer, and fetch/compile dialog."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import time

import shiboken6
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from galpanel2.core import binding, launchopts, route_compile, route_html, route_renpy, routes, sites, twodfan
from galpanel2.core.domain import NotLaunchable
from .metawidgets import FlowLayout, clear_layout
from .theme import font
from .twodfan_web import WebFetcher
from .widgets import Button, rounded
from .workers import Job

_RUNNING: set[Job] = set()
MAX_GUIDE_PAGES = 5


class _DialogDelivery(QObject):
    def __init__(self, host, generation, done, failed):
        super().__init__(host)
        self.host = host
        self.generation = generation
        self.done_callback = done
        self.failed_callback = failed

    @Slot(object)
    def result(self, value):
        if not getattr(self.host, "_closed", False) and getattr(self.host, "_generation", 0) == self.generation:
            self.done_callback(value)
        self.deleteLater()

    @Slot(object)
    def failed(self, error):
        if not getattr(self.host, "_closed", False) and getattr(self.host, "_generation", 0) == self.generation:
            self.failed_callback(error)
        self.deleteLater()


def _run_background_job(owner, label: str, task, done, failed, *, writes_library: bool = False):
    """Run a DB/background task on a worker thread, using Window.run_job when available."""
    if hasattr(owner, "run_job"):
        return owner.run_job(label, task, done, failed, cancellable=False, writes_library=writes_library)

    job = Job(lambda _cancel: task(lambda: False), QApplication.instance())
    _RUNNING.add(job)
    job.result.connect(done)
    job.failed.connect(failed)

    def _cleanup():
        _RUNNING.discard(job)
        job.deleteLater()

    job.finished.connect(_cleanup)
    job.start()
    return job


def _route_display_name(rdef: routes.RouteDef, spoiler_mode: str) -> str:
    if spoiler_mode == "hide" and rdef.is_spoiler:
        return rdef.spoiler_name or "隐藏路线"
    return rdef.name


def _is_node_masked(
    node: routes.RouteNode,
    routes_by_id: dict[str, routes.RouteDef],
    spoiler_mode: str,
    revealed: set[str],
) -> bool:
    if spoiler_mode != "hide" or node.id in revealed:
        return False
    rdef = routes_by_id.get(node.route_id or "")
    return bool(node.spoiler or (rdef is not None and rdef.is_spoiler))


def _node_display_title(
    node: routes.RouteNode,
    routes_by_id: dict[str, routes.RouteDef],
    spoiler_mode: str,
    revealed: set[str],
) -> str:
    if _is_node_masked(node, routes_by_id, spoiler_mode, revealed):
        return node.spoiler_title or ("隐藏结局（点击揭开）" if node.kind == "ending" else "剧透已隐藏 · 点击揭开")
    return node.title


def _recommended_order_text(graph: routes.RouteGraph, spoiler_mode: str) -> str:
    if not graph.recommended_order:
        return ""
    by_id = {r.id: r for r in graph.routes}
    parts = [_route_display_name(by_id[rid], spoiler_mode) for rid in graph.recommended_order if rid in by_id]
    return " → ".join(parts)


def _progress_summary(route: routes.WorkRoute) -> str:
    endings = [n for n in route.graph.nodes if n.kind == "ending"]
    if endings:
        done = sum(1 for n in endings if n.id in route.progress)
        return f"已通 {done}/{len(endings)} 结局"
    total = len(route.graph.nodes)
    done = sum(1 for n in route.graph.nodes if n.id in route.progress)
    return f"已打卡 {done}/{total} 节点"


def inspector_text(route: routes.WorkRoute, node_id: str, revealed: set[str]) -> str:
    """Build inspector bar summary for a route node, respecting spoiler hiding."""
    nodes_by_id = {n.id: n for n in route.graph.nodes}
    node = nodes_by_id.get(node_id)
    if node is None:
        return "未找到该节点"
    routes_by_id = {r.id: r for r in route.graph.routes}
    masked = _is_node_masked(node, routes_by_id, route.spoiler_mode, revealed)
    title = _node_display_title(node, routes_by_id, route.spoiler_mode, revealed)
    parts = [title]
    if not masked:
        if node.route_id and node.route_id in routes_by_id:
            parts.append(f"路线：{routes_by_id[node.route_id].name}")
        if node.save_slot:
            parts.append(f"存档：{node.save_slot}")
        incoming = [
            e for e in route.graph.edges if e.target == node.id and (e.label or e.condition)
        ]
        if incoming:
            cond_texts: list[str] = []
            for e in incoming[:3]:
                if (
                    route.spoiler_mode == "hide"
                    and e.spoiler
                    and e.id not in revealed
                    and e.target not in revealed
                ):
                    cond_texts.append("（剧透条件已隐藏）")
                else:
                    cond_texts.append(" / ".join(x for x in (e.label, e.condition) if x))
            parts.append("前置：" + "；".join(cond_texts))
        if node.note:
            parts.append(node.note)
    else:
        parts.append("已开启防剧透遮罩，可点右侧「揭开此节点」单独查看")
    return " · ".join(parts)


def route_status_text(route: routes.WorkRoute) -> str:
    """Build status bar text for the route viewer, hiding warning details in spoiler-hide mode."""
    src = route.source
    src_desc = f"来源：{src.kind}" + (f" · {src.label}" if src.label else "")
    warnings = route.graph.warnings
    if warnings:
        if route.spoiler_mode == "hide":
            src_desc += f" · 注意：有 {len(warnings)} 条编译提示（关闭防剧透后可见）"
        else:
            src_desc += f" · 注意：{'；'.join(warnings[:2])}"
    return src_desc


def _make_route_web_page_cls():
    from PySide6.QtWebEngineCore import QWebEnginePage

    class _RouteWebPage(QWebEnginePage):
        def __init__(self, parent, on_console):
            super().__init__(parent)
            self._on_console = on_console
            self._allowed_local_file: Path | None = None

        def allow_local_file(self, path: Path | None) -> None:
            self._allowed_local_file = path.resolve() if path is not None else None

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):
            if url.scheme() in ("about", "data"):
                return True
            if is_main_frame and url.isLocalFile() and self._allowed_local_file is not None:
                try:
                    return Path(url.toLocalFile()).resolve() == self._allowed_local_file
                except OSError:
                    return False
            return False

        def javaScriptConsoleMessage(self, level, message, line_number, source_id):
            self._on_console(message)

    return _RouteWebPage


class RouteCanvasWidget(QWidget):
    """Offline interactive SVG route canvas backed by lazy QWebEngineView."""

    node_selected = Signal(object)  # str | None
    progress_toggled = Signal(str)
    spoiler_revealed = Signal(str)
    highlight_cleared = Signal()

    def __init__(self, owner, *, interactive_wheel: bool = False, canvas_factory=None, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.interactive_wheel = interactive_wheel
        self._canvas_factory = canvas_factory
        self._route: routes.WorkRoute | None = None
        self._direction = "LR"
        self._last_html = ""
        self._view = None
        self._page = None
        self._adapter = None
        self._screenshot_summary: QLabel | None = None
        self._page_ready = False
        self._pending_js: list[str] = []

        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(0)

    def has_web_view(self) -> bool:
        return self._view is not None

    def last_html(self) -> str:
        return self._last_html

    def _ensure_backend(self) -> None:
        if self._adapter is not None or self._view is not None or self._screenshot_summary is not None:
            return
        if self._canvas_factory is not None:
            self._adapter = self._canvas_factory(self)
            widget = self._adapter.widget() if hasattr(self._adapter, "widget") else self._adapter
            if isinstance(widget, QWidget):
                self._lay.addWidget(widget)
            return
        if getattr(self.owner, "screenshot_mode", False):
            lbl = QLabel()
            lbl.setObjectName("routeScreenshotSummary")
            lbl.setWordWrap(True)
            lbl.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
            lbl.setContentsMargins(16, 14, 16, 14)
            lbl.setFont(font("body", 12.5))
            self._screenshot_summary = lbl
            self._lay.addWidget(lbl)
            return

        from PySide6.QtWebEngineWidgets import QWebEngineView

        page_cls = _make_route_web_page_cls()
        self._view = QWebEngineView(self)
        self._page = page_cls(self._view, self._on_console_message)
        self._view.setPage(self._page)
        self._view.loadFinished.connect(self._on_load_finished)
        self._lay.addWidget(self._view)

    def _on_load_finished(self, ok: bool) -> None:
        self._page_ready = bool(ok)
        if ok and self._pending_js and self._page is not None:
            pending = self._pending_js[:]
            self._pending_js.clear()
            for script in pending:
                self._page.runJavaScript(script)

    def _on_console_message(self, message: str) -> None:
        prefix = "__GP2_ROUTE__"
        if not isinstance(message, str) or not message.startswith(prefix):
            return
        try:
            payload = json.loads(message[len(prefix):])
        except ValueError:
            return
        if isinstance(payload, dict):
            self.simulate_js_event(payload)

    def simulate_js_event(self, payload: dict) -> None:
        kind = payload.get("type")
        if kind == "select":
            self.node_selected.emit(payload.get("nodeId"))
        elif kind == "toggle_progress":
            nid = payload.get("nodeId")
            if isinstance(nid, str) and nid:
                self.progress_toggled.emit(nid)
        elif kind == "reveal_node":
            nid = payload.get("nodeId")
            if isinstance(nid, str) and nid:
                self.spoiler_revealed.emit(nid)
        elif kind == "clear_highlight":
            self.highlight_cleared.emit()

    def _run_js(self, script: str) -> None:
        if self._adapter is not None and hasattr(self._adapter, "run_js"):
            self._adapter.run_js(script)
            return
        if self._page is None:
            return
        if not self._page_ready:
            self._pending_js.append(script)
            return
        self._page.runJavaScript(script)

    def set_route(self, route: routes.WorkRoute | None, *, direction: str = "LR") -> None:
        self._route = route
        self._direction = direction if direction in ("LR", "TB") else "LR"
        if route is None:
            self._last_html = ""
            self._pending_js.clear()
            return
        self._ensure_backend()
        html = route_html.build_route_html(
            route,
            self.owner.theme.roles,
            direction=self._direction,
            interactive_wheel=self.interactive_wheel,
        )
        self._last_html = html
        if self._adapter is not None:
            if hasattr(self._adapter, "set_html"):
                self._adapter.set_html(html)
            return
        if self._screenshot_summary is not None:
            self._update_screenshot_summary(route)
            return
        if self._view is not None:
            self._page_ready = False
            self._pending_js.clear()
            if route_html.html_load_mode(html) == "file":
                cache_dir = sites.settings_dir() / "route_cache"
                cache_dir.mkdir(parents=True, exist_ok=True)
                cache_file = cache_dir / f"route-{int(route.work_id)}.html"
                cache_file.write_text(html, encoding="utf-8")
                if self._page is not None and hasattr(self._page, "allow_local_file"):
                    self._page.allow_local_file(cache_file)
                self._view.setUrl(QUrl.fromLocalFile(str(cache_file)))
            else:
                if self._page is not None and hasattr(self._page, "allow_local_file"):
                    self._page.allow_local_file(None)
                self._view.setHtml(html, QUrl("about:blank"))

    def _update_screenshot_summary(self, route: routes.WorkRoute) -> None:
        if self._screenshot_summary is None:
            return
        t = self.owner.theme
        self._screenshot_summary.setStyleSheet(
            f"background:{t.roles['wall']}; color:{t.roles['ink']}; "
            f"border:1px solid {t.roles['line']}; border-radius:10px;"
        )
        g = route.graph
        routes_by_id = {r.id: r for r in g.routes}
        endings = [
            _node_display_title(n, routes_by_id, route.spoiler_mode, set())
            for n in g.nodes
            if n.kind == "ending"
        ]
        summary = (
            f"路线：{len(g.routes)} 条 · 节点：{len(g.nodes)} · 连线：{len(g.edges)} · {_progress_summary(route)}\n"
            + ("结局：" + " / ".join(endings[:6]) if endings else "")
        ).strip()
        self._screenshot_summary.setText(summary)

    def sync_progress(self, progress: frozenset[str]) -> None:
        """Push authoritative progress state back to the JS canvas and redraw."""
        items = sorted(progress or ())
        if self._adapter is not None and hasattr(self._adapter, "update_state"):
            self._adapter.update_state({"progress": items})
        if self._screenshot_summary is not None and self._route is not None:
            self._update_screenshot_summary(self._route)
        encoded = json.dumps(items, ensure_ascii=False).replace("</", "<\\/")
        self._run_js(
            f"if (window.GP2Route) {{ window.GP2Route.setState({{progress: {encoded}}}); }}"
        )

    def update_state(self, patch: dict) -> None:
        if self._adapter is not None and hasattr(self._adapter, "update_state"):
            self._adapter.update_state(patch)
        if self._screenshot_summary is not None and self._route is not None:
            self._update_screenshot_summary(self._route)
        encoded = json.dumps(patch, ensure_ascii=False).replace("</", "<\\/")
        self._run_js(f"window.GP2Route && window.GP2Route.setState({encoded});")

    def fit(self) -> None:
        self._run_js("window.GP2Route && window.GP2Route.fit();")

    def cleanup(self) -> None:
        if self._view is not None:
            self._view.setPage(None)
            if self._page is not None:
                self._page.deleteLater()
                self._page = None
            self._view.deleteLater()
            self._view = None


class _NodeInspectorBar(QFrame):
    progress_clicked = Signal()
    reveal_clicked = Signal()
    highlight_toggled = Signal(bool)

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        self.setObjectName("routeNodeInspector")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)

        self.info_label = QLabel("点击图中的节点查看选项条件、存档点或结局详情")
        self.info_label.setObjectName("routeNodeInfo")
        self.info_label.setWordWrap(True)
        self.info_label.setTextFormat(Qt.TextFormat.PlainText)
        self.info_label.setFont(font("body", 12))
        lay.addWidget(self.info_label, 1)

        self.reveal_button = Button(owner, "揭开此节点", lambda: self.reveal_clicked.emit())
        self.reveal_button.setObjectName("routeNodeRevealButton")
        self.reveal_button.setFixedHeight(30)
        self.reveal_button.hide()
        lay.addWidget(self.reveal_button)

        self.highlight_button = Button(owner, "高亮前置路径", lambda: self._on_highlight_clicked())
        self.highlight_button.setObjectName("routeHighlightButton")
        self.highlight_button.setFixedHeight(30)
        self.highlight_button.choice = True
        self.highlight_button.hide()
        lay.addWidget(self.highlight_button)

        self.progress_button = Button(owner, "✓ 标记已通", lambda: self.progress_clicked.emit())
        self.progress_button.setObjectName("routeNodeProgressButton")
        self.progress_button.setFixedHeight(30)
        self.progress_button.hide()
        lay.addWidget(self.progress_button)
        self.apply_theme()

    def _on_highlight_clicked(self) -> None:
        nxt = not self.highlight_button.selected
        self.highlight_button.selected = nxt
        self.highlight_button.update()
        self.highlight_toggled.emit(nxt)

    def set_highlight_state(self, active: bool) -> None:
        self.highlight_button.selected = bool(active)
        self.highlight_button.update()

    def show_node(
        self,
        route: routes.WorkRoute | None,
        node_id: str | None,
        revealed: set[str],
        *,
        writable: bool,
        busy: bool = False,
    ) -> None:
        if route is None or not node_id:
            self.info_label.setText("点击图中的节点查看选项条件、存档点或结局详情")
            self.reveal_button.hide()
            self.highlight_button.hide()
            self.progress_button.hide()
            return
        nodes_by_id = {n.id: n for n in route.graph.nodes}
        node = nodes_by_id.get(node_id)
        if node is None:
            self.info_label.setText("未找到该节点")
            self.reveal_button.hide()
            self.highlight_button.hide()
            self.progress_button.hide()
            return

        routes_by_id = {r.id: r for r in route.graph.routes}
        masked = _is_node_masked(node, routes_by_id, route.spoiler_mode, revealed)

        self.info_label.setText(inspector_text(route, node_id, revealed))
        self.reveal_button.setVisible(masked)
        self.highlight_button.show()

        done = node.id in route.progress
        self.progress_button.setText("取消已通" if done else "✓ 标记已通")
        self.progress_button.selected = done
        self.progress_button.choice = done
        self.progress_button.setEnabled(writable and not busy)
        self.progress_button.show()
        self.progress_button.update()

    def apply_theme(self) -> None:
        t = self.owner.theme
        self.setStyleSheet(
            f"QFrame#routeNodeInspector {{ background:{t.roles['card']}; "
            f"border:1px solid {t.roles['line']}; border-radius:10px; }}"
        )
        self.info_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent;")


class DetailRouteSection(QWidget):
    """Detail page section hosting the offline interactive story route DAG."""

    def __init__(self, detail, *, canvas_factory=None):
        super().__init__(detail)
        self.detail = detail
        self.owner = detail.owner
        self.page = detail.library_page
        self._canvas_factory = canvas_factory
        self.setObjectName("detailRouteSection")

        self.route: routes.WorkRoute | None = None
        self.direction = "LR"
        self.selected_node_id: str | None = None
        self.revealed_nodes: set[str] = set()
        self.highlight_ancestors = False
        self._busy_write = False
        self._viewer: RouteViewerDialog | None = None
        self._fetch_dialog: RouteFetchDialog | None = None

        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(0, 24, 0, 8)
        self._outer.setSpacing(10)

        self.divider = QWidget()
        self.divider.setFixedHeight(1)
        self._outer.addWidget(self.divider)

        header = QHBoxLayout()
        header.setContentsMargins(0, 6, 0, 0)
        header.setSpacing(8)

        self.heading_label = QLabel("剧情路线图")
        self.heading_label.setFont(font("body", 14, True))
        header.addWidget(self.heading_label)

        self.progress_pill = QLabel()
        self.progress_pill.setObjectName("routeProgressPill")
        self.progress_pill.setFont(font("body", 11.5, True))
        self.progress_pill.setContentsMargins(8, 2, 8, 2)
        header.addWidget(self.progress_pill)

        self.order_label = QLabel()
        self.order_label.setObjectName("routeOrderLabel")
        self.order_label.setFont(font("body", 11.5))
        header.addWidget(self.order_label, 1)

        self.spoiler_button = Button(self.owner, "防剧透：开", self.toggle_spoiler)
        self.spoiler_button.setObjectName("routeSpoilerToggle")
        self.spoiler_button.setFixedHeight(28)
        self.spoiler_button.choice = True
        header.addWidget(self.spoiler_button)

        self.direction_button = Button(self.owner, "布局：横向", self.toggle_direction)
        self.direction_button.setObjectName("routeDirectionToggle")
        self.direction_button.setFixedHeight(28)
        header.addWidget(self.direction_button)

        self.expand_button = Button(self.owner, "放大查看", self.open_viewer)
        self.expand_button.setObjectName("routeExpandButton")
        self.expand_button.setFixedHeight(28)
        header.addWidget(self.expand_button)

        self.fetch_button = Button(self.owner, "获取 / 更新", self.open_fetch)
        self.fetch_button.setObjectName("routeFetchButton")
        self.fetch_button.setFixedHeight(28)
        self.fetch_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        header.addWidget(self.fetch_button)
        self._outer.addLayout(header)

        # Empty banner (shown when a work has no route yet; zero WebEngine initialization).
        self.empty_bar = QFrame()
        self.empty_bar.setObjectName("routeEmptyBar")
        eb = QHBoxLayout(self.empty_bar)
        eb.setContentsMargins(14, 10, 12, 10)
        eb.setSpacing(10)
        self.empty_text = QLabel("还没有剧情路线图 · 支持从 2DFan 自动获取、粘贴攻略或导入本地文件由 AI 编译生成")
        self.empty_text.setWordWrap(True)
        self.empty_text.setFont(font("body", 12))
        eb.addWidget(self.empty_text, 1)
        self.empty_fetch_button = Button(self.owner, "获取 / 导入路线图", self.open_fetch)
        self.empty_fetch_button.setObjectName("routeEmptyFetchButton")
        self.empty_fetch_button.setFixedHeight(30)
        self.empty_fetch_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.empty_fetch_button.setMaximumWidth(220)
        eb.addWidget(self.empty_fetch_button)
        self._outer.addWidget(self.empty_bar)

        # Populated container (lazy canvas + node inspector).
        self.graph_holder = QWidget()
        self.graph_holder.setObjectName("routeGraphHolder")
        gl = QVBoxLayout(self.graph_holder)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(8)

        self.canvas = RouteCanvasWidget(self.owner, interactive_wheel=False, canvas_factory=canvas_factory)
        self.canvas.setFixedHeight(400)
        self.canvas.node_selected.connect(self._on_node_selected)
        self.canvas.progress_toggled.connect(self.toggle_node_progress)
        self.canvas.spoiler_revealed.connect(self._on_canvas_reveal)
        self.canvas.highlight_cleared.connect(self._on_highlight_cleared)
        gl.addWidget(self.canvas)

        self.inspector = _NodeInspectorBar(self.owner)
        self.inspector.progress_clicked.connect(lambda: self.toggle_node_progress())
        self.inspector.reveal_clicked.connect(self.reveal_selected_node)
        self.inspector.highlight_toggled.connect(self._set_highlight_ancestors)
        gl.addWidget(self.inspector)
        self._outer.addWidget(self.graph_holder)

        self.hide()
        self.apply_theme()

    def set_canvas_factory(self, factory) -> None:
        self._canvas_factory = factory
        self.canvas._canvas_factory = factory

    def set_right_reserve(self, width: int) -> None:
        margins = self._outer.contentsMargins()
        target = max(0, width)
        if margins.right() != target:
            self._outer.setContentsMargins(0, 24, target, 8)

    def apply_theme(self) -> None:
        t = self.owner.theme
        self.divider.setStyleSheet(f"background:{t.roles['line']}")
        self.heading_label.setStyleSheet(f"color:{t.roles['ink']}; background:transparent")
        self.order_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.progress_pill.setStyleSheet(
            f"background:{t.roles['usube']}; color:{t.roles['beni']}; border-radius:8px; padding:2px 8px;"
        )
        self.empty_bar.setStyleSheet(
            f"QFrame#routeEmptyBar {{ background:{t.roles['card']}; border:1px solid {t.roles['line']}; border-radius:10px; }}"
        )
        self.empty_text.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.inspector.apply_theme()
        if self.route is not None:
            self.canvas.update_state({"themeRoles": dict(t.roles)})

    def set_work(self, work) -> None:
        if work is None:
            self.route = None
            self.selected_node_id = None
            self.revealed_nodes.clear()
            self.highlight_ancestors = False
            self.canvas.set_route(None)
            self.hide()
            return

        routes_map = getattr(self.page, "routes", {})
        route = routes_map.get(work.id)
        changed_work = (self.route is None or self.route.work_id != work.id or route is not self.route)
        self.route = route
        if changed_work:
            self.selected_node_id = None
            self.revealed_nodes.clear()
            self.highlight_ancestors = False
            self.inspector.set_highlight_state(False)

        writable = self.page.writable()
        self.fetch_button.setEnabled(writable)
        self.empty_fetch_button.setEnabled(writable)

        has_route = route is not None
        self.empty_bar.setVisible(not has_route)
        self.graph_holder.setVisible(has_route)
        self.progress_pill.setVisible(has_route)
        self.order_label.setVisible(has_route)
        self.spoiler_button.setVisible(has_route)
        self.direction_button.setVisible(has_route)
        self.expand_button.setVisible(has_route)
        self.fetch_button.setVisible(has_route)

        if has_route:
            self._sync_header_and_inspector()
            self.canvas.set_route(route, direction=self.direction)
        else:
            self.canvas.set_route(None)

        self.show()

    def _sync_header_and_inspector(self) -> None:
        route = self.route
        if route is None:
            return
        self.progress_pill.setText(_progress_summary(route))
        order_txt = _recommended_order_text(route.graph, route.spoiler_mode)
        self.order_label.setText(f"推荐顺序：{order_txt}" if order_txt else "")
        hide_on = route.spoiler_mode == "hide"
        self.spoiler_button.setText("防剧透：开" if hide_on else "防剧透：关")
        self.spoiler_button.selected = hide_on
        self.spoiler_button.setEnabled(self.page.writable() and not self._busy_write)
        self.spoiler_button.update()
        self.direction_button.setText("布局：横向" if self.direction == "LR" else "布局：纵向")
        self.inspector.show_node(
            route,
            self.selected_node_id,
            self.revealed_nodes,
            writable=self.page.writable(),
            busy=self._busy_write,
        )

    def _on_node_selected(self, node_id) -> None:
        self.selected_node_id = node_id if isinstance(node_id, str) and node_id else None
        active = self.selected_node_id is not None
        self.highlight_ancestors = active
        self.inspector.set_highlight_state(active)
        self._sync_header_and_inspector()

    def _on_canvas_reveal(self, node_id: str) -> None:
        self.revealed_nodes.add(node_id)
        self._sync_header_and_inspector()

    def _on_highlight_cleared(self) -> None:
        self.highlight_ancestors = False
        self.inspector.set_highlight_state(False)

    def reveal_selected_node(self) -> None:
        if not self.selected_node_id:
            return
        self.revealed_nodes.add(self.selected_node_id)
        self.canvas.update_state({"revealNode": self.selected_node_id})
        self._sync_header_and_inspector()

    def _set_highlight_ancestors(self, active: bool) -> None:
        self.highlight_ancestors = bool(active)
        self.canvas.update_state({"highlightAncestors": self.highlight_ancestors, "selectedId": self.selected_node_id})

    def toggle_direction(self) -> None:
        self.direction = "TB" if self.direction == "LR" else "LR"
        if self.route is not None:
            self.canvas.set_route(self.route, direction=self.direction)
            self._sync_header_and_inspector()

    def _commit_route_update(self, work_id: int, new_route: routes.WorkRoute | None) -> None:
        routes_map = getattr(self.page, "routes", None)
        if isinstance(routes_map, dict):
            if new_route is None:
                routes_map.pop(work_id, None)
            else:
                routes_map[work_id] = new_route
        if self.detail.work is not None and self.detail.work.id == work_id:
            if new_route is None:
                self.set_work(self.detail.work)
            else:
                self.route = new_route
                self._sync_header_and_inspector()
                self.canvas.update_state(
                    {
                        "progress": sorted(new_route.progress),
                        "spoilerMode": new_route.spoiler_mode,
                    }
                )
        if self._viewer is not None and shiboken6.isValid(self._viewer) and self._viewer.isVisible() and self._viewer.work_id == work_id:
            self._viewer.apply_external_route(new_route)

    def toggle_spoiler(self) -> None:
        route = self.route
        if route is None or not self.page.writable() or self._busy_write or getattr(self.owner, "busy", False):
            return
        lib = self.owner.lib
        wid = route.work_id
        new_mode = "show" if route.spoiler_mode == "hide" else "hide"
        self._busy_write = True
        self._sync_header_and_inspector()

        def task(_cancel):
            routes.set_spoiler_mode(lib, wid, new_mode)
            return routes.get_route(lib, wid)

        def done(updated):
            self._busy_write = False
            self._commit_route_update(wid, updated)

        def failed(error):
            self._busy_write = False
            self._sync_header_and_inspector()
            if hasattr(self.owner, "notify"):
                self.owner.notify(f"切换防剧透失败：{error}", kind="error")

        _run_background_job(self.owner, "更新剧透设置", task, done, failed, writes_library=True)

    def toggle_node_progress(self, node_id: str | None = None) -> None:
        route = self.route
        nid = node_id or self.selected_node_id
        if route is None or not nid or not self.page.writable() or self._busy_write or getattr(self.owner, "busy", False):
            self.canvas.sync_progress(route.progress if route is not None else frozenset())
            return
        lib = self.owner.lib
        wid = route.work_id
        next_done = nid not in route.progress
        self._busy_write = True
        self._sync_header_and_inspector()

        def task(_cancel):
            routes.set_node_progress(lib, wid, nid, next_done)
            return routes.get_route(lib, wid)

        def done(updated):
            self._busy_write = False
            self._commit_route_update(wid, updated)

        def failed(error):
            self._busy_write = False
            cur = self.route
            self.canvas.sync_progress(cur.progress if cur is not None else route.progress)
            self._sync_header_and_inspector()
            if hasattr(self.owner, "notify"):
                self.owner.notify(f"更新通关打卡失败：{error}", kind="error")

        try:
            _run_background_job(self.owner, "更新路线打卡", task, done, failed, writes_library=True)
        except Exception as exc:
            failed(exc)

    def open_viewer(self) -> None:
        if self.route is None:
            return
        if self._viewer is not None and shiboken6.isValid(self._viewer) and self._viewer.isVisible():
            self._viewer.raise_()
            self._viewer.activateWindow()
            return
        viewer = RouteViewerDialog(
            self.owner,
            self.route.work_id,
            self.route,
            direction=self.direction,
            canvas_factory=self._canvas_factory,
            on_route_changed=self._on_child_route_changed,
        )
        self._viewer = viewer
        viewer.destroyed.connect(lambda: setattr(self, "_viewer", None) if shiboken6.isValid(self) and self._viewer is viewer else None)
        viewer.show()

    def open_fetch(self) -> None:
        work = self.detail.work
        if work is None or not self.page.writable() or getattr(self.owner, "busy", False):
            return
        if self._fetch_dialog is not None and shiboken6.isValid(self._fetch_dialog) and self._fetch_dialog.isVisible():
            self._fetch_dialog.raise_()
            self._fetch_dialog.activateWindow()
            return
        dlg = RouteFetchDialog(
            self.owner,
            work.id,
            canvas_factory=self._canvas_factory,
            on_saved=self._on_route_saved_from_dialog,
        )
        dlg.setModal(True)
        self._fetch_dialog = dlg
        dlg.destroyed.connect(lambda: setattr(self, "_fetch_dialog", None) if shiboken6.isValid(self) and self._fetch_dialog is dlg else None)
        dlg.show()

    def _on_route_saved_from_dialog(self, saved: routes.WorkRoute) -> None:
        routes_map = getattr(self.page, "routes", None)
        if isinstance(routes_map, dict):
            routes_map[saved.work_id] = saved
        if self.detail.work is not None and self.detail.work.id == saved.work_id:
            self.set_work(self.detail.work)
        if self._viewer is not None and shiboken6.isValid(self._viewer) and self._viewer.isVisible() and self._viewer.work_id == saved.work_id:
            self._viewer.apply_external_route(saved)

    def _on_child_route_changed(self, work_id: int, new_route: routes.WorkRoute | None) -> None:
        routes_map = getattr(self.page, "routes", None)
        if isinstance(routes_map, dict):
            if new_route is None:
                routes_map.pop(work_id, None)
            else:
                routes_map[work_id] = new_route
        if self.detail.work is not None and self.detail.work.id == work_id:
            if new_route is None:
                self.set_work(self.detail.work)
            else:
                self.route = new_route
                self._sync_header_and_inspector()
                self.canvas.set_route(new_route, direction=self.direction)


class RouteViewerDialog(QDialog):
    """Full-size interactive modal viewer for one work's route DAG."""

    def __init__(
        self,
        owner,
        work_id: int,
        route: routes.WorkRoute,
        *,
        direction: str = "LR",
        canvas_factory=None,
        on_route_changed=None,
    ):
        super().__init__(owner)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.owner = owner
        self.work_id = work_id
        self.route: routes.WorkRoute | None = route
        self.direction = direction if direction in ("LR", "TB") else "LR"
        self._canvas_factory = canvas_factory
        self._on_route_changed = on_route_changed
        self.selected_node_id: str | None = None
        self.revealed_nodes: set[str] = set()
        self.highlight_ancestors = False
        self.active_route_filter: str | None = None
        self._busy_write = False
        self._closed = False

        self.setObjectName("routeViewerDialog")
        work_title = self._resolve_work_title()
        self.setWindowTitle(f"剧情路线图 · {work_title}")
        self.resize(1180, 780)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.title_label = QLabel(work_title)
        self.title_label.setFont(font("body", 16, True))
        top.addWidget(self.title_label)

        self.progress_pill = QLabel()
        self.progress_pill.setFont(font("body", 12, True))
        top.addWidget(self.progress_pill)
        top.addStretch(1)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("routeViewerSearch")
        self.search_edit.setPlaceholderText("搜索节点/选项/结局…")
        self.search_edit.setFixedWidth(210)
        self.search_edit.returnPressed.connect(self._find_next_match)
        top.addWidget(self.search_edit)

        self.spoiler_button = Button(owner, "防剧透：开", self.toggle_spoiler)
        self.spoiler_button.setObjectName("viewerSpoilerToggle")
        self.spoiler_button.choice = True
        top.addWidget(self.spoiler_button)

        self.direction_button = Button(owner, "布局：横向", self.toggle_direction)
        self.direction_button.setObjectName("viewerDirectionToggle")
        top.addWidget(self.direction_button)

        self.export_button = Button(owner, "导出 JSON", self.export_json)
        self.export_button.setObjectName("viewerExportButton")
        top.addWidget(self.export_button)

        self.recompile_button = Button(owner, "重新编译", self.reopen_fetch)
        self.recompile_button.setObjectName("viewerRecompileButton")
        top.addWidget(self.recompile_button)

        self.delete_button = Button(owner, "删除路线图", self.delete_route)
        self.delete_button.setObjectName("viewerDeleteButton")
        top.addWidget(self.delete_button)
        lay.addLayout(top)

        self.route_pills_holder = QWidget()
        self.route_pills_flow = FlowLayout(self.route_pills_holder, spacing=6)
        self.route_pills_flow.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.route_pills_holder)

        self.canvas = RouteCanvasWidget(owner, interactive_wheel=True, canvas_factory=canvas_factory)
        self.canvas.node_selected.connect(self._on_node_selected)
        self.canvas.progress_toggled.connect(self.toggle_node_progress)
        self.canvas.spoiler_revealed.connect(self._on_canvas_reveal)
        self.canvas.highlight_cleared.connect(self._on_highlight_cleared)
        lay.addWidget(self.canvas, 1)

        self.inspector = _NodeInspectorBar(owner)
        self.inspector.progress_clicked.connect(lambda: self.toggle_node_progress())
        self.inspector.reveal_clicked.connect(self.reveal_selected_node)
        self.inspector.highlight_toggled.connect(self._set_highlight_ancestors)
        lay.addWidget(self.inspector)

        self.status_label = QLabel()
        self.status_label.setFont(font("body", 11.5))
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.status_label)

        self.apply_theme()
        self._render_full()

    def _resolve_work_title(self) -> str:
        page = getattr(self.owner, "library_page", None)
        if page is not None and self.work_id in getattr(page, "details", {}):
            return page.details[self.work_id].title
        return f"作品 {self.work_id}"

    def _writable(self) -> bool:
        lib = getattr(self.owner, "lib", None)
        return bool(lib and not lib.readonly)

    def apply_theme(self) -> None:
        t = self.owner.theme
        self.setStyleSheet(f"QDialog#routeViewerDialog {{ background:{t.roles['paper']}; color:{t.roles['ink']}; }}")
        self.title_label.setStyleSheet(f"color:{t.roles['ink']}; background:transparent")
        self.progress_pill.setStyleSheet(
            f"background:{t.roles['usube']}; color:{t.roles['beni']}; border-radius:8px; padding:3px 10px;"
        )
        self.status_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.inspector.apply_theme()

    def apply_external_route(self, new_route: routes.WorkRoute | None) -> None:
        self.route = new_route
        if new_route is None:
            self.close()
            return
        self._render_full()

    def _render_full(self) -> None:
        if self.route is None:
            return
        self.canvas.set_route(self.route, direction=self.direction)
        self._rebuild_route_pills()
        self._sync_controls()

    def _rebuild_route_pills(self) -> None:
        clear_layout(self.route_pills_flow)
        if self.route is None:
            return
        all_btn = Button(self.owner, "全部路线", lambda: self._set_route_filter(None))
        all_btn.setFixedHeight(26)
        all_btn.choice = True
        all_btn.selected = self.active_route_filter is None
        self.route_pills_flow.addWidget(all_btn)
        for rdef in self.route.graph.routes:
            label = _route_display_name(rdef, self.route.spoiler_mode)
            btn = Button(self.owner, label, lambda checked=False, rid=rdef.id: self._set_route_filter(rid))
            btn.setFixedHeight(26)
            btn.choice = True
            btn.selected = self.active_route_filter == rdef.id
            self.route_pills_flow.addWidget(btn)

    def _set_route_filter(self, route_id: str | None) -> None:
        self.active_route_filter = None if self.active_route_filter == route_id else route_id
        self._rebuild_route_pills()
        self.canvas.update_state({"highlightRouteId": self.active_route_filter})

    def _sync_controls(self) -> None:
        route = self.route
        if route is None:
            return
        writable = self._writable()
        self.progress_pill.setText(_progress_summary(route))
        hide_on = route.spoiler_mode == "hide"
        self.spoiler_button.setText("防剧透：开" if hide_on else "防剧透：关")
        self.spoiler_button.selected = hide_on
        self.spoiler_button.setEnabled(writable and not self._busy_write)
        self.spoiler_button.update()
        self.direction_button.setText("布局：横向" if self.direction == "LR" else "布局：纵向")
        self.recompile_button.setEnabled(writable and not self._busy_write)
        self.delete_button.setEnabled(writable and not self._busy_write)
        self.inspector.show_node(
            route,
            self.selected_node_id,
            self.revealed_nodes,
            writable=writable,
            busy=self._busy_write,
        )
        self.status_label.setText(route_status_text(route))

    def _find_next_match(self) -> None:
        if self.route is None:
            return
        q = self.search_edit.text().strip().casefold()
        if not q:
            return
        routes_by_id = {r.id: r for r in self.route.graph.routes}
        matches: list[str] = []
        for n in self.route.graph.nodes:
            title = _node_display_title(n, routes_by_id, self.route.spoiler_mode, self.revealed_nodes)
            hay = title.casefold()
            if not _is_node_masked(n, routes_by_id, self.route.spoiler_mode, self.revealed_nodes):
                hay += "\n" + n.note.casefold() + "\n" + (n.save_slot or "").casefold()
            if q in hay:
                matches.append(n.id)
        if not matches:
            self.status_label.setText(f"未找到包含「{self.search_edit.text().strip()}」的可见节点")
            return
        if self.selected_node_id in matches:
            idx = (matches.index(self.selected_node_id) + 1) % len(matches)
        else:
            idx = 0
        self.selected_node_id = matches[idx]
        self.canvas.update_state({"selectedId": self.selected_node_id})
        self._sync_controls()

    def _on_node_selected(self, node_id) -> None:
        self.selected_node_id = node_id if isinstance(node_id, str) and node_id else None
        active = self.selected_node_id is not None
        self.highlight_ancestors = active
        self.inspector.set_highlight_state(active)
        self._sync_controls()

    def _on_canvas_reveal(self, node_id: str) -> None:
        self.revealed_nodes.add(node_id)
        self._sync_controls()

    def _on_highlight_cleared(self) -> None:
        self.highlight_ancestors = False
        self.active_route_filter = None
        self.inspector.set_highlight_state(False)
        self._rebuild_route_pills()

    def reveal_selected_node(self) -> None:
        if not self.selected_node_id:
            return
        self.revealed_nodes.add(self.selected_node_id)
        self.canvas.update_state({"revealNode": self.selected_node_id})
        self._sync_controls()

    def _set_highlight_ancestors(self, active: bool) -> None:
        self.highlight_ancestors = bool(active)
        self.canvas.update_state({"highlightAncestors": self.highlight_ancestors, "selectedId": self.selected_node_id})

    def toggle_direction(self) -> None:
        self.direction = "TB" if self.direction == "LR" else "LR"
        self._render_full()

    def toggle_spoiler(self) -> None:
        route = self.route
        if route is None or not self._writable() or self._busy_write or getattr(self.owner, "busy", False):
            return
        lib = self.owner.lib
        wid = self.work_id
        new_mode = "show" if route.spoiler_mode == "hide" else "hide"
        self._busy_write = True
        self._sync_controls()

        def task(_cancel):
            routes.set_spoiler_mode(lib, wid, new_mode)
            return routes.get_route(lib, wid)

        def done(updated):
            self._busy_write = False
            if self._closed:
                return
            self.route = updated
            self._rebuild_route_pills()
            self._sync_controls()
            self.canvas.update_state({"spoilerMode": new_mode})
            if self._on_route_changed:
                self._on_route_changed(wid, updated)

        def failed(error):
            self._busy_write = False
            if not self._closed:
                self._sync_controls()
                self.status_label.setText(f"更新防剧透失败：{error}")

        _run_background_job(self.owner, "更新剧透设置", task, done, failed, writes_library=True)

    def toggle_node_progress(self, node_id: str | None = None) -> None:
        route = self.route
        nid = node_id or self.selected_node_id
        if route is None or not nid or not self._writable() or self._busy_write or getattr(self.owner, "busy", False):
            self.canvas.sync_progress(route.progress if route is not None else frozenset())
            return
        lib = self.owner.lib
        wid = self.work_id
        next_done = nid not in route.progress
        self._busy_write = True
        self._sync_controls()

        def task(_cancel):
            routes.set_node_progress(lib, wid, nid, next_done)
            return routes.get_route(lib, wid)

        def done(updated):
            self._busy_write = False
            if self._closed:
                return
            self.route = updated
            self._sync_controls()
            if updated is not None:
                self.canvas.update_state({"progress": sorted(updated.progress)})
            if self._on_route_changed:
                self._on_route_changed(wid, updated)

        def failed(error):
            self._busy_write = False
            if not self._closed:
                cur = self.route
                self.canvas.sync_progress(cur.progress if cur is not None else route.progress)
                self._sync_controls()
                self.status_label.setText(f"更新打卡失败：{error}")

        try:
            _run_background_job(self.owner, "更新路线打卡", task, done, failed, writes_library=True)
        except Exception as exc:
            failed(exc)

    def export_json(self, path: str | None = None) -> str | None:
        if self.route is None:
            return None
        target = path
        if not target:
            default_name = f"{self._resolve_work_title()}-route.json".replace("/", "_").replace("\\", "_")
            target, _ = QFileDialog.getSaveFileName(self, "导出路线图 JSON", default_name, "JSON (*.json)")
        if not target:
            return None
        Path(target).write_text(routes.export_route_json(self.route), encoding="utf-8")
        self.status_label.setText(f"已导出：{target}")
        return target

    def delete_route(self) -> None:
        if self.route is None or not self._writable() or self._busy_write or getattr(self.owner, "busy", False):
            return
        if QMessageBox.question(self, "删除路线图", "确定删除这部作品的路线图和已通打卡记录？（会先自动备份库）") != QMessageBox.StandardButton.Yes:
            return
        lib = self.owner.lib
        wid = self.work_id
        self._busy_write = True
        self._sync_controls()

        def task(_cancel):
            return routes.delete_route(lib, wid, backup=True)

        def done(_deleted):
            self._busy_write = False
            if self._on_route_changed:
                self._on_route_changed(wid, None)
            self.close()

        def failed(error):
            self._busy_write = False
            if not self._closed:
                self._sync_controls()
                self.status_label.setText(f"删除失败：{error}")

        _run_background_job(self.owner, "删除路线图", task, done, failed, writes_library=True)

    def reopen_fetch(self) -> None:
        if not self._writable():
            return

        def _saved_from_reopen(saved):
            if shiboken6.isValid(self) and not self._closed:
                self.apply_external_route(saved)
            if self._on_route_changed:
                self._on_route_changed(self.work_id, saved)

        dlg = RouteFetchDialog(
            self.owner,
            self.work_id,
            canvas_factory=self._canvas_factory,
            on_saved=_saved_from_reopen,
        )
        dlg.show()

    def done(self, result):
        if self._busy_write:
            return
        self._closed = True
        self.canvas.cleanup()
        super().done(result)

    def closeEvent(self, event):
        if self._busy_write:
            event.ignore()
        else:
            super().closeEvent(event)


class RouteFetchDialog(QDialog):
    """Fetch walkthrough from 2DFan / manual text / file / URL, compile via AI, preview & save."""

    def __init__(
        self,
        owner,
        work_id: int,
        *,
        fetcher=None,
        ai_config=None,
        ask_fn=None,
        transport=None,
        canvas_factory=None,
        on_saved=None,
    ):
        super().__init__(owner)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAcceptDrops(True)
        self.owner = owner
        self.work_id = work_id
        self.lib = owner.lib
        self.ai_config = ai_config if ai_config is not None else route_compile.load_ai_config()
        self._ai_warning = None if ai_config is not None else route_compile.ai_config_warning()
        self.ask_fn = ask_fn
        self.transport = transport
        self._canvas_factory = canvas_factory
        self._on_saved = on_saved

        self._closed = False
        self._writing = False
        self._compiling = False
        self._generation = 0
        self._request_serial = 0
        self._step = ""
        self._page_timers: list[QTimer] = []
        self._private_jobs: list[tuple[Job, _DialogDelivery]] = []
        self._choice_callback = None

        self.titles: list[str] = []
        self.source_kind = "text"
        self.source_label = ""
        self.source_url: str | None = None
        self._editor_source: tuple[str, str, str | None] = ("text", "", None)
        self._non_editor_compiled = False
        self._renpy_game_dir: str | None = None
        self._renpy_disabled_reason = "正在检查游戏目录…"
        self.compiled_graph: routes.RouteGraph | None = None
        self.compile_notes: list[str] = []
        self._guide_pages_accum: list[str] = []
        self._guide_pages_seen: set[str] = set()
        self._guide_title = ""

        self.setObjectName("routeFetchDialog")
        self.setWindowTitle("获取 / 编译剧情路线图")
        self.resize(920, 840)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        # Mode switch pills & direct importers
        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        self.mode_2dfan_btn = Button(owner, "从 2DFan 自动获取", lambda: self.set_mode(0))
        self.mode_2dfan_btn.setObjectName("routeMode2dfan")
        self.mode_2dfan_btn.choice = True
        self.mode_manual_btn = Button(owner, "粘贴文本 / 导入文件 / 网页链接", lambda: self.set_mode(1))
        self.mode_manual_btn.setObjectName("routeModeManual")
        self.mode_manual_btn.choice = True
        self.renpy_button = Button(owner, "从游戏脚本解析（Ren'Py）", self.parse_renpy_now)
        self.renpy_button.setObjectName("routeRenpyBtn")
        self.renpy_button.setEnabled(False)
        self.renpy_button.setToolTip(self._renpy_disabled_reason)
        self.import_json_button = Button(owner, "导入 JSON…", self.choose_json_file)
        self.import_json_button.setObjectName("routeImportJsonBtn")
        mode_row.addWidget(self.mode_2dfan_btn)
        mode_row.addWidget(self.mode_manual_btn)
        mode_row.addStretch(1)
        mode_row.addWidget(self.renpy_button)
        mode_row.addWidget(self.import_json_button)
        lay.addLayout(mode_row)

        self.mode_stack = QStackedWidget()
        # --- Page 0: 2DFan ---
        p2df = QWidget()
        p2l = QVBoxLayout(p2df)
        p2l.setContentsMargins(0, 0, 0, 0)
        p2l.setSpacing(8)
        search_bar = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("route2dfanQuery")
        self.search_edit.setPlaceholderText("2DFan 搜索关键词（默认使用作品名）")
        search_bar.addWidget(self.search_edit, 1)
        self.search_2dfan_btn = Button(owner, "搜索 2DFan 攻略", self.start_2dfan_search)
        self.search_2dfan_btn.setObjectName("route2dfanSearchBtn")
        search_bar.addWidget(self.search_2dfan_btn)
        p2l.addLayout(search_bar)

        self.choice_list = QListWidget()
        self.choice_list.setObjectName("route2dfanChoices")
        self.choice_list.setMaximumHeight(115)
        self.choice_list.hide()
        self.choice_list.itemDoubleClicked.connect(self._choose_online)
        p2l.addWidget(self.choice_list)

        self.choice_button = Button(owner, "选用选中的条目", self._choose_online)
        self.choice_button.setObjectName("route2dfanChooseBtn")
        self.choice_button.hide()
        p2l.addWidget(self.choice_button)

        self.browser_toggle = QToolButton()
        self.browser_toggle.setText("显示 2DFan 网页")
        self.browser_toggle.setCheckable(True)
        self.browser_toggle.toggled.connect(self._toggle_browser)
        p2l.addWidget(self.browser_toggle)

        self.browser_area = QWidget()
        self.browser_area.setObjectName("routeBrowserArea")
        QVBoxLayout(self.browser_area).setContentsMargins(0, 0, 0, 0)
        self.browser_area.hide()
        p2l.addWidget(self.browser_area)
        self.mode_stack.addWidget(p2df)

        # --- Page 1: Manual / File / URL ---
        pman = QWidget()
        pml = QVBoxLayout(pman)
        pml.setContentsMargins(0, 0, 0, 0)
        pml.setSpacing(8)
        url_row = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.setObjectName("routeUrlEdit")
        self.url_edit.setPlaceholderText("可选：输入攻略网页链接（https://...），显式点右侧抓取正文")
        url_row.addWidget(self.url_edit, 1)
        self.fetch_url_btn = Button(owner, "抓取网页正文", self.fetch_url)
        self.fetch_url_btn.setObjectName("routeFetchUrlBtn")
        url_row.addWidget(self.fetch_url_btn)
        self.import_file_btn = Button(owner, "导入本地文件…", self.choose_local_file)
        self.import_file_btn.setObjectName("routeImportFileBtn")
        url_row.addWidget(self.import_file_btn)
        pml.addLayout(url_row)
        self.mode_stack.addWidget(pman)
        lay.addWidget(self.mode_stack)

        # Shared walkthrough text editor
        lay.addWidget(QLabel("攻略原文（可直接编辑或拖入 .txt / .md / .html 文件）："))
        self.raw_edit = QPlainTextEdit()
        self.raw_edit.setObjectName("routeRawText")
        self.raw_edit.setPlaceholderText("在此粘贴攻略原文，或通过上方 2DFan / 链接 / 本地文件导入…")
        self.raw_edit.setMinimumHeight(175)
        self.raw_edit.textChanged.connect(self._on_raw_edited)
        lay.addWidget(self.raw_edit, 1)

        # Compile action & AI summary
        compile_row = QHBoxLayout()
        ai_info_col = QVBoxLayout()
        ai_info_col.setContentsMargins(0, 0, 0, 0)
        ai_info_col.setSpacing(2)
        ai_text = "AI 编译：" + route_compile.format_ai_summary(self.ai_config)
        if self._ai_warning:
            ai_text += f"（{self._ai_warning}）"
        self.ai_label = QLabel(ai_text)
        self.ai_label.setWordWrap(True)
        self.ai_label.setFont(font("body", 11.5))
        ai_info_col.addWidget(self.ai_label)
        self.ai_missing_label = QLabel()
        self.ai_missing_label.setObjectName("routeAiMissingHint")
        self.ai_missing_label.setWordWrap(True)
        self.ai_missing_label.setFont(font("body", 11.5))
        self.ai_missing_label.hide()
        ai_info_col.addWidget(self.ai_missing_label)
        compile_row.addLayout(ai_info_col, 1)
        self.local_compile_button = Button(owner, "本地规则编译", self.compile_local_now)
        self.local_compile_button.setObjectName("routeLocalCompileBtn")
        compile_row.addWidget(self.local_compile_button)
        self.compile_button = Button(owner, "AI 编译为路线图", self.compile_now, primary=True)
        self.compile_button.setObjectName("routeCompileBtn")
        compile_row.addWidget(self.compile_button)
        lay.addLayout(compile_row)

        # Preview area
        self.preview_summary = QLabel("尚未编译路线图")
        self.preview_summary.setObjectName("routePreviewSummary")
        self.preview_summary.setWordWrap(True)
        self.preview_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_summary.setFont(font("body", 12))
        lay.addWidget(self.preview_summary)

        self.preview_canvas = RouteCanvasWidget(owner, interactive_wheel=False, canvas_factory=canvas_factory)
        self.preview_canvas.setFixedHeight(210)
        self.preview_canvas.hide()
        lay.addWidget(self.preview_canvas)

        self.status = QLabel()
        self.status.setObjectName("routeFetchStatus")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.status)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.cancel_button = Button(owner, "取消", self.reject)
        bottom.addWidget(self.cancel_button)
        self.save_button = Button(owner, "保存到本地库", self.save_now, primary=True)
        self.save_button.setObjectName("routeSaveBtn")
        self.save_button.setEnabled(False)
        bottom.addWidget(self.save_button)
        lay.addLayout(bottom)

        self.fetcher = fetcher or WebFetcher(self)
        if isinstance(self.fetcher, WebFetcher):
            self.fetcher.failed.connect(self._fetch_failed)

        self.apply_theme()
        self.set_mode(1)
        self._load_initial_work_context()

    def apply_theme(self) -> None:
        t = self.owner.theme
        self.setStyleSheet(
            f"QDialog#routeFetchDialog {{ background:{t.roles['paper']}; color:{t.roles['ink']}; }}"
            f"QPlainTextEdit, QListWidget, QLineEdit {{ background:{t.roles['card']}; color:{t.roles['ink']}; "
            f"border:1px solid {t.roles['line']}; border-radius:8px; padding:6px; }}"
        )
        ai_color = t.roles["beni"] if self._ai_warning else t.roles["sub"]
        self.ai_label.setStyleSheet(f"color:{ai_color}; background:transparent")
        self.ai_missing_label.setStyleSheet(f"color:{t.roles['beni']}; background:transparent")
        self.preview_summary.setStyleSheet(f"color:{t.roles['ink']}; background:transparent")
        self.status.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")

    def _set_editor_source(self, kind: str, label: str, url: str | None) -> None:
        self.source_kind = kind
        self.source_label = label
        self.source_url = url
        self._editor_source = (kind, label, url)

    def _load_initial_work_context(self) -> None:
        page = getattr(self.owner, "library_page", None)
        if page is not None and self.work_id in getattr(page, "details", {}):
            detail = page.details[self.work_id]
            titles = [detail.title]
            titles.extend(page.titles.get(self.work_id, ()))
            self.titles = list(dict.fromkeys(t for t in titles if t))
            if self.titles:
                self.search_edit.setText(self.titles[0])
            existing = page.routes.get(self.work_id)
            if existing and existing.raw_text:
                self.raw_edit.setPlainText(existing.raw_text)
                self._set_editor_source(existing.source.kind, existing.source.label, existing.source.url)
            self._probe_environment(tuple(detail.copies))
            return

        self._probe_environment(None)
        if not self.lib:
            return
        lib = self.lib
        wid = self.work_id

        def read():
            with lib.connection() as c:
                row = c.execute("SELECT title FROM works WHERE id=?", (wid,)).fetchone()
                main_title = row[0] if row else ""
            extra = binding.list_titles(lib).get(wid, ())
            existing = routes.get_route(lib, wid)
            return main_title, extra, existing

        def loaded(res):
            main_title, extra, existing = res
            self.titles = list(dict.fromkeys(t for t in (main_title, *extra) if t))
            if self.titles and not self.search_edit.text().strip():
                self.search_edit.setText(self.titles[0])
            if existing and existing.raw_text and not self.raw_edit.toPlainText().strip():
                self.raw_edit.setPlainText(existing.raw_text)
                self._set_editor_source(existing.source.kind, existing.source.label, existing.source.url)

        self._job(read, loaded, "读取作品信息")

    def _probe_environment(self, cached_copies) -> None:
        lib = self.lib
        wid = self.work_id
        cfg = self.ai_config

        def probe():
            cmd0 = cfg.argv[0] if cfg and cfg.argv else ""
            ai_missing = cfg is None or bool(cmd0 and shutil.which(cmd0) is None)

            game_dir: str | None = None
            reason = "该作品没有文件夹副本"
            copy_path: str | None = None
            if lib is not None:
                try:
                    cid = launchopts.default_copy(lib, wid)
                    with lib.connection() as c:
                        row = c.execute("SELECT path FROM copies WHERE id=?", (cid,)).fetchone()
                        if row:
                            copy_path = row[0]
                except NotLaunchable as exc:
                    if exc.reason != "no_copy":
                        with lib.connection() as c:
                            row = c.execute(
                                "SELECT path FROM copies WHERE work_id=? AND kind='folder' ORDER BY id LIMIT 1",
                                (wid,),
                            ).fetchone()
                            if row:
                                copy_path = row[0]
                except KeyError:
                    copy_path = None
            elif cached_copies:
                folder_cp = next((c for c in cached_copies if c.kind == "folder"), None)
                if folder_cp is not None:
                    copy_path = folder_cp.path

            if copy_path:
                if not os.path.isdir(copy_path):
                    reason = f"默认副本目录不存在：{copy_path}"
                else:
                    cand = os.path.join(copy_path, "game")
                    if os.path.isdir(cand):
                        game_dir = cand
                        reason = "从默认副本的 game/ 目录静态解析 .rpy 脚本"
                    else:
                        reason = f"默认副本目录下未找到 game/ 子目录：{copy_path}"
            return cmd0, ai_missing, game_dir, reason

        def done(res):
            cmd0, ai_missing, game_dir, reason = res
            if ai_missing:
                self.ai_missing_label.setText(
                    f"找不到 AI 命令 {cmd0}，可以用本地规则编译" if cmd0
                    else "还没有配置 AI，可以用本地规则编译")
                self.ai_missing_label.show()
            else:
                self.ai_missing_label.hide()
            self._renpy_game_dir = game_dir
            self._renpy_disabled_reason = reason
            self.renpy_button.setToolTip(reason)
            self._sync_busy()

        delivery = _DialogDelivery(self, self._generation, done, lambda _err: None)
        job = Job(lambda _cancel: probe(), QApplication.instance())
        _RUNNING.add(job)
        entry = (job, delivery)
        self._private_jobs.append(entry)
        job.result.connect(delivery.result)
        job.failed.connect(delivery.failed)

        def finished():
            _RUNNING.discard(job)
            if entry in self._private_jobs:
                self._private_jobs.remove(entry)
            job.deleteLater()

        job.finished.connect(finished)
        job.start()

    def set_mode(self, index: int) -> None:
        self.mode_stack.setCurrentIndex(index)
        self.mode_2dfan_btn.selected = index == 0
        self.mode_manual_btn.selected = index == 1
        self.mode_2dfan_btn.update()
        self.mode_manual_btn.update()

    def _on_raw_edited(self) -> None:
        if self._non_editor_compiled:
            self._non_editor_compiled = False
            self._set_editor_source("text", "手动编辑", None)
        elif self.mode_stack.currentIndex() == 1 and self.source_kind == "2dfan":
            self._set_editor_source("text", "手动编辑", None)
        self.compiled_graph = None
        self.save_button.setEnabled(False)

    def _job(self, task, done, step: str) -> None:
        delivery = _DialogDelivery(self, self._generation, done, lambda error: self._job_failed(step, error))
        job = Job(lambda _cancel: task(), QApplication.instance())
        _RUNNING.add(job)
        entry = (job, delivery)
        self._private_jobs.append(entry)
        job.result.connect(delivery.result)
        job.failed.connect(delivery.failed)

        def finished():
            _RUNNING.discard(job)
            if entry in self._private_jobs:
                self._private_jobs.remove(entry)
            job.deleteLater()

        job.finished.connect(finished)
        job.start()

    def _job_failed(self, step: str, error) -> None:
        self._compiling = False
        self._writing = False
        self._sync_busy()
        if isinstance(error, routes.RouteValidationError) and error.errors:
            err_lines = "\n".join(f"• {e}" for e in error.errors[:10])
            if len(error.errors) > 10:
                err_lines += f"\n…另有 {len(error.errors) - 10} 项错误"
            self.preview_summary.setText(f"{step}未通过校验：\n{err_lines}")
        self.status.setText(f"{step}失败：{error}")

    def _sync_busy(self) -> None:
        busy = self._compiling or self._writing
        self.compile_button.setEnabled(not busy)
        self.local_compile_button.setEnabled(not busy)
        self.import_json_button.setEnabled(not busy)
        self.renpy_button.setEnabled((not busy) and bool(self._renpy_game_dir))
        self.fetch_url_btn.setEnabled(not busy)
        self.import_file_btn.setEnabled(not busy)
        self.search_2dfan_btn.setEnabled(not busy)
        writable = bool(self.lib and not self.lib.readonly)
        self.save_button.setEnabled(bool(self.compiled_graph is not None and writable and not busy))

    # ------------------------------------------------------------------ Files & Drag-Drop
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and not (self._compiling or self._writing):
            if any(u.isLocalFile() for u in event.mimeData().urls()):
                event.acceptProposedAction()

    def dropEvent(self, event):
        if self._compiling or self._writing:
            return
        for url in event.mimeData().urls():
            if url.isLocalFile():
                self.load_local_file(url.toLocalFile())
                event.acceptProposedAction()
                break

    def choose_local_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "导入攻略文本或网页文件",
            "",
            "攻略文件 (*.txt *.md *.html *.htm);;所有文件 (*.*)",
        )
        if path:
            self.load_local_file(path)

    def load_local_file(self, path: str) -> None:
        p = Path(path)
        if not p.is_file():
            self.status.setText("找不到选中的文件")
            return
        raw_bytes = p.read_bytes()
        if len(raw_bytes) > route_compile.MAX_FETCH_BYTES:
            self.status.setText("文件超过 2 MiB 上限")
            return
        text = route_compile.decode_walkthrough(raw_bytes)
        if p.suffix.lower() in (".html", ".htm"):
            text = route_compile.clean_walkthrough_html(text)
        self.set_mode(1)
        self.raw_edit.setPlainText(text)
        self._non_editor_compiled = False
        self._set_editor_source("file", p.name, None)
        self.status.setText(f"已导入本地文件：{p.name}（{len(text)} 字）")

    # ------------------------------------------------------------------ URL Fetch
    def fetch_url(self) -> None:
        url = self.url_edit.text().strip()
        if not url:
            self.status.setText("请先输入攻略网页链接")
            return
        self._compiling = True
        self._sync_busy()
        self.status.setText("正在抓取网页正文…")
        transport = self.transport

        def task():
            client = sites.SiteClient(transport if transport is not None else sites.default_transport())
            return route_compile.fetch_walkthrough_url(url, client=client)

        def done(res):
            self._compiling = False
            self._sync_busy()
            title, text = res
            self.raw_edit.setPlainText(text)
            self._non_editor_compiled = False
            self._set_editor_source("url", title, url)
            self.status.setText(f"已抓取网页：{title}（{len(text)} 字）")

        self._job(task, done, "抓取网页正文")

    # ------------------------------------------------------------------ 2DFan Flow
    def _toggle_browser(self, checked: bool) -> None:
        self.browser_area.setVisible(checked)
        self.browser_toggle.setText("收起 2DFan 网页" if checked else "显示 2DFan 网页")

    def reveal_browser(self) -> None:
        self.browser_toggle.setChecked(True)

    def _release_page_timer(self, timer: QTimer) -> None:
        if timer in self._page_timers:
            self._page_timers.remove(timer)
            timer.stop()
            timer.deleteLater()

    def _clear_page_timers(self) -> None:
        for timer in self._page_timers[:]:
            self._release_page_timer(timer)

    def _fetch_failed(self, error: str) -> None:
        self._request_serial += 1
        self._clear_page_timers()
        self.status.setText(self._step + "失败：" + str(error))

    def _request(self, url: str, step: str, done) -> None:
        self._clear_page_timers()
        generation = self._generation
        self._request_serial += 1
        serial = self._request_serial
        self._step = step
        self.status.setText(step + "…")
        started = time.monotonic()
        deadline = QTimer(self)
        deadline.setSingleShot(True)
        self._page_timers.append(deadline)

        def valid() -> bool:
            return not self._closed and generation == self._generation and serial == self._request_serial

        def timeout() -> None:
            self._release_page_timer(deadline)
            if valid():
                self._request_serial += 1
                if hasattr(self.fetcher, "cancel"):
                    self.fetcher.cancel()
                self.status.setText(step + "失败：加载超时（90 秒）")

        deadline.timeout.connect(timeout)
        deadline.start(90000)

        def receive(final_url: str, html: str) -> None:
            if not valid():
                return
            if twodfan.is_challenge(html):
                self.reveal_browser()
                self.status.setText("2DFan 要人机验证，请在下面的网页里点一下")
                if time.monotonic() - started < 90:
                    QTimer.singleShot(1500, self, retry)
                return
            self._release_page_timer(deadline)
            self._request_serial += 1
            try:
                done(final_url, html)
            except Exception as error:
                self.status.setText(step + "失败：" + str(error))

        def retry() -> None:
            if valid():
                try:
                    self.fetcher.load(url, receive)
                except Exception as error:
                    self._fetch_failed(error)

        retry()

    def _choices(self, choices, callback, button_text: str) -> None:
        self.choice_list.clear()
        for value, label in choices:
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, value)
            self.choice_list.addItem(item)
        self.choice_list.setCurrentRow(0)
        self.choice_list.show()
        self.choice_button.setText(button_text)
        self._choice_callback = callback
        self.choice_button.show()

    def _choose_online(self, *args) -> None:
        current = self.choice_list.currentItem()
        if current and self._choice_callback:
            value = current.data(Qt.ItemDataRole.UserRole)
            self.choice_list.hide()
            self.choice_button.hide()
            self._choice_callback(value)

    def start_2dfan_search(self) -> None:
        self.set_mode(0)
        self.choice_list.hide()
        self.choice_button.hide()
        typed = self.search_edit.text().strip()
        queries = list(dict.fromkeys([q for q in (typed, *self.titles) if q]))
        if not queries:
            self.status.setText("没有可搜索的作品标题")
            return
        self._search(queries, 0)

    def _search(self, queries: list[str], index: int) -> None:
        if index >= len(queries):
            self.status.setText("2DFan 上没搜到这部")
            return

        def searched(_url, html):
            subjects = twodfan.parse_search(html)
            if not subjects:
                self._search(queries, index + 1)
                return
            subject = twodfan.pick_subject(subjects, queries)
            if subject:
                self._load_subject_guides(subject)
            else:
                self.status.setText("请选择 2DFan 上的作品（标题 / 品牌 / 发售日）")
                self._choices(
                    [(s, f"{s.title} / {s.brand or '未知品牌'} / {s.release or '未知发售日'}") for s in subjects],
                    self._load_subject_guides,
                    "读取该作品攻略列表",
                )

        self._request(twodfan.search_url(queries[index]), "在 2DFan 搜索作品", searched)

    def _load_subject_guides(self, subject: twodfan.Subject) -> None:
        def listed(_url, html):
            guides = twodfan.parse_guides(html)
            if not guides:
                # Fallback: also inspect the main subject page once if /topics was empty.
                self._request(
                    twodfan.subject_url(subject.id),
                    "读取 2DFan 作品页",
                    lambda _u, sub_html: self._handle_guides_found(twodfan.parse_guides(sub_html)),
                )
                return
            self._handle_guides_found(guides)

        self._request(twodfan.subject_guides_url(subject.id), "读取 2DFan 攻略列表", listed)

    def _handle_guides_found(self, guides: list[twodfan.GuideItem]) -> None:
        if not guides:
            self.status.setText("2DFan 上没有找到该作品的攻略贴，可切换到手动粘贴/导入")
            return
        if len(guides) == 1:
            self._fetch_guide(guides[0])
        else:
            self.status.setText("请选择要抓取的攻略贴")
            self._choices(
                [(g, f"{('[' + g.kind + '] ') if g.kind else ''}{g.title}") for g in guides],
                self._fetch_guide,
                "抓取选中的攻略正文",
            )

    def _fetch_guide(self, guide: twodfan.GuideItem) -> None:
        self._guide_pages_accum = []
        self._guide_pages_seen = set()
        self._guide_title = guide.title
        url = guide.url or twodfan.topic_url(guide.id)
        self._fetch_guide_page(guide.id, url, 1)

    def _fetch_guide_page(self, topic_id: int, url: str, page_num: int) -> None:
        self._guide_pages_seen.add(url)

        def loaded(final_url: str, html: str) -> None:
            content = twodfan.parse_topic(html, topic_id=topic_id)
            if content.title and (not self._guide_title or self._guide_title.startswith("2DFan 主题")):
                self._guide_title = content.title
            if content.text:
                self._guide_pages_accum.append(content.text)

            nxt = content.next_page_url
            if not nxt:
                for cand in content.page_urls:
                    if cand not in self._guide_pages_seen:
                        nxt = cand
                        break
            if nxt and nxt not in self._guide_pages_seen and page_num < MAX_GUIDE_PAGES:
                self._fetch_guide_page(topic_id, nxt, page_num + 1)
                return

            full_text = "\n\n".join(self._guide_pages_accum).strip()
            if not full_text:
                self.status.setText("该 2DFan 攻略贴正文为空，请手动复制粘贴")
                return
            self.raw_edit.setPlainText(full_text)
            self._non_editor_compiled = False
            self._set_editor_source(
                "2dfan",
                self._guide_title or f"2DFan 主题 {topic_id}",
                final_url or twodfan.topic_url(topic_id),
            )
            self.status.setText(f"已抓取攻略：{self.source_label}（共 {page_num} 页，{len(full_text)} 字），可点击「AI 编译为路线图」")

        self._request(url, f"抓取攻略正文（第 {page_num} 页）", loaded)

    # ------------------------------------------------------------------ Compile & Save
    def compile_now(self) -> None:
        raw_text = self.raw_edit.toPlainText()
        if not raw_text.strip():
            self.status.setText("请先获取或粘贴攻略原文")
            return
        self._compiling = True
        self._sync_busy()
        self.status.setText("正在调用 AI 编译分支图并校验 DAG…")

        work_title = self.titles[0] if self.titles else f"作品 {self.work_id}"
        aliases = tuple(self.titles[1:])
        cfg = self.ai_config
        ask_fn = self.ask_fn

        def task():
            return route_compile.compile_walkthrough(
                work_title,
                raw_text,
                config=cfg,
                ask_fn=ask_fn,
                aliases=aliases,
            )

        def done(res):
            self._compiling = False
            graph, notes = res
            self._non_editor_compiled = False
            self.source_kind, self.source_label, self.source_url = self._editor_source
            self.compiled_graph = graph
            self.compile_notes = notes
            self._sync_busy()
            self._show_compiled_preview(graph, notes)

        self._job(task, done, "AI 编译")

    def compile_local_now(self) -> None:
        raw_text = self.raw_edit.toPlainText()
        if not raw_text.strip():
            self.status.setText("请先获取或粘贴攻略原文")
            return
        self._compiling = True
        self._sync_busy()
        self.status.setText("正在按本地规则编译攻略…")
        work_title = self.titles[0] if self.titles else f"作品 {self.work_id}"

        def task():
            return route_compile.compile_walkthrough_local(work_title, raw_text)

        def done(res):
            self._compiling = False
            graph, notes = res
            self._non_editor_compiled = False
            self.source_kind = "text"
            self.source_label = "本地规则编译"
            self.source_url = None
            self.compiled_graph = graph
            self.compile_notes = notes
            self._sync_busy()
            self._show_compiled_preview(graph, notes)

        self._job(task, done, "本地规则编译")

    def parse_renpy_now(self) -> None:
        game_dir = self._renpy_game_dir
        if not game_dir:
            self.status.setText(self._renpy_disabled_reason or "未找到 Ren'Py 的 game/ 目录")
            return
        self._compiling = True
        self._sync_busy()
        self.status.setText("正在静态解析 Ren'Py 脚本（.rpy）…")

        def task():
            rpy_files, _ = route_renpy.list_renpy_files(game_dir)
            graph, notes = route_renpy.parse_renpy_dir(game_dir)
            return graph, notes, len(rpy_files)

        def done(res):
            self._compiling = False
            graph, notes, file_count = res
            self._non_editor_compiled = True
            self.source_kind = "file"
            self.source_label = f"Ren'Py 脚本：{file_count} 个文件"
            self.source_url = None
            self.compiled_graph = graph
            self.compile_notes = notes
            self._sync_busy()
            self._show_compiled_preview(graph, notes)

        self._job(task, done, "Ren'Py 脚本解析")

    def choose_json_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "导入路线图 JSON",
            "",
            "JSON 文件 (*.json);;所有文件 (*.*)",
        )
        if path:
            self.import_json_file(path)

    def import_json_file(self, path: str) -> None:
        self._compiling = True
        self._sync_busy()
        self.status.setText("正在读取并校验路线图 JSON…")

        def task():
            p = Path(path)
            if not p.is_file():
                raise routes.RouteError("找不到选中的 JSON 文件")
            raw_bytes = p.read_bytes()
            if len(raw_bytes) > route_compile.MAX_FETCH_BYTES:
                raise routes.RouteError("JSON 文件超过 2 MiB 上限")
            try:
                data = json.loads(raw_bytes.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise routes.RouteError(f"JSON 格式无效：{exc}") from exc
            if isinstance(data, dict) and isinstance(data.get("graph"), dict) and "nodes" not in data:
                data = data["graph"]
            graph = routes.validate_route_graph(data)
            return graph, p.name

        def done(res):
            self._compiling = False
            graph, filename = res
            self._non_editor_compiled = True
            self.source_kind = "file"
            self.source_label = filename
            self.source_url = None
            self.compiled_graph = graph
            self.compile_notes = [f"已导入 JSON：{filename}"]
            self._sync_busy()
            self._show_compiled_preview(graph, self.compile_notes)

        self._job(task, done, "导入 JSON")

    def _show_compiled_preview(self, graph: routes.RouteGraph, notes: list[str]) -> None:
        endings = sum(1 for n in graph.nodes if n.kind == "ending")
        saves_count = sum(1 for n in graph.nodes if n.kind == "save")
        msg = f"编译通过（DAG 校验无环）：{len(graph.routes)} 条路线 · {len(graph.nodes)} 个节点 · {len(graph.edges)} 条分支 · {endings} 个结局 · {saves_count} 个存档点"
        all_notes = [*notes, *graph.warnings]
        if all_notes:
            msg += "\n提示：" + "；".join(dict.fromkeys(all_notes))
        self.preview_summary.setText(msg)

        preview_route = routes.WorkRoute(
            work_id=self.work_id,
            graph=graph,
            source=routes.RouteSource(kind=self.source_kind, label=self.source_label, url=self.source_url),
            raw_text=None,
            spoiler_mode=routes.DEFAULT_SPOILER_MODE,
            updated_at="",
            progress=frozenset(),
        )
        self.preview_canvas.show()
        self.preview_canvas.set_route(preview_route, direction="LR")
        self.status.setText("预览已就绪，点击「保存到本地库」即可离线持久化")

    def save_now(self) -> None:
        if self.compiled_graph is None or not self.lib or self.lib.readonly or self._writing:
            return
        if getattr(self.owner, "busy", False):
            self.status.setText("正在执行其他任务，请稍后再试")
            return
        self._writing = True
        self._sync_busy()
        self.status.setText("正在保存路线图到本地库…")
        lib = self.lib
        wid = self.work_id
        graph = self.compiled_graph
        skind = self.source_kind if self.source_kind in routes.SOURCE_KINDS else "text"
        slabel = self.source_label
        surl = self.source_url
        raw = self.raw_edit.toPlainText()
        generation = self._generation
        owner = self.owner
        on_saved = self._on_saved

        def task(_cancel=None):
            return routes.save_route(
                lib,
                wid,
                graph,
                source_kind=skind,
                source_label=slabel,
                source_url=surl,
                raw_text=raw,
                backup_on_overwrite=True,
            )

        def _owner_alive() -> bool:
            return (not isinstance(owner, QObject) or shiboken6.isValid(owner)) and not getattr(owner, "closing", False)

        def done(saved):
            if _owner_alive():
                if getattr(saved, "dropped_progress", 0) > 0:
                    msg = f"有 {saved.dropped_progress} 个打卡因节点变化被清除"
                    st = getattr(owner, "status", None)
                    if st is not None and hasattr(st, "notice"):
                        st.notice(msg, "info")
                if on_saved:
                    on_saved(saved)
            if shiboken6.isValid(self) and not self._closed and self._generation == generation:
                self._writing = False
                self._sync_busy()
                self.accept()

        def failed(error):
            if shiboken6.isValid(self) and not self._closed and self._generation == generation:
                self._job_failed("保存路线图", error)
            elif _owner_alive():
                st = getattr(owner, "status", None)
                if st is not None and hasattr(st, "notice"):
                    st.notice(f"保存路线图失败：{error}", "error")

        if hasattr(owner, "run_job"):
            try:
                owner.run_job(
                    "保存路线图",
                    task,
                    done,
                    failed,
                    cancellable=False,
                    writes_library=True,
                )
            except Exception as exc:
                failed(exc)
        else:
            _run_background_job(owner, "保存路线图", task, done, failed, writes_library=True)

    def done(self, result):
        self._closed = True
        self._generation += 1
        self._request_serial += 1
        self._clear_page_timers()
        for job, delivery in self._private_jobs[:]:
            for sig, slot in ((job.result, delivery.result), (job.failed, delivery.failed)):
                try:
                    sig.disconnect(slot)
                except RuntimeError:
                    pass
        self._private_jobs.clear()
        if hasattr(self.fetcher, "cancel"):
            self.fetcher.cancel()
        self.preview_canvas.cleanup()
        super().done(result)

    def closeEvent(self, event):
        super().closeEvent(event)
