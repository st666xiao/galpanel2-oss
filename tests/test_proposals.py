"""Tests for AI proposals sidecar store, staleness detection, and core execution."""
from __future__ import annotations

import json
from pathlib import Path
import uuid

import pytest

from galpanel2.core import artstyle, meta, proposals, repository, shelf, storage, store
from galpanel2.core.domain import WriteConflict


def _make_sample_lib(tmp_path: Path):
    src_root = tmp_path / "Games"
    g1 = src_root / "Alpha Game"
    g2 = src_root / "Alpha Game Copy"
    g1.mkdir(parents=True)
    g2.mkdir(parents=True)
    (g1 / "game.exe").write_bytes(b"MZ" + b"\0" * 1024)
    (g2 / "game.exe").write_bytes(b"MZ" + b"\0" * 1024)

    cold_root = tmp_path / "Cold" / "Games"
    cold_root.mkdir(parents=True)

    lib_path = tmp_path / "prop.galdb"
    with store.create_library(str(lib_path)) as lib:
        sid = repository.add_source(lib, str(src_root))
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                "VALUES(1, ?, 'Alpha v1.0', 'Studio', '', 0, '2024-01-01', '2024-01-01')",
                (str(uuid.uuid4()),),
            )
            c.execute(
                "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                "VALUES(2, ?, 'Alpha Duplicate', 'Studio', 'extra memo', 0, '2024-01-01', '2024-01-01')",
                (str(uuid.uuid4()),),
            )
            c.execute(
                "INSERT INTO copies(id, work_id, source_id, kind, path, path_key, exe_relpath, size_bytes, availability, origin, added_at) "
                "VALUES(11, 1, ?, 'folder', ?, ?, 'game.exe', 1026, 'ok', 'scan', '2024-01-01')",
                (sid, str(g1), str(g1).casefold()),
            )
            c.execute(
                "INSERT INTO copies(id, work_id, source_id, kind, path, path_key, exe_relpath, size_bytes, availability, origin, added_at) "
                "VALUES(12, 2, ?, 'folder', ?, ?, 'game.exe', 1026, 'ok', 'scan', '2024-01-01')",
                (sid, str(g2), str(g2).casefold()),
            )
        lib_uuid = lib.uuid
    return lib_path, lib_uuid, g1, g2, cold_root


def test_proposal_store_crud_dedup_uuid_and_forbidden_kinds(tmp_path):
    lib_path, lib_uuid, *_ = _make_sample_lib(tmp_path)
    pstore = proposals.ProposalStore(str(lib_path), lib_uuid)

    with pytest.raises(ValueError, match="forbidden"):
        pstore.add("delete_files", [1], {"1": 1}, "bad", "bad", {})

    r1 = pstore.add(
        "retitle",
        [1],
        {"1": 1},
        "改名为 Alpha",
        "去掉版本号",
        {"items": [{"work_id": 1, "new_title": "Alpha"}]},
        confidence=0.95,
    )
    assert r1["deduplicated"] is False
    pid = r1["proposal"]["id"]

    # Duplicate payload updates existing pending proposal instead of creating another
    r2 = pstore.add(
        "retitle",
        [1],
        {"1": 1},
        "改名为 Alpha（更新）",
        "去掉版本号",
        {"items": [{"work_id": 1, "new_title": "Alpha"}]},
        confidence=0.98,
    )
    assert r2["deduplicated"] is True
    assert r2["proposal"]["id"] == pid
    assert pstore.count_pending() == 1

    # Different library UUID is rejected
    wrong_store = proposals.ProposalStore(str(lib_path), str(uuid.uuid4()))
    with pytest.raises(ValueError, match="UUID"):
        wrong_store.load()

    cancelled = pstore.cancel(pid, "no longer needed")
    assert cancelled["status"] == "cancelled"
    assert pstore.count_pending() == 0

    with pytest.raises(ValueError):
        pstore.cancel(pid)


