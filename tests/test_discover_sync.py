"""Phase 2 tests: site discovery parsers, proxy config, incremental sync, fusion recs, CLI."""
import json
from pathlib import Path
import uuid

import pytest

from galpanel2.core import (
    binding as B,
    discover_cache as DC,
    discover_sync as DS,
    meta as M,
    recommend as REC,
    records as R,
    repository as repo,
    sites as S,
    store,
)
from galpanel2.core.domain import Cancelled, SiteUnreachable
from test_m2_core import Clock

PNG = b"\x89PNG\r\n\x1a\n" + b"thumb-png-data"


def _make_lib(tmp_path):
    path = tmp_path / "sync.galdb"
    with store.create_library(str(path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,hidden,added_at,updated_at) "
                "VALUES(1,?,'宿りし乙女','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,hidden,added_at,updated_at) "
                "VALUES(2,?,'既入庫作','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )
        rec = R.Record(
            site="vndb",
            site_id="v55281",
            url="https://vndb.org/v55281",
            title="宿りし乙女",
            translated_title="寄宿少女",
            alt_titles=(),
            brands=(R.SiteBrand("vndb", "p10", "Ensemble", ()),),
            release_date="2024-05-01",
            summary="summary",
            cover_url=None,
            tags=(
                R.SiteTag("vndb", "g500", "Hypnosis", "催眠", "ero"),
                R.SiteTag("vndb", "g501", "Netorare", "NTR", "ero"),
            ),
            skipped_tags=0,
            extra="",
            complete=True,
            payload="{}",
        )
        B.apply_bind(lib, 1, 1, rec)
        t_hyp = M.create_tag(lib, "催眠", 4)
        t_ntr = M.create_tag(lib, "NTR", 4)
        B.apply_tag_decisions(
            lib,
            [
                B.TagDecision("vndb", "g500", "map", t_hyp),
                B.TagDecision("vndb", "g501", "map", t_ntr),
            ],
        )
        bid = M.find_brand(lib, "Ensemble").id
        REC.set_brand_follow(lib, bid, True)
        # Also bind a DLsite brand_link + work link on work 2 to exercise DLsite & Bangumi & F95
        rec2 = R.Record(
            site="dlsite",
            site_id="RJ100001",
            url="https://www.dlsite.com/maniax/work/=/product_id/RJ100001.html",
            title="既入庫作",
            translated_title=None,
            alt_titles=(),
            brands=(R.SiteBrand("dlsite", "RG999", "DLBrand", ()),),
            release_date="2024-01-01",
            summary=None,
            cover_url=None,
            tags=(R.SiteTag("dlsite", "089", "催眠", "催眠", None),),
            skipped_tags=0,
            extra="",
            complete=True,
            payload="{}",
        )
        B.apply_bind(lib, 2, 1, rec2)
        B.apply_tag_decisions(lib, [B.TagDecision("dlsite", "089", "map", t_hyp)])
        # Add bangumi link to work 1 as well
        bgm_rec = R.Record(
            site="bangumi",
            site_id="186291",
            url="https://bgm.tv/subject/186291",
            title="宿りし乙女",
            translated_title=None,
            alt_titles=(),
            brands=(),
            release_date=None,
            summary=None,
            cover_url=None,
            tags=(),
            skipped_tags=0,
            extra="",
            complete=True,
            payload="{}",
        )
        B.apply_bind(lib, 1, repo.get_work(lib, 1).revision, bgm_rec)
    return path, bid, t_hyp, t_ntr


def test_proxy_config_validation_and_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(tmp_path / "settings"))
    assert S.read_proxy_config() == ("system", "")

    with pytest.raises(ValueError, match="SOCKS"):
        S.write_proxy_config("manual", "socks5://127.0.0.1:7890")
    with pytest.raises(ValueError, match="http://"):
        S.write_proxy_config("manual", "127.0.0.1:7890")
    with pytest.raises(ValueError, match="手动代理"):
        S.write_proxy_config("manual", "")

    S.write_proxy_config("manual", "  http://127.0.0.1:7890  ")
    assert S.read_proxy_config() == ("manual", "http://127.0.0.1:7890")

    S.write_proxy_config("direct", "")
    assert S.read_proxy_config() == ("direct", "")
    S.clear_proxy_config()
    assert S.read_proxy_config() == ("system", "")


