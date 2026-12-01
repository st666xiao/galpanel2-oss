"""Phase 1 core tests: offline TF-IDF recommendations, brand follows, feedback, and merge."""
from pathlib import Path
import sqlite3
import uuid

import pytest

from galpanel2.core import meta as M, recommend as REC, repository as R, store
from test_p2_core import v1


def _add_work(lib, title: str, developer: str = "", hidden: bool = False) -> int:
    with lib.transaction() as c:
        cur = c.execute(
            "INSERT INTO works(uuid,title,developer,hidden,added_at,updated_at) VALUES(?,?,?,?,?,?)",
            (str(uuid.uuid4()), title, developer, int(hidden), "2024-01-01T00:00:00Z", "2024-01-01T00:00:00Z"),
        )
        return cur.lastrowid


def test_readonly_and_schema_version_stay_v6(lib, tmp_path):
    before = Path(lib.path).read_bytes()
    with store.open_library(lib.path, readonly=True) as ro:
        assert ro.schema_version == 6
        assert REC.list_brand_follows(ro) == {}
        assert REC.list_feedback(ro) == {}
        snap = REC.load_discover_snapshot(ro)
        assert snap.follows == {} and snap.feedback == {}
        with pytest.raises(ValueError, match="read-only"):
            REC.set_brand_follow(ro, 1, True)
        with pytest.raises(ValueError, match="read-only"):
            REC.set_feedback(ro, "vndb", "v1", "wishlist")
    assert Path(lib.path).read_bytes() == before
    with sqlite3.connect(lib.path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 6


def test_brand_follow_feedback_and_merge_brands(lib):
    b1 = M.create_brand(lib, "BrandOne")
    b2 = M.create_brand(lib, "BrandTwo")
    b3 = M.create_brand(lib, "BrandThree")

    with pytest.raises(KeyError):
        REC.set_brand_follow(lib, 9999, True)

    REC.set_brand_follow(lib, b1, True)
    REC.set_brand_follow(lib, b2, True)
    follows = REC.list_brand_follows(lib)
    assert set(follows) == {b1, b2}
    assert follows[b1].last_seen_at == follows[b1].followed_at

    with lib.transaction() as c:
        c.execute(
            "UPDATE brand_follows SET followed_at=?, last_seen_at=? WHERE brand_id=?",
            ("2020-01-01T00:00:00Z", "2020-01-02T00:00:00Z", b1),
        )
        c.execute(
            "UPDATE brand_follows SET followed_at=?, last_seen_at=? WHERE brand_id=?",
            ("2021-01-01T00:00:00Z", "2023-05-01T00:00:00Z", b2),
        )

    # Merging b1 -> b2 keeps earliest followed_at and latest last_seen_at.
    M.merge_brands(lib, b1, b2)
    merged = REC.list_brand_follows(lib)
    assert set(merged) == {b2}
    assert merged[b2].followed_at == "2020-01-01T00:00:00Z"
    assert merged[b2].last_seen_at == "2023-05-01T00:00:00Z"

    # Merging followed b2 into unfollowed b3 transfers the follow row.
    M.merge_brands(lib, b2, b3)
    merged2 = REC.list_brand_follows(lib)
    assert set(merged2) == {b3}

    REC.mark_brand_seen(lib, b3)
    assert REC.list_brand_follows(lib)[b3].last_seen_at > "2023-05-01T00:00:00Z"

    REC.set_brand_follow(lib, b3, False)
    assert REC.list_brand_follows(lib) == {}

    # Feedback CRUD and validation
    with pytest.raises(ValueError):
        REC.set_feedback(lib, "unknown", "x1", "wishlist")
    with pytest.raises(ValueError):
        REC.set_feedback(lib, "dlsite", "RJ1", "bad")
    REC.set_feedback(lib, "dlsite", "RJ123456", "wishlist")
    REC.set_feedback(lib, "vndb", "v99", "dismissed")
    fb = REC.list_feedback(lib)
    assert fb[("dlsite", "RJ123456")].state == "wishlist"
    assert fb[("vndb", "v99")].state == "dismissed"
    REC.set_feedback(lib, "dlsite", "RJ123456", None)
    assert ("dlsite", "RJ123456") not in REC.list_feedback(lib)


def test_old_library_v1_readonly_discover_snapshot(tmp_path):
    p = v1(tmp_path)
    with store.open_library(str(p), readonly=True) as ro:
        assert REC.list_brand_follows(ro) == {}
        snap = REC.load_discover_snapshot(ro)
        assert snap.brand_links == {} and snap.work_source_tags == {}


def test_tfidf_distinguishing_tags_and_group_weights_outrank_generic(lib):
    # Target work: ADV (generic, appears everywhere) + NTR + 人妻 (rare, group 4)
    b_target = M.create_brand(lib, "TargetBrand")
    b_other = M.create_brand(lib, "OtherBrand")
    t_adv = M.create_tag(lib, "ADV", 3)        # system (0.85), appears on all works
    t_ntr = M.create_tag(lib, "NTR", 4)        # H content (1.35), rare
    t_wife = M.create_tag(lib, "人妻", 4)      # H content (1.35), rare
    t_school = M.create_tag(lib, "校园", 1)    # theme (1.15)
    t_other = M.create_tag(lib, "纯爱", 1)

    w_target = _add_work(lib, "目标作")
    w_match = _add_work(lib, "高匹配作")
    w_generic = _add_work(lib, "泛标签作")
    w_brand_only = _add_work(lib, "同厂商其他")
    w_hidden = _add_work(lib, "隐藏作", hidden=True)
    extra_works = [_add_work(lib, f"背景作{i}") for i in range(6)]

    M.set_work_meta(lib, w_target, 1, [b_target], [t_adv, t_ntr, t_wife])
    M.set_work_meta(lib, w_match, 1, [b_other], [t_adv, t_ntr, t_wife])
    M.set_work_meta(lib, w_generic, 1, [b_other], [t_adv, t_school, t_other])
    M.set_work_meta(lib, w_brand_only, 1, [b_target], [t_school])
    M.set_work_meta(lib, w_hidden, 1, [b_target], [t_adv, t_ntr, t_wife])
    for ew in extra_works:
        M.set_work_meta(lib, ew, 1, [b_other], [t_adv, t_other])

    works = R.list_works(lib, include_hidden=True)
    metas = M.list_work_meta(lib)
    brands = M.list_brands(lib)
    tags = M.list_tags(lib)
    snap = REC.load_discover_snapshot(lib)

    recs = REC.recommend_for_work(w_target, works, metas, brands, tags, {}, {}, snap, scope="all", limit=12)
    rec_ids = [r.work_id for r in recs]
    assert w_hidden not in rec_ids
    assert w_target not in rec_ids
    assert rec_ids[0] == w_match
    assert recs[0].score > recs[1].score
    assert "NTR" in recs[0].reasons and "人妻" in recs[0].reasons

    # Same-brand work appears both in recommendations (via brand boost) and same_brand_works
    assert w_brand_only in rec_ids
    sb = REC.same_brand_works(w_target, works, metas, brands, tags, {}, {}, snap)
    assert [r.work_id for r in sb] == [w_brand_only]
    assert sb[0].same_brand and "同厂商" in sb[0].reasons

    local_ids, ext_items = REC.works_for_brand(b_target, works, metas, brands, tags, {}, {}, snap)
    assert set(local_ids) == {w_target, w_brand_only}
    assert ext_items == []
