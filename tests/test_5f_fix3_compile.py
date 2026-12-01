"""Tests for T2: local rule compiler, JSON import, and UI integration."""
from __future__ import annotations

import json
import uuid

import pytest
import shiboken6
from PySide6.QtWidgets import QWidget

from galpanel2.core import route_compile, routes, store
from galpanel2.identify.ai import AiConfig
from galpanel2.ui import route_widgets as RW
from galpanel2.ui.theme import NIGHT
from test_routes_ui import FakeCanvasAdapter, spin
from test_ui import app  # noqa: F401


def test_local_compile_format_a_shared_prefix_and_endings():
    raw = """\
    说明文字略过
    选A → 选B → TRUE END
    选A -> 选C -> BAD END
    选D ⇒ GOOD END
    选E ＞ 普通结局
    选F > 后宫ハーレムEND
    选G -> 神秘结尾
    """
    graph, notes = route_compile.compile_walkthrough_local("我的作品", raw)
    routes.validate_route_graph(graph)
    assert notes
    by_id = {n.id: n for n in graph.nodes}
    assert by_id["start"].kind == "start" and by_id["start"].title == "我的作品"

    choice_titles = [n.title for n in graph.nodes if n.kind == "choice"]
    assert choice_titles.count("选A") == 1
    assert set(choice_titles) == {"选A", "选B", "选C", "选D", "选E", "选F", "选G"}

    endings = {n.title: n.ending_type for n in graph.nodes if n.kind == "ending"}
    assert endings == {
        "TRUE END": "true",
        "BAD END": "bad",
        "GOOD END": "good",
        "普通结局": "normal",
        "后宫ハーレムEND": "harem",
        "神秘结尾": "other",
    }
    assert all(n.id.startswith(("start", "c", "e")) for n in graph.nodes)

    graph2, _ = route_compile.compile_walkthrough_local("我的作品", raw)
    assert routes.graph_to_dict(graph2) == routes.graph_to_dict(graph)


def test_local_compile_format_b_headings_bullets_sharing_and_fallback():
    raw = """\
    【美咲ルート】
    ・共通选1
    - 专属美咲
    美咲 トゥルーエンド

    ■ 玲奈路线
    * 共通选1
    1. 专属玲奈
    玲奈 バッドエンド

    ### 希路线
    2) 希独有
    3、希分支2


    ## 缺结局块
    ● 随便选
    """
    graph, _ = route_compile.compile_walkthrough_local("测试B", raw)
    routes.validate_route_graph(graph)
    assert len(graph.routes) == 4
    rnames = {r.id: r.name for r in graph.routes}
    assert "美咲ルート" in rnames.values()
    assert "玲奈路线" in rnames.values()
    assert "希路线" in rnames.values()
    assert "缺结局块" in rnames.values()

    nodes_by_title = {n.title: n for n in graph.nodes}
    assert nodes_by_title["共通选1"].route_id is None
    misaki_rid = next(k for k, v in rnames.items() if "美咲" in v)
    assert nodes_by_title["专属美咲"].route_id == misaki_rid
    assert nodes_by_title["缺结局块"].kind == "ending"  # heading used as ending when ending line omitted
    assert nodes_by_title["美咲 トゥルーエンド"].ending_type == "true"
    assert nodes_by_title["玲奈 バッドエンド"].ending_type == "bad"


def test_local_compile_mixed_merged_endings_and_errors():
    raw = """\
    ◆ 线一
    ○ 一致选
    共同 GOOD END

    选项甲 → 共同 GOOD END
    """
    graph, _ = route_compile.compile_walkthrough_local("混用", raw)
    routes.validate_route_graph(graph)
    ends = [n for n in graph.nodes if n.kind == "ending"]
    assert len(ends) == 1 and ends[0].title == "共同 GOOD END"
    assert ends[0].ending_type == "good"
    assert ends[0].route_id is None  # shared across Format B and Format A

    with pytest.raises(routes.RouteError, match="没认出"):
        route_compile.compile_walkthrough_local("x", "纯废话\n没有箭头也没有标题\n")

    huge = "\n".join(f"选项{i} → 结局{i}" for i in range(200))
    with pytest.raises(routes.RouteError, match="超过上限"):
        route_compile.compile_walkthrough_local("huge", huge)


