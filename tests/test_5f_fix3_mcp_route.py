"""Tests for T3: MCP get_work_route / propose_route and ProposalsDialog preview."""
from __future__ import annotations

import json
import time
import uuid

import pytest
from PySide6.QtWidgets import QLabel

from galpanel2.core import ai_log, proposals, repository, routes, store
from galpanel2.core.domain import WriteConflict
from galpanel2.mcp_live import handlers, schemas
from galpanel2.ui.proposals_dialog import ProposalsDialog
from test_ui import app, wait, window  # noqa: F401


SAMPLE_GRAPH = {
    "schema_version": 1,
    "recommended_order": ["r1"],
    "recommended_order_note": "",
    "routes": [{"id": "r1", "name": "主线", "color_token": "wakaba"}],
    "nodes": [
        {"id": "s", "kind": "start", "title": "开始"},
        {"id": "c1", "kind": "choice", "title": "分支"},
        {"id": "e1", "kind": "ending", "title": "真结局", "ending_type": "true", "route_id": "r1"},
        {"id": "e2", "kind": "ending", "title": "坏结局", "ending_type": "bad"},
    ],
    "edges": [
        {"id": "ed1", "source": "s", "target": "c1", "kind": "auto"},
        {"id": "ed2", "source": "c1", "target": "e1", "kind": "choice", "label": "选真"},
        {"id": "ed3", "source": "c1", "target": "e2", "kind": "choice", "label": "选坏"},
    ],
}


def _make_lib(tmp_path):
    db_path = tmp_path / "mcp_route.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at) "
                "VALUES(1,?,'作品一','','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )
    return db_path


def _parse_mcp(res):
    assert not res.get("isError"), f"unexpected MCP error: {res}"
    return json.loads(res["content"][0]["text"])


