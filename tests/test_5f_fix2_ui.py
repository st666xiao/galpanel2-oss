"""UI regression tests for gal-5f-fix-2 (T6 rollback & T7 single-focus meta filter)."""
from __future__ import annotations

import uuid

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from galpanel2.core import meta, routes, shelf, store
from galpanel2.ui.library import TagChip
from galpanel2.ui.route_widgets import RouteViewerDialog
from test_routes_ui import FakeCanvasAdapter, _sample_graph_dict
from test_ui import app, wait, window  # noqa: F401


def _make_ui_lib(tmp_path):
    db_path = tmp_path / "ui_fix2.galdb"
    with store.create_library(str(db_path)) as lib:
        gid = next(g.id for g in meta.list_tag_groups(lib) if g.name == "其他")
        with lib.transaction() as c:
            for wid, title in ((1, "Alpha One"), (2, "Beta Two"), (3, "Gamma Three")):
                c.execute(
                    "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                    "VALUES(?, ?, ?, '', '', 0, '2024-01-01', '2024-01-01')",
                    (wid, str(uuid.uuid4()), title),
                )
        tag_a = meta.create_tag(lib, "TagA", gid)
        tag_b = meta.create_tag(lib, "TagB", gid)
        meta.set_work_meta(lib, 1, 1, [], [tag_a, tag_b])
        meta.set_work_meta(lib, 2, 1, [], [tag_a])
        meta.set_work_meta(lib, 3, 1, [], [tag_b])
        shelf.set_category(lib, 1, "日系")
        shelf.set_category(lib, 2, "同人")
        shelf.set_category(lib, 3, "欧美")
        routes.save_route(lib, 1, _sample_graph_dict(), source_kind="manual", source_label="测试")
        routes.set_node_progress(lib, 1, "n_end_k", True)
    return db_path, tag_a, tag_b


def test_route_progress_rollback_when_readonly(window, app, tmp_path, monkeypatch):
    db_path, _, _ = _make_ui_lib(tmp_path)
    sec = window.library_page.detail.route_section
    sec.set_canvas_factory(FakeCanvasAdapter)
    window.open_library_path(str(db_path))
    wait(app, window)

    orig_lib = window.lib
    ro_lib = store.open_library(str(db_path), readonly=True)
    try:
        window.lib = ro_lib
        window.library_page.open_detail(1)
        app.processEvents()

        calls = []
        monkeypatch.setattr(sec.canvas, "sync_progress", lambda p: calls.append(p))
        sec.canvas.simulate_js_event({"type": "toggle_progress", "nodeId": "n_end_t"})
        app.processEvents()
        assert calls == [frozenset({"n_end_k"})]

        viewer = RouteViewerDialog(window, 1, sec.route, canvas_factory=FakeCanvasAdapter)
        viewer_calls = []
        monkeypatch.setattr(viewer.canvas, "sync_progress", lambda p: viewer_calls.append(p))
        viewer.canvas.simulate_js_event({"type": "toggle_progress", "nodeId": "n_end_t"})
        app.processEvents()
        assert viewer_calls == [frozenset({"n_end_k"})]
        viewer.close()
        app.processEvents()
    finally:
        window.lib = orig_lib
        ro_lib.close()


def test_detail_tag_click_filters_single_tag(window, app, tmp_path, monkeypatch):
    db_path, tag_a, tag_b = _make_ui_lib(tmp_path)
    window.open_library_path(str(db_path))
    wait(app, window)
    page = window.library_page

    page.search.setText("Alpha")
    page.set_category_filter("日系")
    page.set_meta_state("tag", tag_a, "in")
    app.processEvents()

    page.open_detail(1)
    app.processEvents()
    assert page.detail_open()

    orig_apply = page.apply_filter
    apply_calls = []

    def counted_apply(*args, **kwargs):
        apply_calls.append(1)
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr(page, "apply_filter", counted_apply)

    chip_b = next(c for c in page.detail.facts.findChildren(TagChip) if c.text() == "TagB")
    QTest.mouseClick(chip_b, Qt.MouseButton.LeftButton)
    app.processEvents()

    assert len(apply_calls) == 1
    assert not page.detail_open()
    assert page.search.text() == ""
    assert page.category_name == "全部"
    assert page.status_name == "全部"
    assert page.filter_name == "全部"
    assert page.location_name == "全部"
    assert page.meta_filter.tags_in == frozenset({tag_b})
    assert not page.meta_filter.tags_out
    assert not page.meta_filter.brands_in
    assert not page.meta_filter.brands_out
    assert sorted(page.visible_work_ids()) == [1, 3]
