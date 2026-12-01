"""Sidecar SQLite cache (.discover.db) and offline thumbnail storage (.discover_thumbs/).

Pure standard library; safe to read concurrently from UI background jobs while
keeping the main .galdb file untouched and small.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
from typing import Iterable

from . import meta, records, repository
from .catalog_types import (
    CacheStats,
    CatalogBrand,
    CatalogData,
    CatalogEntry,
    CatalogItem,
    CatalogRelation,
    CatalogTag,
    Watermark,
)
from .domain import utc_now

CACHE_SCHEMA_VERSION = "1"
MAX_THUMB_BYTES = 2 * 1024 * 1024

_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS cache_meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_items(
  site TEXT NOT NULL CHECK(site IN ('dlsite','vndb','bangumi','steam','f95')),
  site_id TEXT NOT NULL,
  url TEXT NOT NULL,
  title TEXT NOT NULL,
  translated_title TEXT,
  title_key TEXT NOT NULL,
  release_date TEXT,
  summary TEXT,
  cover_url TEXT,
  thumb_file TEXT,
  rating REAL,
  popularity INTEGER,
  first_seen_at TEXT NOT NULL,
  fetched_at TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  PRIMARY KEY(site, site_id)
);
CREATE INDEX IF NOT EXISTS idx_catalog_release ON catalog_items(release_date DESC);
CREATE INDEX IF NOT EXISTS idx_catalog_title ON catalog_items(title_key);
CREATE TABLE IF NOT EXISTS catalog_brands(
  site TEXT NOT NULL,
  site_id TEXT NOT NULL,
  brand_site_id TEXT,
  brand_name TEXT NOT NULL,
  brand_key TEXT NOT NULL,
  PRIMARY KEY(site, site_id, brand_key),
  FOREIGN KEY(site, site_id) REFERENCES catalog_items(site, site_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_catalog_brands_site_id ON catalog_brands(site, brand_site_id);
CREATE INDEX IF NOT EXISTS idx_catalog_brands_key ON catalog_brands(brand_key);
CREATE TABLE IF NOT EXISTS catalog_tags(
  site TEXT NOT NULL,
  site_id TEXT NOT NULL,
  tag_key TEXT NOT NULL,
  tag_text TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 1.0,
  PRIMARY KEY(site, site_id, tag_key),
  FOREIGN KEY(site, site_id) REFERENCES catalog_items(site, site_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_catalog_tags_key ON catalog_tags(site, tag_key);
CREATE TABLE IF NOT EXISTS catalog_relations(
  src_site TEXT NOT NULL,
  src_site_id TEXT NOT NULL,
  dst_site TEXT NOT NULL,
  dst_site_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 1.0,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY(src_site, src_site_id, dst_site, dst_site_id, kind)
);
CREATE TABLE IF NOT EXISTS sync_watermarks(
  scope TEXT NOT NULL,
  site TEXT NOT NULL,
  scope_key TEXT NOT NULL,
  synced_at TEXT NOT NULL,
  item_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  error TEXT,
  PRIMARY KEY(scope, site, scope_key)
);
"""


def cache_db_path(lib_path: str) -> str:
    return lib_path + ".discover.db"


def thumbs_dir(lib_path: str) -> str:
    return lib_path + ".discover_thumbs"


def _empty_catalog_data() -> CatalogData:
    return CatalogData({}, {}, {}, {})


def _connect(path: str, readonly: bool = False) -> sqlite3.Connection:
    uri = Path(path).as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
    c = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    try:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=5000")
        if readonly:
            c.execute("PRAGMA query_only=ON")
        else:
            c.execute("PRAGMA journal_mode=DELETE")
            c.execute("PRAGMA synchronous=NORMAL")
        return c
    except BaseException:
        c.close()
        raise


def _safe_thumb_name(site: str, site_id: str, ext: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(site_id))
    return f"{site}_{safe_id}.{ext}"