def test_site_discovery_parsers_all_four_sites():
    # VNDB catalog + relations
    vndb_data = {
        "results": [
            {
                "id": "v900",
                "title": "VN Original",
                "alttitle": "VN Alt",
                "titles": [{"lang": "zh-Hans", "title": "VN 中文"}],
                "released": "2025-02-14",
                "image": {"url": "https://t.vndb.org/cv/900.jpg"},
                "description": "[b]Desc[/b]",
                "rating": 8.4,
                "votecount": 300,
                "developers": [{"id": "p10", "name": "Ensemble"}],
                "tags": [
                    {"id": "g500", "name": "Hypnosis", "rating": 2.8, "spoiler": 0},
                    {"id": "g1", "name": "Low", "rating": 1.0, "spoiler": 0},
                    {"id": "g2", "name": "Spoiler", "rating": 3.0, "spoiler": 1},
                ],
                "relations": [
                    {
                        "id": "v901",
                        "relation": "seq",
                        "relation_official": True,
                        "title": "VN Sequel",
                        "released": "2026-01-01",
                        "image": {"url": "https://t.vndb.org/cv/901.jpg"},
                        "developers": [{"id": "p10", "name": "Ensemble"}],
                        "tags": [{"id": "g500", "name": "Hypnosis", "rating": 2.5, "spoiler": 0}],
                    }
                ],
            }
        ]
    }
    cats = R.parse_vndb_catalog(vndb_data)
    assert len(cats) == 1 and cats[0].translated_title == "VN 中文"
    assert [t.tag_key for t in cats[0].tags] == ["g500"]
    rel_entries, rels = R.parse_vndb_relations(vndb_data, "v900")
    assert len(rel_entries) == 1 and rel_entries[0].site_id == "v901"
    assert rels[0].kind == "sequel"

    # DLsite FSR + AJAX + recommend
    html = '<a href="/maniax/work/=/product_id/RJ111111.html">1</a><a href="/maniax/work/=/product_id/rj111111.html">dup</a><div data-product_id="VJ012345"></div>'
    assert R.parse_dlsite_fsr_ids(html) == ["RJ111111", "VJ012345"]
    ajax = R.parse_dlsite_ajax_info(
        {
            "RJ111111": {
                "workno": "RJ111111",
                "work_name": "DL Work",
                "maker_id": "RG999",
                "maker_name": "DLBrand",
                "regist_date": "2025-01-10 00:00:00",
                "work_image": "//img.dlsite.jp/111.jpg",
                "genres": [{"id": "089", "name": "催眠"}],
                "dl_count": 500,
                "rate_average_2dp": 4.75,
            }
        }
    )
    assert len(ajax) == 1 and ajax[0].cover_url == "https://img.dlsite.jp/111.jpg"
    assert ajax[0].tags[0].tag_key == "089"
    rec_e, rec_r = R.parse_dlsite_recommends(
        [{"workno": "RJ222222", "work_name": "Also Bought", "maker_id": "RG888", "maker_name": "Other"}],
        "RJ100001",
    )
    assert len(rec_e) == 1 and rec_r[0].kind == "also_bought"

    # F95 catalog
    f95 = R.parse_f95_catalog(
        {
            "msg": {
                "data": [
                    {
                        "thread_id": 777,
                        "title": "F95 Game",
                        "creator": "DevF95",
                        "cover": "https://attachments.f95zone.to/777.jpg",
                        "tags": [10, {"id": 20, "name": "Mind Control"}],
                        "likes": 420,
                        "ts": 1735689600,
                    }
                ]
            }
        }
    )
    assert len(f95) == 1 and f95[0].release_date == "2025-01-01" and len(f95[0].tags) == 2

    # Bangumi relations
    bgm_e, bgm_r = R.parse_bgm_relations(
        [
            {"id": 186292, "type": 4, "name": "BGM Sequel", "name_cn": "续作中文", "relation": "续集", "images": {"large": "https://lain.bgm.tv/s.jpg"}},
            {"id": 999, "type": 2, "name": "Anime Ignored", "relation": "改编"},
        ],
        "186291",
    )
    assert len(bgm_e) == 1 and bgm_e[0].site_id == "186292" and bgm_r[0].kind == "sequel"


