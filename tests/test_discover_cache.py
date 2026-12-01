"""Phase 2 tests: DiscoverCache sidecar DB, thumbnails, TTL watermarks, UUID isolation."""
from pathlib import Path
import time

import pytest

from galpanel2.core import discover_cache as DC, meta as M, store


PNG = b"\x89PNG\r\n\x1a\n" + b"fake-thumb-bytes"


def test_readonly_missing_cache_creates_no_files(lib):
    ro = DC.DiscoverCache(lib.path, lib.uuid, readonly=True)
    data = ro.load_all()
    assert data.items == {} and data.brands == {} and data.tags == {} and data.relations == {}
    st = ro.stats()
    assert st == DC.CacheStats(0, 0, 0, 0, None)
    assert not Path(DC.cache_db_path(lib.path)).exists()
    assert not Path(DC.thumbs_dir(lib.path)).exists()
    with pytest.raises(ValueError, match="read-only"):
        ro.upsert_items([DC.CatalogEntry("vndb", "v1", "https://vndb.org/v1", "Test")])


def test_upsert_preserves_first_seen_thumb_and_rich_fields(lib):
    cache = DC.DiscoverCache(lib.path, lib.uuid, readonly=False)
    entry1 = DC.CatalogEntry(
        site="vndb",
        site_id="v100",
        url="https://vndb.org/v100",
        title="Original",
        translated_title="中文名",
        release_date="2024-05-01",
        summary="Full summary",
        cover_url="https://t.vndb.org/100.jpg",
        rating=8.2,
        popularity=120,
        brands=(DC.CatalogBrand("p1", "Maker", M.name_key("Maker")),),
        tags=(DC.CatalogTag("g4", "Magic", 1.0),),
    )
    ins, upd = cache.upsert_items([entry1])
    assert (ins, upd) == (1, 0)
    thumb_name = cache.save_thumb("vndb", "v100", PNG)
    assert (Path(DC.thumbs_dir(lib.path)) / thumb_name).is_file()

    first_seen = cache.load_all().items[("vndb", "v100")].first_seen_at
    time.sleep(0.02)

    # Lightweight stub must not wipe out summary, tags, brands, first_seen_at, or thumb_file.
    stub = DC.CatalogEntry(
        site="vndb",
        site_id="v100",
        url="https://vndb.org/v100",
        title="Original",
    )
    ins2, upd2 = cache.upsert_items([stub])
    assert (ins2, upd2) == (0, 1)
    loaded = cache.load_all()
    item = loaded.items[("vndb", "v100")]
    assert item.first_seen_at == first_seen
    assert item.thumb_file == thumb_name
    assert item.summary == "Full summary"
    assert item.translated_title == "中文名"
    assert len(loaded.brands[("vndb", "v100")]) == 1
    assert len(loaded.tags[("vndb", "v100")]) == 1


def test_watermarks_ttl_thumbs_and_clear(lib):
    cache = DC.DiscoverCache(lib.path, lib.uuid, readonly=False)
    cache.upsert_items([
        DC.CatalogEntry("dlsite", "RJ111111", "https://www.dlsite.com/maniax/work/=/product_id/RJ111111.html",
                        "Work 1", cover_url="https://img.dlsite.jp/1.jpg"),
        DC.CatalogEntry("dlsite", "RJ222222", "https://www.dlsite.com/maniax/work/=/product_id/RJ222222.html",
                        "Work 2", cover_url="https://img.dlsite.jp/2.jpg"),
    ])
    cache.upsert_relations([
        DC.CatalogRelation("dlsite", "RJ111111", "dlsite", "RJ222222", "also_bought", 1.0)
    ])
    need = cache.list_items_needing_thumbs(limit=10)
    assert len(need) == 2

    cache.save_thumb("dlsite", "RJ111111", PNG)
    assert len(cache.list_items_needing_thumbs(limit=10)) == 1

    with pytest.raises(ValueError, match="2 MiB"):
        cache.save_thumb("dlsite", "RJ222222", b"\x89PNG\r\n\x1a\n" + b"0" * (DC.MAX_THUMB_BYTES + 1))

    cache.set_watermark("brand", "dlsite", "RG123", item_count=2, status="ok")
    assert cache.is_fresh("brand", "dlsite", "RG123", ttl_days=1.0)
    assert not cache.is_fresh("brand", "dlsite", "RG123", ttl_days=0.0)
    cache.set_watermark("brand", "dlsite", "RG999", item_count=0, status="error", error="timeout")
    assert not cache.is_fresh("brand", "dlsite", "RG999", ttl_days=30.0)

    stats = cache.stats()
    assert stats.item_count == 2 and stats.thumb_count == 1
    assert stats.db_bytes > 0 and stats.thumb_bytes == len(PNG)

    before_galdb = Path(lib.path).read_bytes()
    assert cache.clear_thumbs() == 1
    assert cache.stats().thumb_count == 0
    assert cache.stats().item_count == 2
    cache.clear_all()
    assert cache.stats().item_count == 0
    assert not Path(DC.cache_db_path(lib.path)).exists()
    assert Path(lib.path).read_bytes() == before_galdb


def test_uuid_mismatch_isolated(lib):
    cache_a = DC.DiscoverCache(lib.path, lib.uuid, readonly=False)
    cache_a.upsert_items([DC.CatalogEntry("vndb", "v1", "https://vndb.org/v1", "A")])

    ro_other = DC.DiscoverCache(lib.path, "other-uuid", readonly=True)
    assert ro_other.load_all().items == {}
    assert ro_other.stats().item_count == 0
