"""End-to-end tests for stdio MCP server, trust boundaries, fake network, and secret scrubbing."""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from galpanel2.core import proposals, records, repository, shelf, sites, storage, store
from galpanel2.mcp_live import handlers, protocol, sanitize

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"cover-bytes-xyz"


def _make_mcp_lib(tmp_path: Path):
    src_root = tmp_path / "Games"
    g1 = src_root / "TestVN"
    g1.mkdir(parents=True)
    (g1 / "game.exe").write_bytes(b"MZ" + b"\0" * 512)
    cold_root = tmp_path / "Cold" / "Games"
    cold_root.mkdir(parents=True)
    cover_file = tmp_path / "cover.png"
    cover_file.write_bytes(PNG_BYTES)

    lib_path = tmp_path / "mcp_test.galdb"
    with store.create_library(str(lib_path)) as lib:
        sid = repository.add_source(lib, str(src_root))
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                "VALUES(1, ?, 'Test VN v1.0', 'MakerA', 'initial note', 0, '2024-01-01', '2024-01-01')",
                (str(uuid.uuid4()),),
            )
            c.execute(
                "INSERT INTO copies(id, work_id, source_id, kind, path, path_key, exe_relpath, size_bytes, availability, origin, added_at) "
                "VALUES(10, 1, ?, 'folder', ?, ?, 'game.exe', 514, 'ok', 'scan', '2024-01-01')",
                (sid, str(g1), str(g1).casefold()),
            )
        repository.set_cover(lib, 1, 1, str(cover_file))
    return lib_path, cold_root


def _rpc_roundtrip(server: protocol.McpServer, messages: list[dict]) -> list[dict]:
    in_bytes = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages).encode("utf-8")
    in_buf = io.BytesIO(in_bytes)
    out_buf = io.BytesIO()
    rc = server.serve_streams(in_buf, out_buf)
    assert rc == 0
    lines = [line for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def test_stdio_subprocess_handshake_tools_and_resources(tmp_path):
    lib_path, _ = _make_mcp_lib(tmp_path)
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/templates/list"},
        {"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "galpanel://library/summary"}},
        {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "galpanel://works/1"}},
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "galpanel2.mcp_live", "--library", str(lib_path)],
        input="".join(json.dumps(r, ensure_ascii=False) + "\n" for r in reqs),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    resps = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    # Notification produces no response -> 7 responses for 7 requests with ids
    assert [r["id"] for r in resps] == [1, 2, 3, 4, 5, 6, 7]
    assert resps[0]["result"]["protocolVersion"] == "2025-03-26"
    assert resps[0]["result"]["serverInfo"]["name"] == "galpanel2"

    tool_names = {t["name"] for t in resps[2]["result"]["tools"]}
    assert "get_taste_profile" in tool_names
    assert "get_work_cover" in tool_names
    assert "propose_storage_move" in tool_names
    # Security boundary: no self-approval and no disk deletion tools
    assert "apply_proposal" not in tool_names
    assert "approve_proposal" not in tool_names
    assert "delete_copies" not in tool_names
    assert "delete_files" not in tool_names

    summary_txt = json.loads(resps[5]["result"]["contents"][0]["text"])
    assert summary_txt["works_total"] == 1
    work_txt = json.loads(resps[6]["result"]["contents"][0]["text"])
    assert work_txt["work_id"] == 1 and work_txt["revision"] == 2