def test_apply_art_style_retitle_merge_remove_and_staleness(tmp_path):
    lib_path, lib_uuid, g1, g2, _ = _make_sample_lib(tmp_path)
    pstore = proposals.ProposalStore(str(lib_path), lib_uuid)

    p_art = pstore.add(
        "art_style_tags",
        [1],
        {"1": 1},
        "标记画风：厚涂",
        "视觉特征符合厚涂风格",
        {"items": [{"work_id": 1, "tags": ["厚涂", "高饱和鲜艳"]}]},
    )["proposal"]

    p_retitle = pstore.add(
        "retitle",
        [1],
        {"1": 1},
        "清洗标题",
        "去除版本号",
        {"items": [{"work_id": 1, "new_title": "Alpha"}]},
    )["proposal"]

    with store.open_library(str(lib_path)) as lib:
        res_art = proposals.apply_proposal(lib, pstore, p_art["id"])
        assert res_art["updated"] == 1
        assert {t.name for t in artstyle.list_art_style_tags(lib)} == {"厚涂", "高饱和鲜艳"}
        assert repository.get_work(lib, 1).revision == 2

        # p_retitle had base_revisions={"1": 1} -> now stale, and stale proposals can never be applied!
        with pytest.raises(WriteConflict):
            proposals.apply_proposal(lib, pstore, p_retitle["id"])
        assert pstore.get(p_retitle["id"])["status"] == "stale"
        with pytest.raises(ValueError, match="cannot be applied"):
            proposals.apply_proposal(lib, pstore, p_retitle["id"])
        assert repository.get_work(lib, 1).title == "Alpha v1.0"

        # Re-submitting with current revision succeeds and creates backup
        p_retitle_fresh = pstore.add(
            "retitle",
            [1],
            {"1": repository.get_work(lib, 1).revision},
            "清洗标题（重新提交）",
            "去除版本号",
            {"items": [{"work_id": 1, "new_title": "Alpha"}]},
        )["proposal"]
        res_retitle = proposals.apply_proposal(lib, pstore, p_retitle_fresh["id"])
        assert res_retitle["changed"] == 1
        assert Path(res_retitle["backup"]).is_file()
        assert repository.get_work(lib, 1).title == "Alpha"

        # Merge work 2 into work 1
        r1 = repository.get_work(lib, 1).revision
        r2 = repository.get_work(lib, 2).revision
        p_merge = pstore.add(
            "merge_works",
            [1, 2],
            {"1": r1, "2": r2},
            "合并重复作品",
            "同目录同游戏",
            {"keep_id": 1, "other_ids": [2]},
        )["proposal"]
        proposals.apply_proposal(lib, pstore, p_merge["id"])
        assert len(repository.list_works(lib)) == 1
        assert "extra memo" in repository.get_work(lib, 1).notes

        # Remove from library never deletes disk files
        r1_after = repository.get_work(lib, 1).revision
        p_rm = pstore.add(
            "remove_from_library",
            [1],
            {"1": r1_after},
            "移出书架记录",
            "测试移除",
            {"work_ids": [1], "ignore": True},
        )["proposal"]
        proposals.apply_proposal(lib, pstore, p_rm["id"])
        assert repository.list_works(lib) == []
        assert g1.is_dir() and (g1 / "game.exe").is_file()
        assert g2.is_dir() and (g2 / "game.exe").is_file()


