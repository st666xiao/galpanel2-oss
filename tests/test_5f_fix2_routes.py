"""Route core regression tests for gal-5f-fix-2 (T6)."""
from __future__ import annotations

import copy
import json
import uuid

import pytest

from galpanel2.core import route_compile, route_html, routes, store


BASE_GRAPH = {
    "schema_version": 1,
    "recommended_order": ["r1"],
    "recommended_order_note": "",
    "routes": [
        {"id": "r1", "name": "共通线", "spoiler_name": None, "color_token": "sub", "is_spoiler": False, "unlock_hint": ""}
    ],
    "nodes": [
        {"id": "s", "kind": "start", "title": "开始", "route_id": "r1"},
        {"id": "n2", "kind": "chapter", "title": "第二章", "route_id": "r1"},
        {"id": "d1", "kind": "choice", "title": "重复选项", "route_id": "r1"},
        {"id": "d2", "kind": "choice", "title": "重复选项", "route_id": "r1"},
        {"id": "e1", "kind": "ending", "title": "黎明结局", "route_id": "r1", "ending_type": "true"},
    ],
    "edges": [
        {"id": "x1", "source": "s", "target": "n2", "kind": "auto"},
        {"id": "x2", "source": "n2", "target": "d1", "kind": "choice"},
        {"id": "x3", "source": "n2", "target": "d2", "kind": "choice"},
        {"id": "x4", "source": "d1", "target": "e1", "kind": "auto"},
    ],
    "warnings": [],
}


def test_recompile_remaps_progress_by_title(tmp_path):
    db = tmp_path / "routes.galdb"
    with store.create_library(str(db)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                "VALUES(1, ?, '作品1', '', '', 0, '2024-01-01', '2024-01-01')",
                (str(uuid.uuid4()),),
            )
        routes.save_route(lib, 1, BASE_GRAPH, source_kind="manual")
        routes.set_node_progress(lib, 1, "n2", True)
        routes.set_node_progress(lib, 1, "d1", True)
        routes.set_node_progress(lib, 1, "e1", True)

        g2 = copy.deepcopy(BASE_GRAPH)
        g2["nodes"] = [
            {"id": "s", "kind": "start", "title": "开始", "route_id": "r1"},
            {"id": "chap-2", "kind": "chapter", "title": "  第二章 ", "route_id": "r1"},
            {"id": "dup-a", "kind": "choice", "title": "重复选项", "route_id": "r1"},
            {"id": "dup-b", "kind": "choice", "title": "重复选项", "route_id": "r1"},
        ]
        g2["edges"] = [
            {"id": "x1", "source": "s", "target": "chap-2", "kind": "auto"},
            {"id": "x2", "source": "chap-2", "target": "dup-a", "kind": "choice"},
            {"id": "x3", "source": "chap-2", "target": "dup-b", "kind": "choice"},
        ]

        saved = routes.save_route(lib, 1, g2, source_kind="manual")
        assert saved.progress == frozenset({"chap-2"})
        assert saved.dropped_progress == 2
        assert routes.get_route(lib, 1).progress == frozenset({"chap-2"})


def test_html_load_mode_threshold():
    assert route_html.html_load_mode("<html></html>") == "inline"
    assert route_html.html_load_mode("x" * 1_500_000) == "inline"
    assert route_html.html_load_mode("x" * 1_500_001) == "file"
    assert route_html.html_load_mode("字" * 500_000) == "inline"
    assert route_html.html_load_mode("字" * 500_001) == "file"


def test_bad_ai_config_falls_back(tmp_path, monkeypatch):
    for name in ("BASE_URL", "MODEL", "API_KEY"):
        monkeypatch.delenv(f"GALPANEL2_AI_{name}", raising=False)
    assert route_compile.ai_config_warning(tmp_path) is None
    default_cfg = route_compile.load_ai_config(tmp_path)
    assert default_cfg is None
    monkeypatch.setattr(route_compile.sites, "settings_dir", lambda: tmp_path)
    assert route_compile.format_ai_summary(default_cfg) == "未配置"
    with pytest.raises(routes.RouteError, match="未配置 AI"):
        route_compile.compile_walkthrough("测试", "第一章 选择左边 进入结局一 读档重来")

    (tmp_path / "ai_config.json").write_text("{broken json", encoding="utf-8")
    cfg_bad_json = route_compile.load_ai_config(tmp_path)
    assert cfg_bad_json is None
    assert route_compile.ai_config_warning(tmp_path)

    (tmp_path / "ai_config.json").write_text(json.dumps({"argv": 5}), encoding="utf-8")
    cfg_bad_schema = route_compile.load_ai_config(tmp_path)
    assert cfg_bad_schema is None
    assert route_compile.ai_config_warning(tmp_path)

    (tmp_path / "ai_config.json").write_text(
        json.dumps({"argv": ["echo", "{prompt}"], "mode": "file", "timeout": 30}),
        encoding="utf-8",
    )
    cfg_ok = route_compile.load_ai_config(tmp_path)
    assert cfg_ok.argv == ["echo", "{prompt}"]
    assert route_compile.ai_config_warning(tmp_path) is None