def test_tiered_writes_proposals_and_cover_image(tmp_path):
    lib_path, cold_root = _make_mcp_lib(tmp_path)
    backend = handlers.GalPanelMcpBackend(str(lib_path), write_policy="tiered", source_client="test-mcp")
    srv = protocol.McpServer(backend)

    # 1. Cover returned as native MCP image block + art style candidates
    r_cand = srv.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "get_art_style_candidates", "arguments": {}},
    })
    cand_data = json.loads(r_cand["result"]["content"][0]["text"])
    assert cand_data["total"] == 1 and cand_data["items"][0]["work_id"] == 1

    r_cov = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "get_work_cover", "arguments": {"work_id": 1}},
    })
    content = r_cov["result"]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image"
    assert content[1]["mimeType"] == "image/png"
    assert base64.b64decode(content[1]["data"]) == PNG_BYTES

    # 2. Tier 1 direct writes work and bump revision
    r_shelf = srv.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "update_work_shelf", "arguments": {"work_id": 1, "category": "日系", "status": "在玩"}},
    })
    assert not r_shelf["result"]["isError"]
    assert json.loads(r_shelf["result"]["content"][0]["text"])["mode"] == "direct"

    r_tags = srv.handle_message({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {
            "name": "update_work_tags",
            "arguments": {
                "work_id": 1,
                "expected_revision": 2,
                "add_tags": ["纯爱", "剧情作"],
                "create_missing": True,
                "default_group": "题材",
            },
        },
    })
    tags_res = json.loads(r_tags["result"]["content"][0]["text"])
    assert tags_res["revision"] == 3 and set(tags_res["tags"]) == {"纯爱", "剧情作"}

    # Stale revision fails cleanly with WriteConflict
    r_stale = srv.handle_message({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {
            "name": "update_work_notes",
            "arguments": {"work_id": 1, "expected_revision": 2, "notes": "stale", "mode": "append"},
        },
    })
    assert r_stale["result"]["isError"] is True
    assert "WriteConflict" in r_stale["result"]["content"][0]["text"]

    # Current revision succeeds
    r_notes = srv.handle_message({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {
            "name": "update_work_notes",
            "arguments": {"work_id": 1, "expected_revision": 3, "notes": "appended", "mode": "append"},
        },
    })
    assert json.loads(r_notes["result"]["content"][0]["text"])["notes"] == "initial note\n\nappended"

    # 3. Tier 2 / Tier 3 enqueue proposals instead of mutating DB
    r_move = srv.handle_message({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {
            "name": "propose_storage_move",
            "arguments": {
                "action": "cold",
                "copy_ids": [10],
                "cold_root": str(cold_root),
                "reason": "test cold move",
            },
        },
    })
    move_res = json.loads(r_move["result"]["content"][0]["text"])
    assert move_res["mode"] == "proposal" and move_res["risk_tier"] == 3
    pid = move_res["proposal_id"]

    r_list = srv.handle_message({
        "jsonrpc": "2.0", "id": 8, "method": "tools/call",
        "params": {"name": "list_proposals", "arguments": {"status": "pending"}},
    })
    assert json.loads(r_list["result"]["content"][0]["text"])["pending_count"] == 1

    r_cancel = srv.handle_message({
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": "cancel_proposal", "arguments": {"proposal_id": pid, "reason": "cancel test"}},
    })
    assert json.loads(r_cancel["result"]["content"][0]["text"])["pending_count"] == 0


def test_propose_only_and_ro_policies(tmp_path):
    lib_path, _ = _make_mcp_lib(tmp_path)
    propose_srv = protocol.McpServer(handlers.GalPanelMcpBackend(str(lib_path), write_policy="propose_only"))
    res = propose_srv.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "update_work_shelf", "arguments": {"work_id": 1, "status": "想玩"}},
    })
    data = json.loads(res["result"]["content"][0]["text"])
    assert data["mode"] == "proposal"
    with store.open_library(str(lib_path), readonly=True) as lib:
        assert shelf.list_shelf(lib) == {}

    ro_srv = protocol.McpServer(handlers.GalPanelMcpBackend(str(lib_path), write_policy="ro"))
    ro_res = ro_srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "update_work_shelf", "arguments": {"work_id": 1, "status": "想玩"}},
    })
    assert ro_res["result"]["isError"] is True


