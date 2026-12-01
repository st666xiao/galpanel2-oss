"""Tests for artstyle, player taste profile, query_works, work detail, and storage summary."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import uuid

import pytest

from galpanel2.core import artstyle, binding, meta, play, profile, records, repository, shelf, storage, store

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-cover-data-for-testing"


def _setup_rich_library(tmp_path: Path):
    lib_path = tmp_path / "profile.galdb"
    covers_dir = Path(str(lib_path) + ".covers")
    covers_dir.mkdir(parents=True, exist_ok=True)
    cover_src = tmp_path / "cover_src.png"
    cover_src.write_bytes(PNG_BYTES)

    old_utc = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_day = datetime.now().astimezone().date().isoformat()
    recent_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with store.create_library(str(lib_path)) as lib:
        with lib.transaction() as c:
            for wid, title, hidden, dev, notes in (
                (1, "Sakura Story", 0, "YuzuSoft", "favorite heroine route"),
                (2, "Dark Dungeon", 0, "BlackBox", "dropped mid route"),
                (3, "Archive Unpacked Pending", 0, "Indies", "backlog"),
                (4, "Secret Hidden Game", 1, "HiddenDev", "hidden"),
            ):
                c.execute(
                    "INSERT INTO works(id, uuid, title, developer, notes, hidden, added_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (wid, str(uuid.uuid4()), title, dev, notes, hidden, "2024-01-01T00:00:00Z", "2024-01-01T00:00:00Z"),
                )
            # Copies across D: (common), G: (cold), folder, archive
            c.execute(
                "INSERT INTO copies(id, work_id, source_id, kind, path, path_key, exe_relpath, size_bytes, availability, origin, added_at) "
                "VALUES(10, 1, NULL, 'folder', 'D:\\Games\\Sakura Story', 'd:\\games\\sakura story', 'game.exe', ?, 'ok', 'scan', '2024-01-01')",
                (5 * storage.GIB,),
            )
            c.execute(
                "INSERT INTO copies(id, work_id, source_id, kind, path, path_key, exe_relpath, size_bytes, availability, origin, added_at) "
                "VALUES(20, 2, NULL, 'folder', 'D:\\Games\\Dark Dungeon', 'd:\\games\\dark dungeon', 'game.exe', ?, 'ok', 'scan', '2024-01-01')",
                (3 * storage.GIB,),
            )
            c.execute(
                "INSERT INTO copies(id, work_id, source_id, kind, path, path_key, exe_relpath, size_bytes, availability, origin, added_at) "
                "VALUES(30, 3, NULL, 'archive', 'G:\\冷藏\\Games\\Archive.7z', 'g:\\冷藏\\games\\archive.7z', NULL, ?, 'ok', 'scan', '2024-01-01')",
                (2 * storage.GIB,),
            )
            c.execute(storage._CREATE_SQL)
            c.execute(
                "INSERT INTO copy_storage(copy_id, state, home_path, updated_at) VALUES(30, '冷藏', 'D:\\Games\\Archive.7z', '2024-02-01')"
            )

        shelf.set_category(lib, 1, "日系")
        shelf.set_status(lib, 1, "玩过")
        shelf.set_category(lib, 2, "同人")
        shelf.set_status(lib, 2, "不玩了")
        shelf.set_category(lib, 3, "同人")
        shelf.set_status(lib, 3, "想玩")

        b_yuzu = meta.create_brand(lib, "ゆずソフト", ["YuzuSoft"])
        b_black = meta.create_brand(lib, "BlackBox")
        t_pure = meta.create_tag(lib, "纯爱", 1)
        t_gore = meta.create_tag(lib, "猎奇", 4)
        t_ntr = meta.create_tag(lib, "NTR", 4)
        meta.set_work_meta(lib, 1, 1, [b_yuzu], [t_pure])
        meta.set_work_meta(lib, 2, 1, [b_black], [t_gore])
        meta.set_work_meta(lib, 3, 1, [b_yuzu], [t_pure])
        binding.block_tags(lib, 1, [t_ntr])

        # Cover for work 1
        repository.set_cover(lib, 1, 2, str(cover_src))

        # Bind work 1 to VNDB and store a huge snapshot that must NOT leak into detail
        rec = records.Record(
            site="vndb",
            site_id="v1234",
            url="https://vndb.org/v1234",
            title="サクラの物語",
            translated_title="樱花物语",
            alt_titles=("Sakura",),
            brands=(),
            release_date="2023-06-30",
            summary="A" * 3000,
            cover_url=None,
            tags=(),
            skipped_tags=0,
            extra="",
            complete=True,
            payload='{"huge_raw_snapshot": "' + ("Z" * 10000) + '"}',
        )
        binding.apply_bind(lib, 1, 3, rec)

        # Play sessions: work 1 played 10h recently; work 2 played 1h long ago
        sid1 = play.start_session(lib, 1, 10, local_day=recent_day)
        play.end_session(lib, sid1, 36000, "exited")
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO play_sessions(work_id, copy_id, kind, state, local_day, started_at, last_beat_at, ended_at, seconds, end_reason) "
                "VALUES(2, 20, 'tracked', 'closed', '2024-01-10', ?, ?, ?, 3600, 'exited')",
                (old_utc, old_utc, old_utc),
            )
            # Mark work 1 last played recently for recent_activity
            c.execute("UPDATE play_sessions SET started_at=?, ended_at=? WHERE id=?", (recent_utc, recent_utc, sid1))

    return lib_path


def test_artstyle_group_lazy_creation_and_idempotency(tmp_path):
    lib_path = _setup_rich_library(tmp_path)
    with store.open_library(str(lib_path), readonly=True) as ro:
        assert [g.name for g in meta.list_tag_groups(ro)] == ["题材", "角色", "系统", "H 内容", "其他"]
        assert artstyle.find_art_style_group(ro) is None
        assert artstyle.list_art_style_tags(ro) == []
        cand = artstyle.list_works_needing_art_style(ro, only_with_cover=False)
        assert cand["art_style_group_exists"] is False
        assert cand["total"] == 3
        assert len(meta.list_tag_groups(ro)) == 5

    with store.open_library(str(lib_path)) as rw:
        g1 = artstyle.ensure_art_style_group(rw)
        g2 = artstyle.ensure_art_style_group(rw)
        assert g1 == g2
        assert g1.name == "画风" and g1.position == 6
        # Reuses existing tag in another group if name_key collides, creates new in 画风 otherwise
        ids = artstyle.ensure_art_style_tags(rw, ["赛璐璐", "赛璐璐", "纯爱", "现代萌系"])
        assert len(ids) == 3
        art_tags = artstyle.list_art_style_tags(rw)
        assert {t.name for t in art_tags} == {"赛璐璐", "现代萌系"}
        # Attach art style tag to work 1
        wm = meta.list_work_meta(rw)[1]
        rev = repository.get_work(rw, 1).revision
        meta.set_work_meta(rw, 1, rev, wm.brand_ids, [*wm.tag_ids, ids[0]])
        cand_after = artstyle.list_works_needing_art_style(rw, only_with_cover=False)
        assert {it["work_id"] for it in cand_after["items"]} == {2, 3}


def test_taste_profile_weights_and_distributions(tmp_path):
    lib_path = _setup_rich_library(tmp_path)
    with store.open_library(str(lib_path)) as rw:
        t_ids = artstyle.ensure_art_style_tags(rw, ["柔和粉彩"])
        wm = meta.list_work_meta(rw)[1]
        meta.set_work_meta(rw, 1, repository.get_work(rw, 1).revision, wm.brand_ids, [*wm.tag_ids, *t_ids])

    with store.open_library(str(lib_path), readonly=True) as ro:
        prof = profile.get_taste_profile(ro)

    assert prof["library_stats"]["works_count"] == 3
    assert prof["library_stats"]["bound_count"] == 1
    assert prof["library_stats"]["art_style_tagged_works"] == 1
    assert prof["distributions"]["by_category"] == {"日系": 1, "同人": 2}
    assert prof["distributions"]["by_status"] == {"玩过": 1, "不玩了": 1, "想玩": 1}
    assert prof["distributions"]["by_drive"]["D:"]["copy_count"] == 2
    assert prof["distributions"]["by_drive"]["G:"]["copy_count"] == 1
    assert prof["distributions"]["by_location"]["冷藏"]["copy_count"] == 1

    pos_names = [t["name"] for t in prof["positive_tags"]]
    neg_names = [t["name"] for t in prof["negative_tags"]]
    assert "纯爱" in pos_names
    assert "柔和粉彩" in pos_names
    assert "猎奇" in neg_names and "NTR" in neg_names
    assert "猎奇" not in pos_names
    assert prof["art_style_distribution"][0]["name"] == "柔和粉彩"
    assert prof["top_brands"][0]["name"] == "ゆずソフト"
    assert prof["recent_activity"]["recent_play_hours"] == 10.0


def test_query_works_filters_and_pagination(tmp_path):
    lib_path = _setup_rich_library(tmp_path)
    with store.open_library(str(lib_path), readonly=True) as ro:
        # Alias brand lookup
        res = profile.query_works(ro, brands_in=["YuzuSoft"], tags_in=["纯爱"], sort_by="size", sort_order="desc")
        assert res["total"] == 2
        assert [it["work_id"] for it in res["items"]] == [1, 3]

        # Keyword matches alt title / notes / brand
        kw_res = profile.query_works(ro, keyword="樱花物语")
        assert [it["work_id"] for it in kw_res["items"]] == [1]

        # Drive + location + size filter
        drv_res = profile.query_works(ro, drive="d", locations=["常用"], min_size_gb=4.0)
        assert [it["work_id"] for it in drv_res["items"]] == [1]

        # Unknown positive tag returns empty cleanly
        empty_res = profile.query_works(ro, tags_in=["根本不存在的标签"])
        assert empty_res["total"] == 0 and empty_res["items"] == []

        # Pagination
        p1 = profile.query_works(ro, sort_by="id", sort_order="asc", limit=2, offset=0)
        p2 = profile.query_works(ro, sort_by="id", sort_order="asc", limit=2, offset=2)
        assert len(p1["items"]) == 2 and p1["has_more"] is True
        assert [it["work_id"] for it in p2["items"]] == [3] and p2["has_more"] is False


def test_work_detail_truncation_and_storage_summary(tmp_path):
    lib_path = _setup_rich_library(tmp_path)
    with store.open_library(str(lib_path), readonly=True) as ro:
        detail = profile.get_work_detail(ro, 1, summary_max_chars=120)
        assert detail["summary_truncated"] is True
        assert len(detail["summary"]) == 121
        assert "huge_raw_snapshot" not in str(detail)
        assert detail["links"] == [{"site": "vndb", "site_id": "v1234", "url": "https://vndb.org/v1234"}]
        assert detail["cover"] == {"has_cover": True, "cover_source": None}
        assert len(detail["recent_sessions"]) == 1

        summary = profile.get_tidy_and_storage_summary(ro, cold_candidate_min_gb=2.5, cold_candidate_inactive_days=60)
        # Both work 1 (status=玩过, 5GB, 常用) and work 2 (status=不玩了, 3GB, 常用) qualify as cold candidates
        cand_ids = {c["work_id"] for c in summary["storage_overview"]["cold_candidates"]}
        assert cand_ids == {1, 2}
        assert summary["storage_overview"]["archives_count"] == 1
        assert summary["tidy_overview"]["unbound_count"] == 2


def test_read_cover_image_blocks_path_traversal(tmp_path):
    lib_path = _setup_rich_library(tmp_path)
    outside = tmp_path / "secret.png"
    outside.write_bytes(PNG_BYTES)

    with store.open_library(str(lib_path), readonly=True) as ro:
        data, mime = artstyle.read_cover_image(ro, 1)
        assert data == PNG_BYTES and mime == "image/png"
        assert artstyle.read_cover_image(ro, 2) is None

    # Inject a malicious cover path escaping .covers directory
    digest = hashlib.sha256(PNG_BYTES).hexdigest()
    with store.open_library(str(lib_path)) as rw, rw.transaction() as c:
        c.execute(
            "INSERT INTO covers(work_id, file_name, sha256, origin) VALUES(2, ?, ?, 'user')",
            (str(Path("..") / "secret.png"), digest),
        )

    with store.open_library(str(lib_path), readonly=True) as ro:
        with pytest.raises(ValueError, match="escapes"):
            artstyle.read_cover_image(ro, 2)
