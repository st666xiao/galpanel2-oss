"""Core tests for route DAG validation, persistence, merge migration, and JSON CLI."""
from __future__ import annotations

import json
from pathlib import Path
import uuid

import pytest

from galpanel2.core import __main__ as core_cli, merge, routes, store, tidy


def _sample_graph_dict() -> dict:
    return {
        "schema_version": 1,
        "recommended_order": ["common", "koharu", "true_r"],
        "recommended_order_note": "先通小春线再进真结局",
        "routes": [
            {"id": "common", "name": "共通线", "color_token": "sub", "is_spoiler": False},
            {"id": "koharu", "name": "小春线", "color_token": "wakaba", "is_spoiler": False},
            {
                "id": "true_r",
                "name": "黎明线",
                "spoiler_name": "隐藏路线",
                "color_token": "kin",
                "is_spoiler": True,
                "unlock_hint": "需完成小春线",
            },
        ],
        "nodes": [
            {"id": "n_start", "kind": "start", "title": "序章", "route_id": "common"},
            {
                "id": "n_save1",
                "kind": "save",
                "title": "SAVE 01",
                "route_id": "common",
                "save_slot": "SAVE 01",
                "note": "分歧存档点",
            },
            {"id": "n_ch1", "kind": "choice", "title": "帮小春整理资料", "route_id": "koharu"},
            {
                "id": "n_end_k",
                "kind": "ending",
                "title": "小春 Good End",
                "route_id": "koharu",
                "ending_type": "good",
            },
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
            {"id": "e2", "source": "n_save1", "target": "n_ch1", "kind": "choice", "label": "去社团"},
            {"id": "e3", "source": "n_ch1", "target": "n_end_k", "kind": "choice", "label": "坦白心意"},
            {
                "id": "e4",
                "source": "n_save1",
                "target": "n_end_t",
                "kind": "load_save",
                "label": "独自去旧校舍",
                "condition": "通关小春线后",
                "spoiler": True,
            },
        ],
    }


def _insert_work(lib, title: str = "星辰恋曲", site_id: str | None = None) -> int:
    with lib.transaction() as c:
        wid = int(
            c.execute(
                "INSERT INTO works(uuid,title,added_at,updated_at) VALUES(?,?,?,?)",
                (str(uuid.uuid4()), title, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            ).lastrowid
        )
        if site_id is not None:
            c.execute(
                "INSERT INTO external_links(work_id,site,site_id,bound_at) VALUES(?,?,?,?)",
                (wid, "vndb", site_id, "2026-01-01T00:00:00Z"),
            )
    return wid


def test_validate_normalizes_and_computes_ancestors():
    raw = _sample_graph_dict()
    raw["routes"][0]["color_token"] = "nonexistent-color"
    raw["nodes"][0]["title"] = "序章\x00\x07"
    raw["nodes"].append({"id": "n_extra", "kind": "chapter", "title": "外传", "route_id": "extra_r"})
    raw["edges"][0].pop("id")
    raw["edges"].append({"source": "n_save1", "target": "n_extra", "kind": "auto"})

    g = routes.validate_route_graph(raw)
    assert g.nodes[0].title == "序章"
    assert g.routes[0].color_token == "sub"
    assert any(r.id == "extra_r" for r in g.routes)
    assert len({e.id for e in g.edges}) == len(g.edges)

    anc_nodes, anc_edges = routes.ancestor_subgraph(g, "n_end_k")
    assert anc_nodes == frozenset({"n_start", "n_save1", "n_ch1", "n_end_k"})
    assert "e2" in anc_edges and "e3" in anc_edges and "e4" not in anc_edges


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda d: d.update(nodes=[]), "非空列表"),
        (lambda d: d["nodes"][0].update(kind="boss"), "kind 无效"),
        (lambda d: d["nodes"][3].update(ending_type="secret"), "ending_type 无效"),
        (lambda d: d["nodes"][0].update(id="bad id!"), "id 无效"),
        (lambda d: d["edges"][0].update(target="missing"), "target 不存在"),
        (lambda d: d["edges"][0].update(target=d["edges"][0]["source"]), "自环"),
        (
            lambda d: d["edges"].append({"id": "e_back", "source": "n_end_k", "target": "n_save1", "kind": "load_save"}),
            "有向环",
        ),
    ],
)
def test_validate_rejects_invalid_and_cyclic_graphs(mutator, match):
    raw = _sample_graph_dict()
    mutator(raw)
    with pytest.raises(routes.RouteValidationError, match=match):
        routes.validate_route_graph(raw)