def test_fake_network_search_bind_preview_and_secret_scrubbing(tmp_path, monkeypatch):
    lib_path, _ = _make_mcp_lib(tmp_path)
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(tmp_path / "settings"))
    secret_token = "SECRET_BGM_TOKEN_987654321"
    sites.write_token(secret_token)

    rules_file = tmp_path / "rules.json"
    rules = {
        "rules": [
            {
                "method": "POST",
                "url_prefix": "https://api.vndb.org/kana/vn",
                "json": {
                    "results": [
                        {
                            "id": "v777",
                            "title": "Test VN",
                            "alttitle": "Test VN",
                            "titles": [{"lang": "zh-Hans", "title": "测试视觉小说"}],
                            "released": "2024-05-01",
                            "description": f"desc with Bearer {secret_token}",
                            "image": None,
                            "developers": [{"id": "p1", "name": "MakerA", "original": "MakerA", "aliases": []}],
                            "tags": [],
                        }
                    ]
                },
            },
            {
                "method": "POST",
                "url_prefix": "https://api.bgm.tv/v0/search/subjects",
                "status": 500,
                "json": {"error": f"bad token {secret_token} http://alice:superpass@127.0.0.1:7890"},
            },
        ]
    }
    rules_file.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("GALPANEL2_FAKE_SITES", str(rules_file))

    # Network disabled by default
    offline_srv = protocol.McpServer(handlers.GalPanelMcpBackend(str(lib_path), allow_network=False))
    off_res = offline_srv.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "search_external_sites", "arguments": {"query": "Test VN"}},
    })
    assert off_res["result"]["isError"] is True

    # Network enabled with fake sites + token scrubbing
    net_srv = protocol.McpServer(handlers.GalPanelMcpBackend(str(lib_path), allow_network=True))
    on_res = net_srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "search_external_sites", "arguments": {"query": "Test VN", "sites": ["vndb"], "work_id": 1}},
    })
    raw_text = json.dumps(on_res, ensure_ascii=False)
    assert secret_token not in raw_text
    assert "superpass" not in raw_text
    parsed = json.loads(on_res["result"]["content"][0]["text"])
    assert parsed["candidates"][0]["site_id"] == "v777"
    assert parsed["candidates"][0]["bind_preview"]["work_id"] == 1

    # Direct scrub check for error strings containing token & proxy password
    scrubbed = sanitize.scrub_text(
        f"Authorization: Bearer {secret_token} via https://bob:pw123456@proxy.local:8080"
    )
    assert secret_token not in scrubbed
    assert "pw123456" not in scrubbed
    assert "[REDACTED]" in scrubbed

    # Propose bind uses fake site preview cleanly
    pb_res = net_srv.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {
            "name": "propose_bind",
            "arguments": {"work_id": 1, "ref": "v777", "reason": "matched VNDB entry"},
        },
    })
    pb_data = json.loads(pb_res["result"]["content"][0]["text"])
    assert pb_data["proposal"]["payload"]["bind_preview"]["site_id"] == "v777"


def test_remaining_tools_and_resources_roundtrip(tmp_path):
    lib_path, _ = _make_mcp_lib(tmp_path)
    srv = protocol.McpServer(handlers.GalPanelMcpBackend(str(lib_path), write_policy="tiered"))

    # Read tools
    for tool_name, arguments in (
        ("get_taste_profile", {}),
        ("query_works", {"keyword": "Test"}),
        ("get_work_detail", {"work_id": 1}),
        ("get_tidy_and_storage_summary", {}),
    ):
        resp = srv.handle_message({
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        })
        assert resp["result"]["isError"] is False

    # Propose tidy retitle + organize
    r_tidy = srv.handle_message({
        "jsonrpc": "2.0", "id": 11, "method": "tools/call",
        "params": {
            "name": "propose_tidy_action",
            "arguments": {
                "action": "retitle",
                "summary": "去掉版本号",
                "reason": "清洗标题",
                "items": [{"work_id": 1, "new_title": "Test VN"}],
            },
        },
    })
    assert json.loads(r_tidy["result"]["content"][0]["text"])["mode"] == "proposal"

    r_org_empty = srv.handle_message({
        "jsonrpc": "2.0", "id": 120, "method": "tools/call",
        "params": {"name": "propose_organize", "arguments": {"reason": "整库拒绝"}},
    })
    assert r_org_empty["result"]["isError"] is True

    r_org = srv.handle_message({
        "jsonrpc": "2.0", "id": 12, "method": "tools/call",
        "params": {"name": "propose_organize", "arguments": {"copy_ids": [10], "reason": "规范目录结构"}},
    })
    assert json.loads(r_org["result"]["content"][0]["text"])["mode"] == "proposal"

    # All static resources read cleanly
    for uri in (
        "galpanel://library/summary",
        "galpanel://profile/taste",
        "galpanel://taxonomy",
        "galpanel://proposals/pending",
    ):
        rr = srv.handle_message({"jsonrpc": "2.0", "id": 13, "method": "resources/read", "params": {"uri": uri}})
        assert "contents" in rr["result"]
        assert json.loads(rr["result"]["contents"][0]["text"])


def test_live_help_on_non_utf8_console():
    import os
    import subprocess
    import sys
    env = dict(os.environ, PYTHONUTF8="0", PYTHONIOENCODING="cp1252")
    code = "import sys; from galpanel2.mcp_live.__main__ import main; main(['--help'])"
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "蔵書帖" in proc.stdout.decode("utf-8")