class DiscoverCache:
    """Thread-safe short-connection accessor for `<lib>.discover.db` and thumbnails."""

    def __init__(self, lib_path: str, library_uuid: str, readonly: bool = False):
        self.lib_path = str(lib_path)
        self.library_uuid = str(library_uuid)
        self.readonly = readonly
        self.db_path = cache_db_path(self.lib_path)
        self.thumbs_path = thumbs_dir(self.lib_path)
        self._lock = threading.RLock()

    def _open_read(self) -> sqlite3.Connection | None:
        if not os.path.isfile(self.db_path):
            return None
        try:
            c = _connect(self.db_path, readonly=True)
        except sqlite3.DatabaseError:
            return None
        try:
            has_meta = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cache_meta'"
            ).fetchone()
            if not has_meta:
                c.close()
                return None
            meta_rows = dict(c.execute("SELECT key, value FROM cache_meta").fetchall())
            if meta_rows.get("library_uuid") != self.library_uuid or meta_rows.get("schema_version") != CACHE_SCHEMA_VERSION:
                c.close()
                return None
            return c
        except sqlite3.DatabaseError:
            c.close()
            return None

    def _quarantine_corrupt(self) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        for suffix in ("", "-journal", "-wal", "-shm"):
            src = self.db_path + suffix
            if not os.path.exists(src):
                continue
            dst = f"{src}.corrupt-{stamp}"
            if os.path.exists(dst):
                n = 1
                while os.path.exists(f"{dst}-{n}"):
                    n += 1
                dst = f"{dst}-{n}"
            os.replace(src, dst)

    def _open_write(self, _retry: bool = True) -> sqlite3.Connection:
        if self.readonly:
            raise ValueError("DiscoverCache is read-only")
        c: sqlite3.Connection | None = None
        try:
            c = _connect(self.db_path, readonly=False)
            c.execute("BEGIN IMMEDIATE")
            has_meta = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cache_meta'"
            ).fetchone()
            if has_meta:
                ver_row = c.execute(
                    "SELECT value FROM cache_meta WHERE key='schema_version'"
                ).fetchone()
                if ver_row is None or str(ver_row[0]) != CACHE_SCHEMA_VERSION:
                    if c.in_transaction:
                        c.execute("ROLLBACK")
                    c.close()
                    c = None
                    if _retry:
                        self._quarantine_corrupt()
                        return self._open_write(_retry=False)
                    raise sqlite3.DatabaseError("Incompatible cache schema version")
                existing_uuid = c.execute(
                    "SELECT value FROM cache_meta WHERE key='library_uuid'"
                ).fetchone()
                if existing_uuid and existing_uuid[0] != self.library_uuid:
                    # Reset stale sidecar belonging to another library UUID.
                    for tbl in (
                        "catalog_tags",
                        "catalog_brands",
                        "catalog_relations",
                        "catalog_items",
                        "sync_watermarks",
                        "cache_meta",
                    ):
                        c.execute(f"DROP TABLE IF EXISTS {tbl}")
            for stmt in _CACHE_DDL.split(";"):
                if stmt.strip():
                    c.execute(stmt)
            c.execute(
                "INSERT OR IGNORE INTO cache_meta VALUES('schema_version', ?)",
                (CACHE_SCHEMA_VERSION,),
            )
            c.execute(
                "INSERT OR IGNORE INTO cache_meta VALUES('library_uuid', ?)",
                (self.library_uuid,),
            )
            c.execute("COMMIT")
            return c
        except sqlite3.DatabaseError:
            if c is not None:
                try:
                    if c.in_transaction:
                        c.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                c.close()
                c = None
            if _retry:
                self._quarantine_corrupt()
                return self._open_write(_retry=False)
            raise
        except BaseException:
            if c is not None:
                try:
                    if c.in_transaction:
                        c.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                c.close()
            raise

    def load_all(self) -> CatalogData:
        with self._lock:
            c = self._open_read()
            if c is None:
                return _empty_catalog_data()
            try:
                items: dict[tuple[str, str], CatalogItem] = {}
                for r in c.execute(
                    "SELECT site, site_id, url, title, translated_title, title_key, "
                    "release_date, summary, cover_url, thumb_file, rating, popularity, "
                    "first_seen_at, fetched_at FROM catalog_items"
                ):
                    items[(r[0], r[1])] = CatalogItem(*r)

                brands_map: dict[tuple[str, str], list[CatalogBrand]] = defaultdict(list)
                for r in c.execute(
                    "SELECT site, site_id, brand_site_id, brand_name, brand_key FROM catalog_brands"
                ):
                    brands_map[(r[0], r[1])].append(CatalogBrand(r[2], r[3], r[4]))

                tags_map: dict[tuple[str, str], list[CatalogTag]] = defaultdict(list)
                for r in c.execute(
                    "SELECT site, site_id, tag_key, tag_text, weight FROM catalog_tags"
                ):
                    tags_map[(r[0], r[1])].append(CatalogTag(r[2], r[3], float(r[4])))

                rels_map: dict[tuple[str, str], list[CatalogRelation]] = defaultdict(list)
                for r in c.execute(
                    "SELECT src_site, src_site_id, dst_site, dst_site_id, kind, weight "
                    "FROM catalog_relations"
                ):
                    rel = CatalogRelation(r[0], r[1], r[2], r[3], r[4], float(r[5]))
                    rels_map[(r[0], r[1])].append(rel)

                return CatalogData(
                    items=items,
                    brands={k: tuple(v) for k, v in brands_map.items()},
                    tags={k: tuple(v) for k, v in tags_map.items()},
                    relations={k: tuple(v) for k, v in rels_map.items()},
                )
            except sqlite3.DatabaseError:
                return _empty_catalog_data()
            finally:
                c.close()

    def upsert_items(self, entries: Iterable[CatalogEntry]) -> tuple[int, int]:
        items = list(entries)
        if not items:
            return 0, 0
        now = utc_now()
        inserted = 0
        updated = 0
        with self._lock:
            c = self._open_write()
            try:
                c.execute("BEGIN IMMEDIATE")
                for e in items:
                    if e.site not in records.SITES:
                        raise ValueError(f"Unknown site: {e.site!r}")
                    sid = str(e.site_id).strip()
                    title = (e.title or "").strip() or sid
                    tkey = records.match_key(e.translated_title or title) or records.match_key(title) or sid.casefold()
                    existed = c.execute(
                        "SELECT 1 FROM catalog_items WHERE site=? AND site_id=?",
                        (e.site, sid),
                    ).fetchone() is not None
                    c.execute(
                        "INSERT INTO catalog_items("
                        "site, site_id, url, title, translated_title, title_key, "
                        "release_date, summary, cover_url, thumb_file, rating, popularity, "
                        "first_seen_at, fetched_at, raw_json"
                        ") VALUES(?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?) "
                        "ON CONFLICT(site, site_id) DO UPDATE SET "
                        "url=CASE WHEN excluded.url != '' THEN excluded.url ELSE catalog_items.url END, "
                        "title=CASE WHEN excluded.title != '' THEN excluded.title ELSE catalog_items.title END, "
                        "translated_title=coalesce(excluded.translated_title, catalog_items.translated_title), "
                        "title_key=CASE WHEN length(excluded.title_key) >= length(catalog_items.title_key) "
                        "THEN excluded.title_key ELSE catalog_items.title_key END, "
                        "release_date=coalesce(excluded.release_date, catalog_items.release_date), "
                        "summary=coalesce(excluded.summary, catalog_items.summary), "
                        "cover_url=coalesce(excluded.cover_url, catalog_items.cover_url), "
                        "rating=coalesce(excluded.rating, catalog_items.rating), "
                        "popularity=coalesce(excluded.popularity, catalog_items.popularity), "
                        "fetched_at=excluded.fetched_at, "
                        "raw_json=CASE WHEN excluded.raw_json != '{}' THEN excluded.raw_json ELSE catalog_items.raw_json END",
                        (
                            e.site,
                            sid,
                            e.url or records.site_url(e.site, sid),
                            title,
                            e.translated_title,
                            tkey,
                            e.release_date,
                            e.summary,
                            e.cover_url,
                            e.rating,
                            e.popularity,
                            now,
                            now,
                            e.raw_json or "{}",
                        ),
                    )
                    if existed:
                        updated += 1
                    else:
                        inserted += 1

                    if e.brands:
                        c.execute("DELETE FROM catalog_brands WHERE site=? AND site_id=?", (e.site, sid))
                        seen_bk: set[str] = set()
                        for b in e.brands:
                            bname = (b.brand_name or "").strip()
                            if not bname:
                                continue
                            bkey = b.brand_key or meta.name_key(bname)
                            if not bkey or bkey in seen_bk:
                                continue
                            seen_bk.add(bkey)
                            c.execute(
                                "INSERT OR REPLACE INTO catalog_brands(site, site_id, brand_site_id, brand_name, brand_key) "
                                "VALUES(?,?,?,?,?)",
                                (e.site, sid, b.brand_site_id, bname, bkey),
                            )

                    if e.tags:
                        c.execute("DELETE FROM catalog_tags WHERE site=? AND site_id=?", (e.site, sid))
                        seen_tk: set[str] = set()
                        for t in e.tags:
                            tkey_val = str(t.tag_key or "").strip()
                            if not tkey_val or tkey_val in seen_tk:
                                continue
                            seen_tk.add(tkey_val)
                            c.execute(
                                "INSERT OR REPLACE INTO catalog_tags(site, site_id, tag_key, tag_text, weight) "
                                "VALUES(?,?,?,?,?)",
                                (e.site, sid, tkey_val, (t.tag_text or tkey_val).strip(), float(t.weight)),
                            )

                c.execute(
                    "INSERT OR REPLACE INTO cache_meta VALUES('last_sync_at', ?)",
                    (now,),
                )
                c.execute("COMMIT")
                return inserted, updated
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
            finally:
                c.close()

    def upsert_relations(self, relations: Iterable[CatalogRelation]) -> int:
        rels = list(relations)
        if not rels:
            return 0
        now = utc_now()
        count = 0
        with self._lock:
            c = self._open_write()
            try:
                c.execute("BEGIN IMMEDIATE")
                for rel in rels:
                    c.execute(
                        "INSERT INTO catalog_relations(src_site, src_site_id, dst_site, dst_site_id, kind, weight, fetched_at) "
                        "VALUES(?,?,?,?,?,?,?) "
                        "ON CONFLICT(src_site, src_site_id, dst_site, dst_site_id, kind) DO UPDATE SET "
                        "weight=excluded.weight, fetched_at=excluded.fetched_at",
                        (rel.src_site, str(rel.src_site_id), rel.dst_site, str(rel.dst_site_id), rel.kind, float(rel.weight), now),
                    )
                    count += 1
                c.execute("COMMIT")
                return count
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
            finally:
                c.close()

    def get_watermark(self, scope: str, site: str, scope_key: str) -> Watermark | None:
        with self._lock:
            c = self._open_read()
            if c is None:
                return None
            try:
                r = c.execute(
                    "SELECT scope, site, scope_key, synced_at, item_count, status, error "
                    "FROM sync_watermarks WHERE scope=? AND site=? AND scope_key=?",
                    (scope, site, scope_key),
                ).fetchone()
                return Watermark(*r) if r else None
            finally:
                c.close()

    def set_watermark(
        self,
        scope: str,
        site: str,
        scope_key: str,
        item_count: int = 0,
        status: str = "ok",
        error: str | None = None,
    ) -> None:
        now = utc_now()
        with self._lock:
            c = self._open_write()
            try:
                c.execute("BEGIN IMMEDIATE")
                c.execute(
                    "INSERT INTO sync_watermarks(scope, site, scope_key, synced_at, item_count, status, error) "
                    "VALUES(?,?,?,?,?,?,?) "
                    "ON CONFLICT(scope, site, scope_key) DO UPDATE SET "
                    "synced_at=excluded.synced_at, item_count=excluded.item_count, "
                    "status=excluded.status, error=excluded.error",
                    (scope, site, scope_key, now, int(item_count), status, error),
                )
                c.execute(
                    "INSERT OR REPLACE INTO cache_meta VALUES('last_sync_at', ?)",
                    (now,),
                )
                c.execute("COMMIT")
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
            finally:
                c.close()

    def is_fresh(self, scope: str, site: str, scope_key: str, ttl_days: float) -> bool:
        from datetime import datetime, timezone

        wm = self.get_watermark(scope, site, scope_key)
        if wm is None or wm.status != "ok":
            return False
        try:
            synced = datetime.fromisoformat(wm.synced_at.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return False
        age_days = (datetime.now(timezone.utc) - synced).total_seconds() / 86400.0
        return 0.0 <= age_days < ttl_days

    def list_items_needing_thumbs(self, limit: int = 80) -> list[tuple[str, str, str]]:
        with self._lock:
            c = self._open_read()
            if c is None:
                return []
            try:
                rows = c.execute(
                    "SELECT site, site_id, cover_url, thumb_file FROM catalog_items "
                    "WHERE cover_url IS NOT NULL AND cover_url != '' "
                    "ORDER BY fetched_at DESC"
                ).fetchall()
            finally:
                c.close()
        out: list[tuple[str, str, str]] = []
        tdir = Path(self.thumbs_path)
        for site, sid, url, thumb_file in rows:
            if thumb_file and (tdir / thumb_file).is_file():
                continue
            out.append((site, sid, url))
            if len(out) >= limit:
                break
        return out

    def save_thumb(self, site: str, site_id: str, data: bytes) -> str:
        if len(data) > MAX_THUMB_BYTES:
            raise ValueError("Thumbnail exceeds 2 MiB limit")
        ext = repository.image_extension(data)
        fname = _safe_thumb_name(site, site_id, ext)
        tdir = Path(self.thumbs_path)
        tdir.mkdir(parents=True, exist_ok=True)
        dest = tdir / fname
        fd, tmp = tempfile.mkstemp(prefix=".thumb-", dir=str(tdir))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        with self._lock:
            c = self._open_write()
            try:
                c.execute("BEGIN IMMEDIATE")
                c.execute(
                    "UPDATE catalog_items SET thumb_file=? WHERE site=? AND site_id=?",
                    (fname, site, str(site_id)),
                )
                c.execute("COMMIT")
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
            finally:
                c.close()
        return fname

    def stats(self) -> CacheStats:
        with self._lock:
            item_count = 0
            last_sync_at = None
            c = self._open_read()
            if c is not None:
                try:
                    item_count = c.execute("SELECT COUNT(*) FROM catalog_items").fetchone()[0]
                    row = c.execute(
                        "SELECT value FROM cache_meta WHERE key='last_sync_at'"
                    ).fetchone()
                    last_sync_at = row[0] if row else None
                except sqlite3.DatabaseError:
                    item_count = 0
                finally:
                    c.close()
            db_bytes = os.path.getsize(self.db_path) if os.path.isfile(self.db_path) else 0
            thumb_count = 0
            thumb_bytes = 0
            tdir = Path(self.thumbs_path)
            if tdir.is_dir():
                for p in tdir.iterdir():
                    if p.is_file():
                        thumb_count += 1
                        try:
                            thumb_bytes += p.stat().st_size
                        except OSError:
                            pass
            return CacheStats(item_count, thumb_count, db_bytes, thumb_bytes, last_sync_at)

    def clear_thumbs(self) -> int:
        if self.readonly:
            raise ValueError("DiscoverCache is read-only")
        removed = 0
        with self._lock:
            tdir = Path(self.thumbs_path)
            if tdir.is_dir():
                for p in list(tdir.iterdir()):
                    if p.is_file():
                        try:
                            p.unlink()
                            removed += 1
                        except OSError:
                            pass
            if os.path.isfile(self.db_path):
                c = self._open_write()
                try:
                    c.execute("BEGIN IMMEDIATE")
                    c.execute("UPDATE catalog_items SET thumb_file=NULL")
                    c.execute("COMMIT")
                except BaseException:
                    if c.in_transaction:
                        c.execute("ROLLBACK")
                    raise
                finally:
                    c.close()
        return removed

    def clear_all(self) -> None:
        if self.readonly:
            raise ValueError("DiscoverCache is read-only")
        with self._lock:
            tdir = Path(self.thumbs_path)
            if tdir.is_dir():
                for p in list(tdir.iterdir()):
                    if p.is_file():
                        try:
                            p.unlink()
                        except OSError:
                            pass
                try:
                    tdir.rmdir()
                except OSError:
                    pass
            for suffix in ("", "-journal", "-wal", "-shm"):
                p = self.db_path + suffix
                if os.path.exists(p):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
