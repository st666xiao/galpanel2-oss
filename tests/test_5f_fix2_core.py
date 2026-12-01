"""Core regression tests for gal-5f-fix-2 (T2, T3, T4, T5, T8)."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
import uuid

import pytest

from galpanel2.core import (
    ai_log,
    artstyle,
    binding,
    discover_cache as DC,
    ipc,
    meta,
    proposals,
    recommend,
    records,
    repository,
    shelf,
    storage,
    store,
)
from galpanel2.core.catalog_types import CatalogBrand, CatalogEntry, CatalogRelation, CatalogTag
from galpanel2.core.domain import LibraryLocked, WriteConflict
from galpanel2.mcp_live import handlers, schemas


def _make_lib(tmp_path: Path, n_works: int = 3):
    lib_path = tmp_path / "lib.galdb"
    lib = store.create_library(str(lib_path))
    with lib.transaction() as c:
        for i in range(1, n_works + 1):
            c.execute(
                "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                "VALUES(?, ?, ?, '', '', 0, '2024-01-01', '2024-01-01')",
                (i, str(uuid.uuid4()), f"作品{i}"),
            )
    return lib


def _rev(lib, wid: int) -> int:
    with lib.connection() as c:
        return int(c.execute("SELECT revision FROM works WHERE id=?", (wid,)).fetchone()[0])


def _other_gid(lib) -> int:
    return next(g.id for g in meta.list_tag_groups(lib) if g.name == "其他")


def test_open_library_wait_retries_lock(tmp_path):
    lib = _make_lib(tmp_path, 1)
    path = lib.path
    lib.close()

    holding = threading.Event()

    def hold():
        with store.open_library(path, readonly=False):
            holding.set()
            time.sleep(0.5)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert holding.wait(5.0)
    with pytest.raises(LibraryLocked):
        store.open_library(path, readonly=False, wait=0.0)
    with store.open_library(path, readonly=False, wait=3.0) as lib2:
        assert not lib2.readonly
    t.join(5.0)


def test_tag_names_never_ids(tmp_path):
    with _make_lib(tmp_path, 1) as lib:
        gid = _other_gid(lib)
        tid = meta.create_tag(lib, "甲", gid)
        before_count = len(meta.list_tags(lib))

        with pytest.raises(KeyError):
            artstyle.resolve_tag_ids(lib, [str(tid)], create_missing=False)
        assert len(meta.list_tags(lib)) == before_count

        with pytest.raises(KeyError):
            ipc.execute_core_action(
                lib,
                "update_tags",
                {"work_id": 1, "expected_revision": _rev(lib, 1), "add_tags": [str(tid)]},
            )
        assert meta.list_work_meta(lib)[1].tag_ids == ()

        created_ids = artstyle.resolve_tag_ids(lib, [str(tid)], create_missing=True, default_group="其他")
        assert len(created_ids) == 1 and created_ids[0] != tid
        assert any(t.id == created_ids[0] and t.name == str(tid) for t in meta.list_tags(lib))
        assert artstyle.resolve_tag_ids(lib, [tid], create_missing=False) == [tid]


def test_tags_reject_art_style_group(tmp_path):
    with _make_lib(tmp_path, 1) as lib:
        _other_gid(lib)
        with pytest.raises(ValueError, match="画风"):
            artstyle.resolve_tag_ids(
                lib, ["厚涂"], create_missing=True, default_group=artstyle.ART_STYLE_GROUP_NAME
            )
        with pytest.raises(ValueError, match="画风"):
            ipc.execute_core_action(
                lib,
                "update_tags",
                {
                    "work_id": 1,
                    "expected_revision": _rev(lib, 1),
                    "add_tags": ["厚涂"],
                    "create_missing": True,
                    "default_group": artstyle.ART_STYLE_GROUP_NAME,
                },
            )
        st = proposals.ProposalStore(lib.path, lib.uuid)
        with pytest.raises(ValueError, match="画风"):
            st.add(
                "tags_update",
                [1],
                {"1": _rev(lib, 1)},
                "s",
                "r",
                {
                    "work_id": 1,
                    "expected_revision": _rev(lib, 1),
                    "add_tags": ["厚涂"],
                    "create_missing": True,
                    "default_group": artstyle.ART_STYLE_GROUP_NAME,
                },
            )
        lib_path = lib.path

    backend = handlers.GalPanelMcpBackend(lib_path, write_policy="tiered")
    res = backend.call_tool(
        "update_work_tags",
        {
            "work_id": 1,
            "expected_revision": 1,
            "add_tags": ["厚涂"],
            "create_missing": True,
            "default_group": artstyle.ART_STYLE_GROUP_NAME,
        },
    )
    assert res["isError"] is True
    assert "画风" in res["content"][0]["text"]


def test_tags_create_missing_default_off_and_capped(tmp_path):
    tool_schema = next(t for t in schemas.TOOLS if t["name"] == "update_work_tags")
    assert tool_schema["inputSchema"]["properties"]["create_missing"]["default"] is False

    with _make_lib(tmp_path, 1) as lib:
        n0 = len(meta.list_tags(lib))
        with pytest.raises(KeyError):
            artstyle.resolve_tag_ids(lib, ["不存在的标签"])
        with pytest.raises(KeyError):
            ipc.execute_core_action(
                lib,
                "update_tags",
                {"work_id": 1, "expected_revision": _rev(lib, 1), "add_tags": ["不存在的标签"]},
            )
        assert len(meta.list_tags(lib)) == n0

        # Proposal without create_missing defaults to False and fails
        st = proposals.ProposalStore(lib.path, lib.uuid)
        prop = st.add(
            "tags_update",
            [1],
            {"1": _rev(lib, 1)},
            "加标签",
            "测试默认值",
            {"work_id": 1, "add_tags": ["不会新建"]},
        )["proposal"]
        with pytest.raises(KeyError):
            proposals.apply_proposal(lib, st, prop["id"])
        assert len(meta.list_tags(lib)) == n0

        # Cap at 5 newly created tags: 6 rejected atomically (0 created)
        with pytest.raises(ValueError):
            ipc.execute_core_action(
                lib,
                "update_tags",
                {
                    "work_id": 1,
                    "expected_revision": _rev(lib, 1),
                    "add_tags": [f"新{i}" for i in range(6)],
                    "create_missing": True,
                    "default_group": "其他",
                },
            )
        assert len(meta.list_tags(lib)) == n0

        # >40 chars rejected
        with pytest.raises(ValueError):
            artstyle.resolve_tag_ids(lib, ["字" * 41], create_missing=True, default_group="其他")
        assert len(meta.list_tags(lib)) == n0

        # Blank tokens ignored, <=5 created cleanly
        ids = artstyle.resolve_tag_ids(lib, ["   ", "  标签A ", "标签B"], create_missing=True, default_group="其他")
        assert len(ids) == 2
        assert len(meta.list_tags(lib)) == n0 + 2

        res = ipc.execute_core_action(
            lib,
            "update_tags",
            {
                "work_id": 1,
                "expected_revision": _rev(lib, 1),
                "add_tags": ["新1", "新2", "新3", "新4", "新5"],
                "create_missing": True,
                "default_group": "其他",
            },
        )
        assert res["added_count"] == 5


def test_ai_write_log_records_before_after(tmp_path):
    with _make_lib(tmp_path, 2) as lib:
        path = lib.path
        lib.close()
        with store.open_library(path, readonly=True) as ro:
            assert ai_log.list_ai_writes(ro) == []

    with store.open_library(path, readonly=False) as lib:
        ipc.execute_core_action(lib, "set_shelf", {"work_id": 1, "category": "日系", "status": "在玩"})
        ipc.execute_core_action(
            lib,
            "update_tags",
            {
                "work_id": 1,
                "expected_revision": _rev(lib, 1),
                "add_tags": ["纯爱"],
                "create_missing": True,
                "default_group": "题材",
            },
            via="gui_ipc",
        )
        ipc.execute_core_action(
            lib,
            "update_notes",
            {"work_id": 1, "expected_revision": _rev(lib, 1), "notes": "第一版"},
        )
        ipc.execute_core_action(
            lib,
            "update_notes",
            {"work_id": 1, "expected_revision": _rev(lib, 1), "notes": "第二版"},
        )

        # Failed write must not leave log entry
        with pytest.raises(WriteConflict):
            ipc.execute_core_action(
                lib,
                "update_notes",
                {"work_id": 1, "expected_revision": 1, "notes": "冲突"},
            )

        rows = ai_log.list_ai_writes(lib, work_id=1)
        assert [r["action"] for r in rows] == ["update_notes", "update_notes", "update_tags", "set_shelf"]
        assert rows[0]["id"] > rows[-1]["id"]
        assert rows[0]["via"] == "direct_core"
        assert rows[2]["via"] == "gui_ipc"
        assert json.loads(rows[0]["before_json"])["notes"] == "第一版"
        assert json.loads(rows[0]["after_json"])["notes"] == "第二版"
        assert json.loads(rows[2]["before_json"])["tag_ids"] == []
        assert len(json.loads(rows[2]["after_json"])["tag_ids"]) == 1
        assert json.loads(rows[3]["before_json"]) == {"category": None, "status": None}
        assert json.loads(rows[3]["after_json"]) == {"category": "日系", "status": "在玩"}

        # Proposal applications also log with via='proposal'
        st = proposals.ProposalStore(lib.path, lib.uuid)
        p_notes = st.add(
            "notes_update",
            [2],
            {"2": _rev(lib, 2)},
            "提案备注",
            "测试日志",
            {"work_id": 2, "notes": "提案写的备注", "mode": "replace"},
        )["proposal"]
        proposals.apply_proposal(lib, st, p_notes["id"])
        p_art = st.add(
            "art_style_tags",
            [2],
            {"2": _rev(lib, 2)},
            "提案画风",
            "测试日志",
            {"items": [{"work_id": 2, "tags": ["厚涂"]}]},
        )["proposal"]
        proposals.apply_proposal(lib, st, p_art["id"])

        rows2 = ai_log.list_ai_writes(lib, work_id=2)
        assert [r["action"] for r in rows2] == ["proposal:art_style_tags", "proposal:notes_update"]
        assert all(r["via"] == "proposal" for r in rows2)
        assert json.loads(rows2[1]["after_json"])["notes"] == "提案写的备注"
        assert len(ai_log.list_ai_writes(lib, limit=2)) == 2


def test_ai_notes_limits(tmp_path):
    with _make_lib(tmp_path, 1) as lib:
        ipc.execute_core_action(
            lib, "update_notes", {"work_id": 1, "expected_revision": _rev(lib, 1), "notes": "原备注"}
        )
        with pytest.raises(ValueError, match="不允许用空内容清掉整段备注"):
            ipc.execute_core_action(
                lib,
                "update_notes",
                {"work_id": 1, "expected_revision": _rev(lib, 1), "notes": "", "mode": "replace"},
            )
        with pytest.raises(ValueError, match="不允许用空内容清掉整段备注"):
            ipc.execute_core_action(
                lib,
                "update_notes",
                {"work_id": 1, "expected_revision": _rev(lib, 1), "notes": "   ", "mode": "replace"},
            )
        with pytest.raises(ValueError, match="20000"):
            ipc.execute_core_action(
                lib,
                "update_notes",
                {"work_id": 1, "expected_revision": _rev(lib, 1), "notes": "字" * 20001},
            )
        with pytest.raises(ValueError, match="20000"):
            ipc.execute_core_action(
                lib,
                "update_notes",
                {"work_id": 1, "expected_revision": _rev(lib, 1), "notes": "字" * 19999, "mode": "append"},
            )
        assert repository.get_work(lib, 1).notes == "原备注"

        # Proposals also enforce limits
        st = proposals.ProposalStore(lib.path, lib.uuid)
        p_bad = st.add(
            "notes_update",
            [1],
            {"1": _rev(lib, 1)},
            "清空",
            "测试",
            {"work_id": 1, "notes": "", "mode": "replace"},
        )["proposal"]
        with pytest.raises(ValueError):
            proposals.apply_proposal(lib, st, p_bad["id"])
        assert repository.get_work(lib, 1).notes == "原备注"

        # Exactly 20000 chars succeeds via AI, and direct UI edit is unrestricted
        ipc.execute_core_action(
            lib, "update_notes", {"work_id": 1, "expected_revision": _rev(lib, 1), "notes": "字" * 20000}
        )
        repository.edit_work(lib, 1, _rev(lib, 1), notes="")
        assert repository.get_work(lib, 1).notes == ""


def test_proposal_limits(tmp_path):
    assert proposals.MAX_PENDING == 100
    assert proposals.MAX_PAYLOAD_BYTES == 65536
    assert proposals.MAX_SUMMARY_CHARS == 500
    assert proposals.MAX_REASON_CHARS == 2000

    with _make_lib(tmp_path, 1) as lib:
        st = proposals.ProposalStore(lib.path, lib.uuid)
        revs = {"1": _rev(lib, 1)}

        with pytest.raises(ValueError):
            st.add("notes_update", [1], revs, "s", "r", {"work_id": 1, "notes": "x", "pad": "字" * 22000})
        with pytest.raises(ValueError):
            st.add("notes_update", [1], revs, "s" * 501, "r", {"work_id": 1, "notes": "x"})
        with pytest.raises(ValueError):
            st.add("notes_update", [1], revs, "s", "r" * 2001, {"work_id": 1, "notes": "x"})
        assert not Path(st.path).exists()

        for i in range(100):
            st.add("notes_update", [1], revs, "s" * 500, "r" * 2000, {"work_id": 1, "notes": f"n{i}"})
        assert st.count_pending() == 100
        raw_before = Path(st.path).read_bytes()

        with pytest.raises(ValueError):
            st.add("notes_update", [1], revs, "s", "r", {"work_id": 1, "notes": "overflow"})
        assert st.count_pending() == 100
        assert Path(st.path).read_bytes() == raw_before


def test_organize_plan_drift_is_stale(tmp_path):
    src_root = tmp_path / "Src"
    g1 = src_root / "OldName"
    g1.mkdir(parents=True)
    (g1 / "game.exe").write_bytes(b"MZ" + b"\0" * 128)

    lib_path = tmp_path / "org.galdb"
    with store.create_library(str(lib_path)) as lib:
        with lib.transaction() as c:
            sid = c.execute(
                "INSERT INTO sources(path, path_key, label, added_at) VALUES(?,?,?,?)",
                (str(src_root), storage._key(str(src_root)), "", "2024-01-01"),
            ).lastrowid
            c.execute(
                "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                "VALUES(1, ?, 'Alpha', '', '', 0, '2024-01-01', '2024-01-01')",
                (str(uuid.uuid4()),),
            )
            c.execute(
                "INSERT INTO copies(id, work_id, source_id, kind, path, path_key, exe_relpath, size_bytes, availability, origin, added_at) "
                "VALUES(11, 1, ?, 'folder', ?, ?, 'game.exe', 130, 'ok', 'scan', '2024-01-01')",
                (sid, str(g1), storage._key(str(g1))),
            )
        shelf.set_category(lib, 1, "日系")

        st = proposals.ProposalStore(lib.path, lib.uuid)
        # Missing planned_moves -> failed
        p_missing = st.add(
            "storage_organize",
            [1],
            {"1": _rev(lib, 1)},
            "缺计划",
            "测试",
            {"copy_ids": [11]},
        )["proposal"]
        with pytest.raises(ValueError, match="planned_moves"):
            proposals.apply_proposal(lib, st, p_missing["id"])
        assert st.get(p_missing["id"])["status"] == "failed"

        # Build valid organize plan, then cause plan drift before applying
        plan = storage.plan_organize(lib, copy_ids=[11])
        assert len(plan.moves) == 1
        planned_moves = [{"copy_id": m.copy_id, "src": m.src, "dst": m.dst} for m in plan.moves]

        # Change category so organize target path changes without bumping works.revision
        shelf.set_category(lib, 1, "同人")
        p_drift = st.add(
            "storage_organize",
            [1],
            {"1": _rev(lib, 1)},
            "漂移计划",
            "测试",
            {"copy_ids": [11], "planned_moves": planned_moves},
        )["proposal"]
        with pytest.raises(WriteConflict, match="一致"):
            proposals.apply_proposal(lib, st, p_drift["id"])
        assert st.get(p_drift["id"])["status"] == "stale"
        assert g1.is_dir() and (g1 / "game.exe").is_file()


def test_rec_index_matches_direct(tmp_path):
    with _make_lib(tmp_path, 4) as lib:
        with lib.transaction() as c:
            c.execute("UPDATE works SET title='Alpha Tale', developer='MakerA' WHERE id=1")
            c.execute("UPDATE works SET title='Beta Story', developer='MakerB' WHERE id=2")
            c.execute("UPDATE works SET title='Gamma Side', developer='' WHERE id=3")
            c.execute("UPDATE works SET title='Hidden Secret', hidden=1 WHERE id=4")

        gid = _other_gid(lib)
        b1 = meta.create_brand(lib, "BrandOne", aliases=("MakerA", "B1Alias"))
        b2 = meta.create_brand(lib, "BrandTwo")
        t1 = meta.create_tag(lib, "纯爱", gid)
        t2 = meta.create_tag(lib, "校园", gid)
        t3 = meta.create_tag(lib, "悬疑", gid)

        meta.set_work_meta(lib, 1, _rev(lib, 1), [b1], [t1, t2])
        meta.set_work_meta(lib, 2, _rev(lib, 2), [b2], [t2, t3])
        meta.set_work_meta(lib, 3, _rev(lib, 3), [], [t1, t3])
        meta.set_work_meta(lib, 4, _rev(lib, 4), [b1], [t1])

        with lib.transaction() as c:
            c.execute("INSERT INTO external_links(work_id, site, site_id, bound_at) VALUES(1, 'vndb', 'v10', '2024-01-01')")
            c.execute("INSERT INTO brand_links(brand_id, site, site_id) VALUES(?, 'vndb', 'p10')", (b1,))

        recommend.set_brand_follow(lib, b1, True)
        recommend.set_feedback(lib, "vndb", "v99", "dismissed")
        recommend.set_feedback(lib, "vndb", "v20", "wishlist")

        cache = DC.DiscoverCache(lib.path, lib.uuid, readonly=False)
        cache.upsert_items(
            [
                CatalogEntry(
                    site="vndb",
                    site_id="v20",
                    url="https://vndb.org/v20",
                    title="Ext Shared",
                    release_date="2025-02-01",
                    brands=(CatalogBrand(brand_site_id="p10", brand_name="BrandOne", brand_key="brandone"),),
                    tags=(CatalogTag(tag_key=meta.name_key("纯爱"), tag_text="纯爱", weight=1.0),),
                ),
                CatalogEntry(
                    site="dlsite",
                    site_id="RJ20",
                    url="https://dlsite.com/RJ20",
                    title="Ext Shared",
                    release_date="2025-02-01",
                    brands=(CatalogBrand(brand_site_id=None, brand_name="B1Alias", brand_key=meta.name_key("B1Alias")),),
                    tags=(CatalogTag(tag_key=meta.name_key("校园"), tag_text="校园", weight=1.0),),
                ),
                CatalogEntry(
                    site="vndb",
                    site_id="v99",
                    url="https://vndb.org/v99",
                    title="Dismissed Work",
                    release_date="2025-03-01",
                    brands=(CatalogBrand(brand_site_id="p10", brand_name="BrandOne", brand_key="brandone"),),
                    tags=(CatalogTag(tag_key=meta.name_key("纯爱"), tag_text="纯爱", weight=1.0),),
                ),
            ]
        )
        cache.upsert_relations(
            [CatalogRelation(src_site="vndb", src_site_id="v10", dst_site="vndb", dst_site_id="v20", kind="sequel", weight=1.0)]
        )

        works = repository.list_works(lib, include_hidden=True)
        metas = meta.list_work_meta(lib)
        brands = {b.id: b for b in meta.list_brands(lib)}
        tags = {t.id: t for t in meta.list_tags(lib)}
        infos = {w.id: binding.get_info(lib, w.id) for w in works}
        links = binding.list_links(lib)
        snap = recommend.load_discover_snapshot(lib)

        idx = recommend.build_rec_index(works, metas, brands, tags, infos, links, snap)
        for wid in (1, 2, 3, 4, 999):
            for scope in ("all", "local", "external"):
                direct = recommend.recommend_for_work(wid, works, metas, brands, tags, infos, links, snap, scope=scope, limit=12)
                indexed = recommend.recommend_for_work(wid, works, metas, brands, tags, infos, links, snap, scope=scope, limit=12, index=idx)
                assert indexed == direct
            assert recommend.same_brand_works(wid, works, metas, brands, tags, infos, links, snap, index=idx) == \
                   recommend.same_brand_works(wid, works, metas, brands, tags, infos, links, snap)

        ov = recommend.brand_overview(idx)
        assert set(ov) == set(brands)
        for bid in brands:
            assert ov[bid] == recommend.works_for_brand(bid, works, metas, brands, tags, infos, links, snap)
