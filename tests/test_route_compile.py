"""Tests for 2DFan guide parsing, HTML/text cleaning, URL fetch, and AI compilation."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from galpanel2.core import route_compile, routes, sites, twodfan
from galpanel2.identify import ai

FIX = Path(__file__).parent / "fixtures" / "routes"


def _fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def _valid_graph_json() -> dict:
    return {
        "schema_version": 1,
        "recommended_order": ["common", "koharu"],
        "routes": [
            {"id": "common", "name": "共通线", "color_token": "sub"},
            {"id": "koharu", "name": "小春线", "color_token": "wakaba"},
        ],
        "nodes": [
            {"id": "n_start", "kind": "start", "title": "序章", "route_id": "common"},
            {"id": "n_save1", "kind": "save", "title": "SAVE 01", "route_id": "common", "save_slot": "SAVE 01"},
            {"id": "n_end", "kind": "ending", "title": "小春 Good End", "route_id": "koharu", "ending_type": "good"},
        ],
        "edges": [
            {"id": "e1", "source": "n_start", "target": "n_save1", "kind": "auto"},
            {"id": "e2", "source": "n_save1", "target": "n_end", "kind": "choice", "label": "去社团"},
        ],
        "warnings": [],
    }


def test_twodfan_guide_and_topic_parsers():
    guides = twodfan.parse_guides(_fx("2dfan_subject_topics.html"))
    assert len(guides) == 2
    assert guides[0].id == 90123 and guides[0].kind == "攻略"
    assert guides[1].id == 90124

    p1 = twodfan.parse_topic(_fx("2dfan_topic_guide_p1.html"), topic_id=90123)
    assert p1.id == 90123
    assert "全结局攻略" in p1.title
    assert "SAVE 01" in p1.text
    assert "ignore me" not in p1.text
    assert "评论区垃圾话" not in p1.text
    assert p1.next_page_url == "https://2dfan.com/topics/90123?page=2"

    p2 = twodfan.parse_topic(_fx("2dfan_topic_guide_p2.html"), topic_id=90123)
    assert "True End" in p2.text
    assert p2.next_page_url is None

    # Defensive behavior on changed or empty HTML
    assert twodfan.parse_guides("<p>改版了</p>") == []
    assert twodfan.parse_topic("", topic_id=1).text == ""


def test_clean_walkthrough_html_and_truncation():
    html = _fx("sample_walkthrough.html")
    assert route_compile.extract_html_title(html) == "苍穹幻想曲 攻略笔记"
    cleaned = route_compile.clean_walkthrough_html(html)
    assert "SAVE A" in cleaned
    assert "北风之诗" in cleaned
    assert "ad tracker" not in cleaned
    assert "不相关的用户评论" not in cleaned

    # Long text truncation must retain head plus late SAVE/END markers within max_chars
    filler = "\n".join(f"普通日常对话第 {i} 句没有任何分支。" for i in range(400))
    long_text = "序章开始\n" + filler + "\n◆ SAVE 99：最终选项\n★ True End：尾声\n"
    trimmed, truncated = route_compile.clean_walkthrough_text(long_text, max_chars=900)
    assert truncated is True
    assert len(trimmed) <= 900
    assert "序章开始" in trimmed
    assert "SAVE 99" in trimmed and "True End" in trimmed


def test_fetch_walkthrough_url_with_fake_sites(tmp_path, monkeypatch):
    rules_path = tmp_path / "fake_sites.json"
    rules_path.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "method": "GET",
                        "url_prefix": "https://guide.example.test/ok",
                        "body_file": str(FIX / "sample_walkthrough.html"),
                    },
                    {
                        "method": "GET",
                        "url_prefix": "https://guide.example.test/cf",
                        "body_file": str(FIX.parent / "saves" / "2dfan_cloudflare.html"),
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GALPANEL2_FAKE_SITES", str(rules_path))

    title, text = route_compile.fetch_walkthrough_url("https://guide.example.test/ok")
    assert title == "苍穹幻想曲 攻略笔记"
    assert "SAVE A" in text

    with pytest.raises(routes.RouteError, match="人机验证"):
        route_compile.fetch_walkthrough_url("https://guide.example.test/cf")

    with pytest.raises(routes.RouteError, match="http://"):
        route_compile.fetch_walkthrough_url("file:///etc/passwd")


def test_compile_walkthrough_with_subprocess_ai_and_repair(tmp_path):
    stub = tmp_path / "ai_stub.py"
    state = tmp_path / "calls.txt"
    stub.write_text(
        "import json, pathlib, sys\n"
        "prompt = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        "out = pathlib.Path(sys.argv[2])\n"
        "state = pathlib.Path(sys.argv[3])\n"
        "mode = sys.argv[4]\n"
        "count = int(state.read_text()) if state.exists() else 0\n"
        "state.write_text(str(count + 1))\n"
        "valid = " + repr(_valid_graph_json()) + "\n"
        "if mode == 'repair_ok' and count == 0:\n"
        "    bad = json.loads(json.dumps(valid))\n"
        "    bad['edges'].append({'id': 'e_loop', 'source': 'n_end', 'target': 'n_save1', 'kind': 'load_save'})\n"
        "    out.write_text(json.dumps(bad, ensure_ascii=False), encoding='utf-8')\n"
        "elif mode == 'always_bad':\n"
        "    bad = json.loads(json.dumps(valid))\n"
        "    bad['edges'].append({'id': 'e_loop', 'source': 'n_end', 'target': 'n_save1', 'kind': 'load_save'})\n"
        "    out.write_text(json.dumps(bad, ensure_ascii=False), encoding='utf-8')\n"
        "else:\n"
        "    out.write_text('说明\\n```json\\n' + json.dumps(valid, ensure_ascii=False) + '\\n```', encoding='utf-8')\n",
        encoding="utf-8",
    )

    raw = _fx("sample_walkthrough.txt")

    # Case 1: clean pass on first attempt
    cfg_ok = ai.AiConfig([sys.executable, str(stub), "{prompt}", "{out}", str(state), "ok"], "file", 30)
    g1, notes1 = route_compile.compile_walkthrough("星辰恋曲", raw, config=cfg_ok)
    assert len(g1.nodes) == 3 and notes1 == []

    # Case 2: cyclic first output triggers repair and succeeds
    state.unlink()
    cfg_rep = ai.AiConfig([sys.executable, str(stub), "{prompt}", "{out}", str(state), "repair_ok"], "file", 30)
    g2, notes2 = route_compile.compile_walkthrough("星辰恋曲", raw, config=cfg_rep)
    assert len(g2.nodes) == 3
    assert any("修复" in n for n in notes2)
    assert state.read_text() == "2"

    # Case 3: continuously invalid output raises RouteValidationError
    state.unlink()
    cfg_bad = ai.AiConfig([sys.executable, str(stub), "{prompt}", "{out}", str(state), "always_bad"], "file", 30)
    with pytest.raises(routes.RouteValidationError, match="有向环"):
        route_compile.compile_walkthrough("星辰恋曲", raw, config=cfg_bad)