def test_crud_progress_spoiler_backup_and_readonly(tmp_path):
    db_path = tmp_path / "lib.galdb"
    with store.create_library(str(db_path)) as lib:
        wid = _insert_work(lib)

        # Read-only when tables do not exist yet must stay completely safe.
        with store.open_library(str(db_path), readonly=True) as ro:
            assert routes.get_route(ro, wid) is None
            assert routes.list_routes(ro) == {}

        saved = routes.save_route(
            lib,
            wid,
            _sample_graph_dict(),
            source_kind="2dfan",
            source_label="全结局攻略",
            source_url="https://2dfan.com/topics/90123",
            raw_text="SAVE 01 -> 小春线",
        )
        assert saved.spoiler_mode == "hide"  # 2A default ON
        assert saved.progress == frozenset()

        prog = routes.set_node_progress(lib, wid, "n_end_k", True)
        assert prog == frozenset({"n_end_k"})
        assert routes.set_spoiler_mode(lib, wid, "show") == "show"

        loaded = routes.get_route(lib, wid)
        assert loaded is not None
        assert loaded.progress == frozenset({"n_end_k"})
        assert loaded.spoiler_mode == "show"

        # Export round-trip JSON check
        exported = json.loads(routes.export_route_json(loaded))
        assert exported["work_id"] == wid and exported["progress"] == ["n_end_k"]

        # Overwrite with a graph removing n_save1? Wait: remove n_ch1 & n_end_t, keep n_end_k -> progress preserved;
        # Also mark n_ch1 first so we verify stale ID pruning.
        routes.set_node_progress(lib, wid, "n_ch1", True)
        trimmed = _sample_graph_dict()
        trimmed["nodes"] = [n for n in trimmed["nodes"] if n["id"] != "n_ch1"]
        trimmed["edges"] = [e for e in trimmed["edges"] if e["source"] != "n_ch1" and e["target"] != "n_ch1"]
        updated = routes.save_route(
            lib,
            wid,
            trimmed,
            source_kind="text",
            source_label="精简版",
            backup_on_overwrite=True,
        )
        assert updated.progress == frozenset({"n_end_k"})
        assert list(tmp_path.glob("*.route-*.bak")), "overwrite must create backup"

        with store.open_library(str(db_path), readonly=True) as ro:
            assert ro.schema_version == 6
            assert routes.get_route(ro, wid).source.label == "精简版"
            with pytest.raises(ValueError, match="read-only"):
                routes.set_node_progress(ro, wid, "n_end_k", False)
            with pytest.raises(ValueError, match="read-only"):
                routes.delete_route(ro, wid)

        assert routes.delete_route(lib, wid, backup=True) is True
        assert routes.get_route(lib, wid) is None
        assert routes.delete_route(lib, wid, backup=False) is False


def test_tidy_merge_works_and_merge_library_preserve_routes(tmp_path):
    db_a = tmp_path / "a.galdb"
    db_b = tmp_path / "b.galdb"
    with store.create_library(str(db_a)) as la:
        keep_id = _insert_work(la, "作品A", site_id="v10")
        other_id = _insert_work(la, "作品A重复")
        routes.save_route(la, other_id, _sample_graph_dict(), source_kind="manual", source_label="来源B")
        routes.set_node_progress(la, other_id, "n_end_k", True)

        with la.connection() as c:
            rev = c.execute("SELECT revision FROM works WHERE id=?", (keep_id,)).fetchone()[0]
            rev_o = c.execute("SELECT revision FROM works WHERE id=?", (other_id,)).fetchone()[0]
        tidy.merge_works(la, keep_id, rev, {other_id: rev_o})

        migrated = routes.get_route(la, keep_id)
        assert migrated is not None
        assert migrated.source.label == "来源B"
        assert migrated.progress == frozenset({"n_end_k"})

    with store.create_library(str(db_b)) as lb:
        w1 = _insert_work(lb, "新作品", site_id="v99")
        routes.save_route(lb, w1, _sample_graph_dict(), source_kind="2dfan", source_label="B库攻略")
        routes.set_node_progress(lb, w1, "n_end_t", True)

    with store.open_library(str(db_a)) as la:
        res = merge.merge_library(la, str(db_b))
        assert res.works_created == 1
        all_routes = routes.list_routes(la)
        assert len(all_routes) == 2
        assert any(r.source.label == "B库攻略" and "n_end_t" in r.progress for r in all_routes.values())


def test_core_cli_route_commands(tmp_path, capsys):
    db_path = tmp_path / "cli.galdb"
    json_file = tmp_path / "graph.json"
    json_file.write_text(json.dumps(_sample_graph_dict(), ensure_ascii=False), encoding="utf-8")

    with store.create_library(str(db_path)) as lib:
        wid = _insert_work(lib)

    assert core_cli.main(["route", "show", str(db_path), str(wid)]) == 0
    assert json.loads(capsys.readouterr().out) is None

    assert core_cli.main(["route", "import", str(db_path), str(wid), str(json_file), "--source-label", "导入测试"]) == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["source"]["label"] == "导入测试" and len(imported["graph"]["nodes"]) == 5

    assert core_cli.main(["route", "progress", str(db_path), str(wid), "n_end_k", "--done"]) == 0
    prog_out = json.loads(capsys.readouterr().out)
    assert prog_out["progress"] == ["n_end_k"]

    assert core_cli.main(["route", "show", str(db_path), str(wid)]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["progress"] == ["n_end_k"]

    assert core_cli.main(["route", "delete", str(db_path), str(wid)]) == 0
    deleted = json.loads(capsys.readouterr().out)
    assert deleted == {"work_id": wid, "deleted": True}
