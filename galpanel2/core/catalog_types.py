"""Pure immutable catalog data types shared across core modules (stdlib only)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CatalogBrand:
    brand_site_id: str | None
    brand_name: str
    brand_key: str


@dataclass(frozen=True)
class CatalogTag:
    tag_key: str
    tag_text: str
    weight: float = 1.0


@dataclass(frozen=True)
class CatalogEntry:
    site: str
    site_id: str
    url: str
    title: str
    translated_title: str | None = None
    release_date: str | None = None
    summary: str | None = None
    cover_url: str | None = None
    rating: float | None = None
    popularity: int | None = None
    brands: tuple[CatalogBrand, ...] = ()
    tags: tuple[CatalogTag, ...] = ()
    raw_json: str = "{}"


@dataclass(frozen=True)
class CatalogItem:
    site: str
    site_id: str
    url: str
    title: str
    translated_title: str | None
    title_key: str
    release_date: str | None
    summary: str | None
    cover_url: str | None
    thumb_file: str | None
    rating: float | None
    popularity: int | None
    first_seen_at: str
    fetched_at: str


@dataclass(frozen=True)
class CatalogRelation:
    src_site: str
    src_site_id: str
    dst_site: str
    dst_site_id: str
    kind: str
    weight: float = 1.0


@dataclass(frozen=True)
class Watermark:
    scope: str
    site: str
    scope_key: str
    synced_at: str
    item_count: int
    status: str
    error: str | None


@dataclass(frozen=True)
class CacheStats:
    item_count: int
    thumb_count: int
    db_bytes: int
    thumb_bytes: int
    last_sync_at: str | None


@dataclass(frozen=True)
class CatalogData:
    items: dict[tuple[str, str], CatalogItem]
    brands: dict[tuple[str, str], tuple[CatalogBrand, ...]]
    tags: dict[tuple[str, str], tuple[CatalogTag, ...]]
    relations: dict[tuple[str, str], tuple[CatalogRelation, ...]]