def test_full_sync_incremental_dedup_radar_and_cli(tmp_path, monkeypatch, capsys):
    lib_path, bid, t_hyp, t_ntr = _make_lib(tmp_path)
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(tmp_path / "settings"))
    (tmp_path / "thumb.png").write_bytes(PNG)

    vndb_dev_payload = {
        "results": [
            {
                "id": "v55281",  # already in library -> must be deduped from external recs & radar!
                "title": "宿りし乙女",
                "released": "2024-05-01",
                "developers": [{"id": "p10", "name": "Ensemble"}],
                "tags": [{"id": "g500", "name": "Hypnosis", "rating": 2.9, "spoiler": 0}],
            },
            {
                "id": "v99999",
                "title": "Brand New Release",
                "translated_title": "最新作",
                "titles": [{"lang": "zh-Hans", "title": "最新作"}],
                "released": "2026-10-01",
                "image": {"url": "https://t.vndb.org/new.png"},
                "developers": [{"id": "p10", "name": "Ensemble"}],
                "tags": [
                    {"id": "g500", "name": "Hypnosis", "rating": 2.9, "spoiler": 0},
                    {"id": "g501", "name": "Netorare", "rating": 2.8, "spoiler": 0},
                ],
            },
        ]
    }
    vndb_rel_payload = {
        "results": [
            {
                "id": "v55281",
                "relations": [
                    {
                        "id": "v99998",
                        "relation": "seq",
                        "relation_official": True,
                        "title": "Sequel Unowned",
                        "released": "2025-12-01",
                        "image": {"url": "https://t.vndb.org/seq.png"},
                        "developers": [{"id": "p99", "name": "OtherDev"}],
                        "tags": [{"id": "g500", "name": "Hypnosis", "rating": 2.5, "spoiler": 0}],
                    }
                ],
            }
        ]
    }
    rules = [
        {"method": "POST", "url_prefix": S.VNDB_API, "body_contains": '"developer"', "json": vndb_dev_payload},
        {"method": "POST", "url_prefix": S.VNDB_API, "body_contains": "relations.id", "json": vndb_rel_payload},
        {"method": "POST", "url_prefix": S.VNDB_API, "body_contains": '"tag"', "json": {"results": []}},
        {"method": "GET", "url_prefix": "https://www.dlsite.com/maniax/fsr/", "body_file": "dlsite_fsr.html"},
        {"method": "GET", "url_prefix": "https://www.dlsite.com/maniax/product/info/ajax", "json": {"RJ333333": {"workno": "RJ333333", "work_name": "DL Tag Match", "maker_id": "RG999", "maker_name": "DLBrand", "regist_date": "2025-03-01", "work_image": "https://img.dlsite.jp/333.png", "genres": [{"id": "089", "name": "催眠"}]}}},
        {"method": "GET", "url_prefix": "https://www.dlsite.com/maniax/product/recommend/", "json": [{"workno": "RJ444444", "work_name": "DL Also Bought", "maker_id": "RG777", "maker_name": "Other"}]},
        {"method": "GET", "url_prefix": "https://api.bgm.tv/v0/subjects/", "json": []},
        {"method": "GET", "url_prefix": "https://t.vndb.org/", "body_file": "thumb.png"},
        {"method": "GET", "url_prefix": "https://img.dlsite.jp/", "body_file": "thumb.png"},
    ]
    (tmp_path / "dlsite_fsr.html").write_text('<a href="/maniax/work/=/product_id/RJ333333.html">RJ333333</a>', encoding="utf-8")
    rp = tmp_path / "rules.json"
    rp.write_text(json.dumps({"rules": rules}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("GALPANEL2_FAKE_SITES", str(rp))
    clock = Clock()
    monkeypatch.setattr(S, "DEFAULT_LIMITER", S.RateLimiter(clock.clock, clock.sleep))

    def forbidden(*a, **k):
        raise AssertionError("Real network not allowed")
    monkeypatch.setattr(S.UrllibTransport, "request", forbidden)

    with store.open_library(str(lib_path), readonly=True) as lib:
        tasks = DS.plan_full_sync(lib, DS.SyncOptions())
        assert any(t.scope == "brand" and t.followed for t in tasks)
        assert any(t.scope == "relations" for t in tasks)
        assert any(t.scope == "tag_combo" for t in tasks)
        lib_uuid = lib.uuid

    # Ensure followed_at is earlier than first_seen_at so new discovery shows is_new=True
    with store.open_library(str(lib_path)) as lib:
        with lib.transaction() as c:
            c.execute("UPDATE brand_follows SET followed_at='2020-01-01T00:00:00Z', last_seen_at='2020-01-01T00:00:00Z'")

    client = S.SiteClient(S.default_transport(), limiter=S.RateLimiter(clock.clock, clock.sleep))
    progress_events = []
    summary = DS.run_sync(
        str(lib_path),
        lib_uuid,
        tasks,
        client,
        download_thumbs=True,
        on_progress=progress_events.append,
    )
    assert not summary.cancelled and summary.tasks_failed == 0
    assert summary.new_items >= 4
    assert summary.new_radar >= 1
    assert summary.thumbs_done >= 2
    assert progress_events

    # Second plan with force=False should skip all recently synced fresh tasks!
    with store.open_library(str(lib_path), readonly=True) as lib:
        tasks2 = DS.plan_full_sync(lib, DS.SyncOptions(force=False))
        assert tasks2 == []

        works = repo.list_works(lib, include_hidden=True)
        metas = M.list_work_meta(lib)
        brands = M.list_brands(lib)
        tags = M.list_tags(lib)
        infos = {w.id: B.get_info(lib, w.id) for w in works}
        links = B.list_links(lib)
        snap = REC.load_discover_snapshot(lib)

        recs_ext = REC.recommend_for_work(1, works, metas, brands, tags, infos, links, snap, scope="external")
        ext_ids = {r.site_id for r in recs_ext}
        assert "v55281" not in ext_ids  # deduped against work 1!
        assert "v99999" in ext_ids
        assert "v99998" in ext_ids
        top_rec = next(r for r in recs_ext if r.site_id == "v99999")
        assert top_rec.thumb_path and Path(top_rec.thumb_path).is_file()
        assert top_rec.is_new is True
        assert "同厂商" in top_rec.reasons

        radar = REC.list_radar_items(snap, brands, tags, links, works, infos)
        assert [r.site_id for r in radar] == ["v99999"] and radar[0].is_new is True

    # Marking seen clears is_new!
    with store.open_library(str(lib_path)) as lib:
        REC.mark_brand_seen(lib, bid)
        snap2 = REC.load_discover_snapshot(lib)
        radar2 = REC.list_radar_items(snap2, brands, tags, links, works, infos)
        assert radar2[0].is_new is False

    # CLI discover commands
    from galpanel2.core.__main__ import main
    assert main(["discover", "stats", str(lib_path)]) == 0
    stats_out = json.loads(capsys.readouterr().out)
    assert stats_out["item_count"] >= 4

    assert main(["discover", "recommend", str(lib_path), "1", "--scope", "external"]) == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert any(x["site_id"] == "v99999" for x in rec_out)

    assert main(["discover", "radar", str(lib_path)]) == 0
    radar_out = json.loads(capsys.readouterr().out)
    assert len(radar_out) == 1


def test_sync_circuit_breaker_and_cancel(tmp_path):
    lib_path, _, _, _ = _make_lib(tmp_path)
    with store.open_library(str(lib_path), readonly=True) as lib:
        lib_uuid = lib.uuid

    class FailingTransport:
        def __init__(self):
            self.calls = 0

        def request(self, method, url, headers, body, timeout):
            self.calls += 1
            raise SiteUnreachable("连不上", "vndb")

    t = FailingTransport()
    client = S.SiteClient(t, limiter=S.RateLimiter(lambda: 1000.0, lambda d: None))
    tasks = [
        DS.SyncTask("brand", "vndb", f"p{i}", f"Brand {i}", {"dev_id": f"p{i}"})
        for i in range(6)
    ]
    summary = DS.run_sync(str(lib_path), lib_uuid, tasks, client, download_thumbs=False)
    assert t.calls == DS.UNREACHABLE_LIMIT
    assert summary.skipped_sites == ("vndb",)
    assert summary.tasks_done == 6 and summary.tasks_failed == 3

    # Cancellation stops cleanly
    class SlowTransport:
        def request(self, method, url, headers, body, timeout):
            return S.Response(200, json.dumps({"results": []}).encode(), {})

    cancelled = [False]
    def on_prog(p):
        cancelled[0] = True

    c_client = S.SiteClient(SlowTransport(), limiter=S.RateLimiter(lambda: 1000.0, lambda d: None), cancel=lambda: cancelled[0])
    sum_cancel = DS.run_sync(
        str(lib_path), lib_uuid, tasks, c_client, download_thumbs=False, cancel=lambda: cancelled[0], on_progress=on_prog
    )
    assert sum_cancel.cancelled is True