def test_ui_local_compile_json_import_and_missing_ai_hint(app, tmp_path):
    db_path = tmp_path / "compile_ui.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(1,?,?,?,?)",
                (str(uuid.uuid4()), "本地编译作品", "2026-01-01", "2026-01-01"),
            )

        ask_calls = []

        def forbid_ask(*args, **kwargs):
            ask_calls.append((args, kwargs))
            raise AssertionError("本地规则编译不应调用 ask_fn")

        owner = QWidget()
        owner.lib = lib
        owner.theme = NIGHT
        saved: list[routes.WorkRoute] = []

        missing_cfg = AiConfig(["definitely_missing_ai_cmd_xyz_123"], "file", 30)
        dlg = RW.RouteFetchDialog(
            owner,
            1,
            ai_config=missing_cfg,
            ask_fn=forbid_ask,
            canvas_factory=FakeCanvasAdapter,
            on_saved=saved.append,
        )
        dlg.show()
        spin(app, lambda: bool(dlg.titles) and dlg.ai_missing_label.isVisible())
        assert "找不到 AI 命令 definitely_missing_ai_cmd_xyz_123" in dlg.ai_missing_label.text()
        assert "本地规则编译" in dlg.ai_missing_label.text()

        # Local rule compile -> preview -> save
        dlg.raw_edit.setPlainText("选1 → 选2 → TRUE END\n选1 → 选3 → BAD END")
        dlg.local_compile_button.click()
        spin(app, lambda: dlg.save_button.isEnabled())
        assert ask_calls == []
        assert dlg.compiled_graph is not None and len(dlg.compiled_graph.nodes) >= 5
        assert "编译通过" in dlg.preview_summary.text()

        dlg.save_button.click()
        spin(app, lambda: not shiboken6.isValid(dlg) or dlg._closed)
        spin(app, lambda: not RW._RUNNING)
        assert len(saved) == 1
        rt = routes.get_route(lib, 1)
        assert rt is not None
        assert rt.source.kind == "text"
        assert rt.source.label.startswith("本地规则编译")

        # JSON import: invalid shows error list, valid previews and saves as file
        bad_json = tmp_path / "bad_route.json"
        bad_json.write_text(json.dumps({"schema_version": 1, "nodes": []}), encoding="utf-8")

        good_json = tmp_path / "good_route.json"
        good_json.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "nodes": [
                        {"id": "s", "kind": "start", "title": "开始"},
                        {"id": "e", "kind": "ending", "title": "好结局", "ending_type": "good"},
                    ],
                    "edges": [{"id": "e1", "source": "s", "target": "e", "kind": "auto"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        saved2: list[routes.WorkRoute] = []
        dlg2 = RW.RouteFetchDialog(owner, 1, canvas_factory=FakeCanvasAdapter, on_saved=saved2.append)
        dlg2.show()
        spin(app, lambda: bool(dlg2.titles))

        dlg2.import_json_file(str(bad_json))
        spin(app, lambda: "未通过校验" in dlg2.preview_summary.text())
        assert not dlg2.save_button.isEnabled()

        dlg2.import_json_file(str(good_json))
        spin(app, lambda: dlg2.save_button.isEnabled())
        dlg2.save_button.click()
        spin(app, lambda: not shiboken6.isValid(dlg2) or dlg2._closed)
        spin(app, lambda: not RW._RUNNING)
        rt2 = routes.get_route(lib, 1)
        assert rt2 is not None
        assert rt2.source.kind == "file"
        assert rt2.source.label == "good_route.json"
        owner.close()
        app.processEvents()