def test_apply_storage_move_proposal(tmp_path):
    lib_path, lib_uuid, g1, g2, cold_root = _make_sample_lib(tmp_path)
    pstore = proposals.ProposalStore(str(lib_path), lib_uuid)

    with store.open_library(str(lib_path)) as lib:
        shelf.set_category(lib, 1, "日系")
        moves = storage.plan_moves(lib, [11], "cold", cold_root=str(cold_root))
        planned = [{"copy_id": m.copy_id, "src": m.src, "dst": m.dst} for m in moves]

        # Mismatched cold_root_allowed fails before moving anything
        p_bad_cold = pstore.add(
            "storage_move",
            [1],
            {"1": 1},
            "错误冷藏目录",
            "测试目录校验",
            {"action": "cold", "copy_ids": [11], "cold_root": str(cold_root), "planned_moves": planned},
        )["proposal"]
        with pytest.raises(ValueError, match="冷藏目录"):
            proposals.apply_proposal(lib, pstore, p_bad_cold["id"], cold_root_allowed=str(tmp_path / "OtherCold"))
        assert pstore.get(p_bad_cold["id"])["status"] == "failed"
        assert g1.is_dir()

        # Mismatched planned_moves becomes stale and does not move
        p_bad_plan = pstore.add(
            "storage_move",
            [1],
            {"1": 1},
            "计划不一致",
            "测试计划校验",
            {
                "action": "cold",
                "copy_ids": [11],
                "cold_root": str(cold_root),
                "planned_moves": [{"copy_id": 11, "src": str(g1), "dst": str(cold_root / "Other")}],
            },
        )["proposal"]
        with pytest.raises(WriteConflict, match="一致"):
            proposals.apply_proposal(lib, pstore, p_bad_plan["id"], cold_root_allowed=str(cold_root))
        assert pstore.get(p_bad_plan["id"])["status"] == "stale"
        assert g1.is_dir()

        p_move = pstore.add(
            "storage_move",
            [1],
            {"1": 1},
            "冷藏 Alpha 到 Cold 目录",
            "释放常用盘空间",
            {"action": "cold", "copy_ids": [11], "cold_root": str(cold_root), "planned_moves": planned},
        )["proposal"]
        res = proposals.apply_proposal(lib, pstore, p_move["id"], cold_root_allowed=str(cold_root))
        assert res["moved_copy_ids"] == [11]
        st = storage.list_storage(lib)[11]
        assert st.location == "冷藏"
        assert Path(st.path).is_dir() and (Path(st.path) / "game.exe").is_file()
        assert not g1.exists()


def test_bind_metadata_and_cli_proposals(tmp_path, monkeypatch):
    import subprocess
    import sys

    lib_path, lib_uuid, *_ = _make_sample_lib(tmp_path)
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "method": "POST",
                        "url_prefix": "https://api.vndb.org/kana/vn",
                        "json": {
                            "results": [
                                {
                                    "id": "v900",
                                    "title": "Alpha Official",
                                    "alttitle": "Alpha Official",
                                    "titles": [{"lang": "zh-Hans", "title": "阿尔法"}],
                                    "released": "2024-03-15",
                                    "description": "Official summary",
                                    "image": None,
                                    "developers": [],
                                    "tags": [],
                                }
                            ]
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GALPANEL2_FAKE_SITES", str(rules_file))

    pstore = proposals.ProposalStore(str(lib_path), lib_uuid)
    p_bind = pstore.add(
        "bind_metadata",
        [1],
        {"1": 1},
        "绑定 Alpha 到 VNDB",
        "标题与发售日匹配",
        {"work_id": 1, "ref": "v900", "title_choice": "translated", "download_cover": False},
    )["proposal"]
    p_reject = pstore.add(
        "retitle",
        [2],
        {"2": 1},
        "不需要的改名",
        "测试拒绝",
        {"items": [{"work_id": 2, "new_title": "Nope"}]},
    )["proposal"]

    list_proc = subprocess.run(
        [sys.executable, "-m", "galpanel2.core", "proposals", str(lib_path), "list"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert list_proc.returncode == 0
    assert json.loads(list_proc.stdout)["pending_count"] == 2

    apply_proc = subprocess.run(
        [sys.executable, "-m", "galpanel2.core", "proposals", str(lib_path), "apply", p_bind["id"]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert apply_proc.returncode == 0, apply_proc.stdout + apply_proc.stderr
    assert json.loads(apply_proc.stdout)["site_id"] == "v900"

    reject_proc = subprocess.run(
        [sys.executable, "-m", "galpanel2.core", "proposals", str(lib_path), "reject", p_reject["id"], "--note", "no"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert reject_proc.returncode == 0
    assert json.loads(reject_proc.stdout)["status"] == "rejected"
    assert pstore.count_pending() == 0

