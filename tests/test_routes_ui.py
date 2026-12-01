"""UI tests for DetailRouteSection, RouteViewerDialog, and RouteFetchDialog."""
from __future__ import annotations

import json
from pathlib import Path
import time
import uuid

import pytest
import shiboken6
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QLabel, QMessageBox, QWidget

from galpanel2.core import routes, sites, store, twodfan
from galpanel2.ui import route_widgets as RW
from galpanel2.ui.theme import NIGHT
from test_ui import app, library, wait, window  # noqa: F401

FIX = Path(__file__).parent / "fixtures" / "routes"
SAVES_FIX = Path(__file__).parent / "fixtures" / "saves"


def _fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def _sample_graph_dict() -> dict:
    return {
        "schema_version": 1,
        "recommended_order": ["common", "koharu", "true_r"],
        "routes": [
            {"id": "common", "name": "共通线", "color_token": "sub", "is_spoiler": False},
            {"id": "koharu", "name": "小春线", "color_token": "wakaba", "is_spoiler": False},
            {
                "id": "true_r",
                "name": "黎明线",
                "spoiler_name": "隐藏路线",
                "color_token": "kin",
                "is_spoiler": True,
            },
        ],
        "nodes": [
            {"id": "n_start", "kind": "start", "title": "序章", "route_id": "common"},
            {"id": "n_save1", "kind": "save", "title": "SAVE 01", "route_id": "common", "save_slot": "SAVE 01"},
            {"id": "n_end_k", "kind": "ending", "title": "小春 Good End", "route_id": "koharu", "ending_type": "good"},
            {
                "id": "n_end_t",
                "kind": "ending",
                "title": "True End：黎明之后",
                "route_id": "true_r",
                "ending_type": "true",
                "spoiler": True,
                "spoiler_title": "隐藏结局",
            },
        ],
        "edges": [
            {"id": "e1", "source": "n_start", "target": "n_save1", "kind": "auto", "label": "推进"},
            {"id": "e2", "source": "n_save1", "target": "n_end_k", "kind": "choice", "label": "去社团"},
            {"id": "e3", "source": "n_save1", "target": "n_end_t", "kind": "load_save", "label": "去旧校舍", "spoiler": True},
        ],
    }


class FakeCanvasAdapter:
    def __init__(self, parent=None):
        self._widget = QLabel(parent)
        self.html_history: list[str] = []
        self.patches: list[dict] = []

    def widget(self):
        return self._widget

    def set_html(self, html: str) -> None:
        self.html_history.append(html)
        self._widget.setText(f"fake-canvas:{len(html)}")

    def update_state(self, patch: dict) -> None:
        self.patches.append(patch)

    def run_js(self, script: str) -> None:
        pass


class FakeFetcher:
    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.urls: list[str] = []

    def load(self, url: str, callback) -> None:
        self.urls.append(url)
        QTimer.singleShot(0, lambda: callback(url, self.pages.get(url, "<html></html>")))