def test_mcp_get_and_propose_route_lifecycle(tmp_path):
    db_path = _make_lib(tmp_path)
    be = handlers.GalPanelMcpBackend(str(db_path), write_policy="tiered", source_client="test-mcp")

    # Schema checks
    by_name = {t["name"]: t for t in schemas.TOOLS}
    assert "提案" in by_name["get_work_route"]["description"]
    assert "提案" in by_name["propose_route"]["description"]
    assert "确认" in by_name["propose_route"]["description"]

    # 1) Read when empty
    r0 = _parse_mcp(be.call_tool("get_work_route", {"work_id": 1}))
    assert r0 == {"work_id": 1, "route": None}

    # 2) Invalid graph returns error list and does not enqueue
    with store.open_library(str(db_path), readonly=True) as ro:
        pstore = proposals.ProposalStore(ro.path, ro.uuid)
    bad = be.call_tool("propose_route", {"work_id": 1, "graph": {"nodes": []}, "reason": "坏图"})
    assert bad["isError"] is True
    bad_payload = json.loads(bad["content"][0]["text"])
    assert bad_payload["error"] == "RouteValidationError"
    assert isinstance(bad_payload["errors"], list) and len(bad_payload["errors"]) >= 1
    assert pstore.count_pending() == 0

    # Oversized source_label or ro policy rejected
    too_long = be.call_tool(
        "propose_route",
        {"work_id": 1, "graph": SAMPLE_GRAPH, "reason": "超长", "source_label": "x" * 101},
    )
    assert too_long["isError"] is True
    be_ro = handlers.GalPanelMcpBackend(str(db_path), write_policy="ro", source_client="test-mcp")
    assert be_ro.call_tool("propose_route", {"work_id": 1, "graph": SAMPLE_GRAPH, "reason": "只读"})["isError"] is True

    # 3) Valid proposal enqueued (does NOT write DB directly)
    res = _parse_mcp(
        be.call_tool(
            "propose_route",
            {
                "work_id": 1,
                "graph": SAMPLE_GRAPH,
                "reason": "整理流程",
                "source_label": "测试来源",
                "spoiler_mode": "show",
            },
        )
    )
    pid = res["proposal_id"]
    prop = pstore.get(pid)
    assert prop["kind"] == "route_save"
    assert prop["risk_tier"] == 2
    assert prop["payload"]["base_route_updated_at"] is None
    assert proposals.payload_work_ids(prop) == [1]

    with store.open_library(str(db_path), readonly=True) as ro:
        assert routes.get_route(ro, 1) is None

    # 4) Apply proposal -> writes route + ai_write_log
    with store.open_library(str(db_path)) as lib:
        resolution = proposals.apply_proposal(lib, pstore, pid)
        assert resolution["node_count"] == 4
        rt = routes.get_route(lib, 1)
        assert rt is not None
        assert rt.source.kind == "manual"
        assert rt.source.label == "AI 助手：测试来源"
        assert rt.spoiler_mode == "show"
        logs = ai_log.list_ai_writes(lib, work_id=1)
        assert logs and logs[0]["action"] == "proposal:route_save"
        assert logs[0]["before"]["node_count"] == 0
        assert logs[0]["before"]["updated_at"] is None
        assert logs[0]["after"]["node_count"] == 4
        assert logs[0]["after"]["updated_at"] == rt.updated_at

    # 5) Read when populated
    r1 = _parse_mcp(be.call_tool("get_work_route", {"work_id": 1}))
    assert r1["work_id"] == 1 and len(r1["graph"]["nodes"]) == 4

    # 6) Stale when route edited in GUI after proposal queued
    g2 = json.loads(json.dumps(SAMPLE_GRAPH))
    g2["nodes"][2]["title"] = "真结局2"
    res2 = _parse_mcp(be.call_tool("propose_route", {"work_id": 1, "graph": g2, "reason": "第二次"}))
    pid2 = res2["proposal_id"]
    time.sleep(1.1)
    with store.open_library(str(db_path)) as lib:
        routes.save_route(lib, 1, SAMPLE_GRAPH, source_kind="manual", source_label="用户手改")
        before_ts = routes.get_route(lib, 1).updated_at
        with pytest.raises(WriteConflict):
            proposals.apply_proposal(lib, pstore, pid2)
        assert pstore.get(pid2)["status"] == "stale"
        assert routes.get_route(lib, 1).updated_at == before_ts

    # 7) Stale when work revision changed after proposal queued
    res3 = _parse_mcp(be.call_tool("propose_route", {"work_id": 1, "graph": g2, "reason": "第三次"}))
    pid3 = res3["proposal_id"]
    with store.open_library(str(db_path)) as lib:
        repository.edit_work(lib, 1, 1, title="改名了")
        with pytest.raises(WriteConflict):
            proposals.apply_proposal(lib, pstore, pid3)
        assert pstore.get(pid3)["status"] == "stale"


def test_proposals_dialog_route_save_preview_and_dropped_count(window, app, tmp_path):
    db_path = _make_lib(tmp_path)
    with store.open_library(str(db_path)) as lib:
        routes.save_route(lib, 1, SAMPLE_GRAPH, source_kind="manual", source_label="原路线")
        routes.set_node_progress(lib, 1, "e1", True)  # will stay (same id)
        routes.set_node_progress(lib, 1, "e2", True)  # will be dropped (removed id & changed title)

    new_graph = {
        "schema_version": 1,
        "recommended_order": [],
        "recommended_order_note": "",
        "routes": [],
        "nodes": [
            {"id": "s", "kind": "start", "title": "开始"},
            {"id": "c1", "kind": "choice", "title": "分支"},
            {"id": "e1", "kind": "ending", "title": "真结局", "ending_type": "true"},
        ],
        "edges": [
            {"id": "ed1", "source": "s", "target": "c1", "kind": "auto"},
            {"id": "ed2", "source": "c1", "target": "e1", "kind": "choice", "label": "去真结局"},
        ],
    }
    be = handlers.GalPanelMcpBackend(str(db_path), write_policy="tiered", source_client="mcp")
    be.call_tool("propose_route", {"work_id": 1, "graph": new_graph, "reason": "精简路线"})

    window.open_library_path(str(db_path))
    wait(app, window)

    dlg = ProposalsDialog(window)
    wait(app, window)
    texts = "\n".join(lbl.text() for lbl in dlg.findChildren(QLabel))
    assert "节点数：3 · 选择数：1 · 结局数：1" in texts
    assert "会替换现有路线图" in texts
    assert "丢掉 1 个打卡" in texts
    dlg.close()
    app.processEvents()