def spin(app, condition, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(0.01)
    assert condition(), "condition did not become true before timeout"


def test_detail_route_section_empty_populated_spoiler_and_progress(window, library, app):
    lib_path, _, _ = library
    adapters: list[FakeCanvasAdapter] = []

    def make_adapter(parent):
        ad = FakeCanvasAdapter(parent)
        adapters.append(ad)
        return ad

    # Replace detail's route_section canvas factory cleanly for offscreen testing
    detail = window.library_page.detail
    detail.route_section.set_canvas_factory(make_adapter)

    window.open_library_path(str(lib_path))
    wait(app, window)

    wid = window.library_page.works[0].id
    window.library_page.open_detail(wid)
    app.processEvents()

    sec = detail.route_section
    assert sec.isVisible()
    assert sec.empty_bar.isVisible()
    assert not sec.graph_holder.isVisible()
    assert not sec.canvas.has_web_view()  # zero WebEngine initialization when empty
    assert adapters == []

    # Save a route in DB via window.lib and reload library projection
    routes.save_route(window.lib, wid, _sample_graph_dict(), source_kind="text", source_label="测试攻略")
    window.reload_library(wid)
    wait(app, window)

    assert not sec.empty_bar.isVisible()
    assert sec.graph_holder.isVisible()
    assert len(adapters) == 1
    assert sec.progress_pill.text() == "已通 0/2 结局"
    assert sec.spoiler_button.text() == "防剧透：开"
    assert "隐藏路线" in sec.order_label.text()
    assert "黎明线" not in sec.order_label.text()

    # Select a spoiler node -> masked in inspector, reveal locally
    sec.canvas.simulate_js_event({"type": "select", "nodeId": "n_end_t"})
    app.processEvents()
    assert "隐藏结局" in sec.inspector.info_label.text()
    assert "黎明之后" not in sec.inspector.info_label.text()
    assert sec.inspector.reveal_button.isVisible()

    sec.inspector.reveal_button.click()
    app.processEvents()
    assert "True End：黎明之后" in sec.inspector.info_label.text()
    assert not sec.inspector.reveal_button.isVisible()

    # Toggle progress via inspector -> persists in DB through background job
    sec.inspector.progress_button.click()
    wait(app, window)
    assert sec.progress_pill.text() == "已通 1/2 结局"
    assert routes.get_route(window.lib, wid).progress == frozenset({"n_end_t"})

    # Toggle global spoiler OFF -> persists and reveals recommended route name
    sec.spoiler_button.click()
    wait(app, window)
    assert sec.spoiler_button.text() == "防剧透：关"
    assert "黎明线" in sec.order_label.text()
    assert routes.get_route(window.lib, wid).spoiler_mode == "show"


def test_detail_route_section_readonly_disables_mutations(window, library, app):
    lib_path, _, _ = library
    with store.open_library(str(lib_path)) as lib:
        with lib.connection() as c:
            wid = c.execute("SELECT id FROM works ORDER BY id LIMIT 1").fetchone()[0]
        routes.save_route(lib, wid, _sample_graph_dict(), source_kind="manual", source_label="只读测试")

    ro_lib = store.open_library(str(lib_path), readonly=True)
    try:
        window.library_page.detail.route_section.set_canvas_factory(FakeCanvasAdapter)
        window.open_library_path(str(lib_path))
        wait(app, window)
        # Swap window.lib to readonly to simulate --screenshot / read-only mode
        orig_lib = window.lib
        window.lib = ro_lib
        window.library_page.open_detail(wid)
        app.processEvents()

        sec = window.library_page.detail.route_section
        assert not sec.fetch_button.isEnabled()
        assert not sec.spoiler_button.isEnabled()
        sec.canvas.simulate_js_event({"type": "select", "nodeId": "n_end_k"})
        app.processEvents()
        assert not sec.inspector.progress_button.isEnabled()
        window.lib = orig_lib
    finally:
        ro_lib.close()


def test_route_fetch_dialog_2dfan_manual_file_and_url_save(app, tmp_path, monkeypatch):
    lib_path = tmp_path / "fetch.galdb"
    with store.create_library(str(lib_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(1,?,?,?,?)",
                (str(uuid.uuid4()), "星辰恋曲", "2026-01-01", "2026-01-01"),
            )

        owner = QWidget()
        owner.lib = lib
        owner.theme = NIGHT

        search_html = (
            '<html><body><div class="subject-card">'
            '<h3 class="subject-card-title"><a href="/subjects/555">星辰恋曲</a></h3>'
            "</div></body></html>"
        )
        pages = {
            twodfan.search_url("星辰恋曲"): search_html,
            twodfan.subject_guides_url(555): _fx("2dfan_subject_topics.html"),
            twodfan.topic_url(90123): _fx("2dfan_topic_guide_p1.html"),
            "https://2dfan.com/topics/90123?page=2": _fx("2dfan_topic_guide_p2.html"),
        }
        fetcher = FakeFetcher(pages)
        saved_items: list[routes.WorkRoute] = []
        prompts_seen: list[str] = []

        def fake_ask(_cfg, prompt: str, *, log_path=None):
            prompts_seen.append(prompt)
            return _sample_graph_dict()

        dlg = RW.RouteFetchDialog(
            owner,
            1,
            fetcher=fetcher,
            ask_fn=fake_ask,
            canvas_factory=FakeCanvasAdapter,
            on_saved=saved_items.append,
        )
        dlg.show()
        spin(app, lambda: bool(dlg.titles))

        # 1) 2DFan multi-page fetch flow
        dlg.start_2dfan_search()
        spin(app, lambda: dlg.choice_list.isVisible())
        assert dlg.choice_list.count() == 2
        dlg.choice_list.setCurrentRow(0)  # 攻略贴 90123
        dlg.choice_button.click()
        spin(app, lambda: "共 2 页" in dlg.status.text())
        assert "SAVE 01" in dlg.raw_edit.toPlainText()
        assert "黎明之后" in dlg.raw_edit.toPlainText()
        assert dlg.source_kind == "2dfan"

        # 2) Compile & Save
        dlg.compile_button.click()
        spin(app, lambda: dlg.save_button.isEnabled())
        assert len(prompts_seen) == 1 and "星辰恋曲" in prompts_seen[0]
        assert "编译通过" in dlg.preview_summary.text()

        dlg.save_button.click()
        spin(app, lambda: not shiboken6.isValid(dlg) or dlg._closed)
        spin(app, lambda: not RW._RUNNING)
        assert len(saved_items) == 1
        assert routes.get_route(lib, 1) is not None
        assert routes.get_route(lib, 1).source.kind == "2dfan"

        # 3) Local file import & URL fetch via FileTransport
        rules_path = tmp_path / "rules.json"
        rules_path.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "method": "GET",
                            "url_prefix": "https://guide.example.test/p",
                            "body_file": str(FIX / "sample_walkthrough.html"),
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        dlg2 = RW.RouteFetchDialog(
            owner,
            1,
            fetcher=FakeFetcher({}),
            ask_fn=fake_ask,
            transport=sites.FileTransport(str(rules_path)),
            canvas_factory=FakeCanvasAdapter,
        )
        dlg2.show()
        spin(app, lambda: bool(dlg2.raw_edit.toPlainText()))  # prefilled from existing raw_text

        dlg2.load_local_file(str(FIX / "sample_walkthrough.txt"))
        assert dlg2.source_kind == "file" and "小春 Good End" in dlg2.raw_edit.toPlainText()

        dlg2.url_edit.setText("https://guide.example.test/p")
        dlg2.fetch_url_btn.click()
        spin(app, lambda: dlg2.source_kind == "url" and "北风之诗" in dlg2.raw_edit.toPlainText())

        dlg2.close()
        spin(app, lambda: not RW._RUNNING)
        owner.close()
        owner.deleteLater()
        app.processEvents()


def test_route_fetch_dialog_cloudflare_reveals_browser(app, tmp_path):
    lib_path = tmp_path / "cf.galdb"
    with store.create_library(str(lib_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(1,?,?,?,?)",
                (str(uuid.uuid4()), "星辰恋曲", "2026-01-01", "2026-01-01"),
            )
        owner = QWidget()
        owner.lib = lib
        owner.theme = NIGHT
        cf_html = (SAVES_FIX / "2dfan_cloudflare.html").read_text(encoding="utf-8")
        dlg = RW.RouteFetchDialog(
            owner,
            1,
            fetcher=FakeFetcher({twodfan.search_url("星辰恋曲"): cf_html}),
            canvas_factory=FakeCanvasAdapter,
        )
        dlg.show()
        spin(app, lambda: bool(dlg.titles))
        dlg.start_2dfan_search()
        spin(app, lambda: "人机验证" in dlg.status.text())
        assert dlg.browser_area.isVisible() and dlg.browser_toggle.isChecked()
        dlg.close()
        spin(app, lambda: not RW._RUNNING)
        owner.close()
        owner.deleteLater()
        app.processEvents()


def test_route_viewer_dialog_export_search_and_delete(window, library, app, tmp_path, monkeypatch):
    lib_path, _, _ = library
    sec = window.library_page.detail.route_section
    sec.set_canvas_factory(FakeCanvasAdapter)
    window.open_library_path(str(lib_path))
    wait(app, window)
    wid = window.library_page.works[0].id
    routes.save_route(window.lib, wid, _sample_graph_dict(), source_kind="manual", source_label="查看器测试")
    window.reload_library(wid)
    wait(app, window)

    window.library_page.open_detail(wid)
    app.processEvents()

    sec.open_viewer()
    viewer = sec._viewer
    assert viewer is not None and viewer.isVisible()

    # Search selects matching node
    viewer.search_edit.setText("小春")
    viewer.search_edit.returnPressed.emit()
    app.processEvents()
    assert viewer.selected_node_id == "n_end_k"

    # Export JSON
    out_file = tmp_path / "exported.json"
    exported_path = viewer.export_json(str(out_file))
    assert exported_path == str(out_file)
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["work_id"] == wid and len(data["graph"]["nodes"]) == 4

    # Delete route with confirmation
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    viewer.delete_button.click()
    wait(app, window)
    spin(app, lambda: not shiboken6.isValid(viewer) or viewer._closed)
    assert routes.get_route(window.lib, wid) is None
    assert sec.empty_bar.isVisible()
