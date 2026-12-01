"""Offline recommendation, brand-follow, and discover-feedback core (stdlib only).

All extra tables (``brand_follows``, ``discover_feedback``) are created on
demand so ``PRAGMA user_version`` stays at 6 and read-only libraries work
without mutating the database file.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Iterable

from . import meta, records
from .domain import utc_now

_SITE_RANK: dict[str, int] = {s: -idx for idx, s in enumerate(records.SITE_ORDER)}

GROUP_WEIGHTS: dict[int, float] = {
    4: 1.35,  # H 内容
    1: 1.15,  # 题材
    2: 1.15,  # 角色
    3: 0.85,  # 系统
    5: 0.70,  # 其他
}
UNMAPPED_SOURCE_TAG_WEIGHT = 0.75
TAG_SIM_WEIGHT = 0.65
SAME_BRAND_WEIGHT = 0.22
RELATED_WEIGHT = 0.25

_CREATE_FOLLOWS_SQL = """CREATE TABLE IF NOT EXISTS brand_follows(
  brand_id INTEGER PRIMARY KEY REFERENCES brands(id) ON DELETE CASCADE,
  followed_at TEXT NOT NULL,
  last_seen_at TEXT
)"""

_CREATE_FEEDBACK_SQL = """CREATE TABLE IF NOT EXISTS discover_feedback(
  site TEXT NOT NULL CHECK(site IN ('dlsite','vndb','bangumi','steam','f95')),
  site_id TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('wishlist','dismissed')),
  updated_at TEXT NOT NULL,
  PRIMARY KEY(site, site_id)
)"""

_VALID_FEEDBACK_STATES = frozenset({"wishlist", "dismissed"})


@dataclass(frozen=True)
class BrandFollow:
    brand_id: int
    followed_at: str
    last_seen_at: str | None


@dataclass(frozen=True)
class DiscoverFeedback:
    site: str
    site_id: str
    state: str
    updated_at: str


@dataclass(frozen=True)
class RecItem:
    in_library: bool
    work_id: int | None
    site: str | None
    site_id: str | None
    url: str
    title: str
    translated_title: str | None
    brand_names: tuple[str, ...]
    brand_ids: tuple[int, ...]
    release_date: str | None
    score: float
    reasons: tuple[str, ...]
    same_brand: bool
    thumb_path: str | None
    summary: str | None
    tags: tuple[str, ...]
    feedback: str | None
    is_new: bool = False


@dataclass(frozen=True)
class DiscoverSnapshot:
    follows: dict[int, BrandFollow] = field(default_factory=dict)
    feedback: dict[tuple[str, str], DiscoverFeedback] = field(default_factory=dict)
    brand_links: dict[int, list[tuple[str, str]]] = field(default_factory=dict)
    work_source_tags: dict[int, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    source_tag_map: dict[tuple[str, str], tuple[int | None, str, str]] = field(default_factory=dict)
    ignored_source_tags: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    work_tag_blocks: dict[int, frozenset[int]] = field(default_factory=dict)
    catalog_items: dict[tuple[str, str], object] = field(default_factory=dict)
    catalog_brands: dict[tuple[str, str], tuple[object, ...]] = field(default_factory=dict)
    catalog_tags: dict[tuple[str, str], tuple[object, ...]] = field(default_factory=dict)
    catalog_relations: dict[tuple[str, str], tuple[object, ...]] = field(default_factory=dict)
    cache_stats: object | None = None
    thumbs_dir: str | None = None


def empty_snapshot() -> DiscoverSnapshot:
    return DiscoverSnapshot()


def _table_exists(c, name: str) -> bool:
    return c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone() is not None


def list_brand_follows(lib) -> dict[int, BrandFollow]:
    """Read followed brands without creating tables or writing."""
    if lib.schema_version < 3:
        return {}
    with lib.connection() as c:
        if not _table_exists(c, "brand_follows"):
            return {}
        rows = c.execute(
            "SELECT f.brand_id, f.followed_at, f.last_seen_at "
            "FROM brand_follows f JOIN brands b ON b.id = f.brand_id "
            "ORDER BY f.brand_id"
        ).fetchall()
    return {r[0]: BrandFollow(r[0], r[1], r[2]) for r in rows}


def set_brand_follow(lib, brand_id: int, followed: bool) -> None:
    if lib.schema_version < 3:
        raise ValueError("Library needs version 3")
    with lib.transaction() as c:
        meta._row(c, "brands", brand_id)
        if not followed:
            if _table_exists(c, "brand_follows"):
                c.execute("DELETE FROM brand_follows WHERE brand_id=?", (brand_id,))
            return
        c.execute(_CREATE_FOLLOWS_SQL)
        now = utc_now()
        c.execute(
            "INSERT INTO brand_follows(brand_id, followed_at, last_seen_at) VALUES(?,?,?) "
            "ON CONFLICT(brand_id) DO NOTHING",
            (brand_id, now, now),
        )


def mark_brand_seen(lib, brand_id: int | None = None) -> None:
    if lib.schema_version < 3:
        raise ValueError("Library needs version 3")
    with lib.transaction() as c:
        if not _table_exists(c, "brand_follows"):
            return
        now = utc_now()
        if brand_id is None:
            c.execute("UPDATE brand_follows SET last_seen_at=?", (now,))
        else:
            meta._row(c, "brands", brand_id)
            c.execute("UPDATE brand_follows SET last_seen_at=? WHERE brand_id=?", (now, brand_id))


def list_feedback(lib) -> dict[tuple[str, str], DiscoverFeedback]:
    """Read user wishlist/dismissed marks without mutating the library."""
    with lib.connection() as c:
        if not _table_exists(c, "discover_feedback"):
            return {}
        rows = c.execute(
            "SELECT site, site_id, state, updated_at FROM discover_feedback"
        ).fetchall()
    return {(r[0], r[1]): DiscoverFeedback(r[0], r[1], r[2], r[3]) for r in rows}


def set_feedback(lib, site: str, site_id: str, state: str | None) -> None:
    if site not in records.SITES:
        raise ValueError(f"Unknown site: {site!r}")
    sid = str(site_id or "").strip()
    if not sid:
        raise ValueError("site_id must not be empty")
    if state is not None and state not in _VALID_FEEDBACK_STATES:
        raise ValueError(f"Invalid feedback state: {state!r}")
    with lib.transaction() as c:
        if state is None:
            if _table_exists(c, "discover_feedback"):
                c.execute("DELETE FROM discover_feedback WHERE site=? AND site_id=?", (site, sid))
            return
        c.execute(_CREATE_FEEDBACK_SQL)
        c.execute(
            "INSERT INTO discover_feedback(site, site_id, state, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(site, site_id) DO UPDATE SET state=excluded.state, updated_at=excluded.updated_at",
            (site, sid, state, utc_now()),
        )


def _load_catalog_readonly(lib):
    """Hook for discover_cache (Phase 2); returns empty data when unavailable."""
    try:
        from . import discover_cache
    except ImportError:
        return {}, {}, {}, {}, None, None
    cache = discover_cache.DiscoverCache(lib.path, lib.uuid, readonly=True)
    data = cache.load_all()
    stats = cache.stats()
    return (
        data.items,
        data.brands,
        data.tags,
        data.relations,
        stats,
        discover_cache.thumbs_dir(lib.path),
    )


def load_discover_snapshot(lib) -> DiscoverSnapshot:
    follows = list_brand_follows(lib)
    feedback = list_feedback(lib)
    brand_links: dict[int, list[tuple[str, str]]] = defaultdict(list)
    work_source_tags: dict[int, tuple[tuple[str, str], ...]] = {}
    source_tag_map: dict[tuple[str, str], tuple[int | None, str, str]] = {}
    ignored_source_tags: set[tuple[str, str]] = set()
    work_tag_blocks: dict[int, frozenset[int]] = {}
    if lib.schema_version >= 4:
        with lib.connection() as c:
            for site, sid, bid in c.execute(
                "SELECT site, site_id, brand_id FROM brand_links ORDER BY brand_id, site, site_id"
            ):
                brand_links[bid].append((site, sid))
            for site, tag_key, text, suggestion, action, tag_id in c.execute(
                "SELECT site, tag_key, text, suggestion, action, tag_id FROM source_tags"
            ):
                key = (site, tag_key)
                if action == "ignore":
                    ignored_source_tags.add(key)
                    source_tag_map[key] = (None, text, suggestion)
                else:
                    source_tag_map[key] = (tag_id if action == "map" else None, text, suggestion)
            wst = defaultdict(list)
            for wid, site, tag_key in c.execute(
                "SELECT work_id, site, tag_key FROM work_source_tags ORDER BY work_id, site, tag_key"
            ):
                wst[wid].append((site, tag_key))
            work_source_tags = {wid: tuple(vals) for wid, vals in wst.items()}
            blocks = defaultdict(set)
            for wid, tid in c.execute("SELECT work_id, tag_id FROM work_tag_blocks"):
                blocks[wid].add(tid)
            work_tag_blocks = {wid: frozenset(tids) for wid, tids in blocks.items()}
    items, c_brands, c_tags, c_rels, stats, thumbs = _load_catalog_readonly(lib)
    return DiscoverSnapshot(
        follows=follows,
        feedback=feedback,
        brand_links=dict(brand_links),
        work_source_tags=work_source_tags,
        source_tag_map=source_tag_map,
        ignored_source_tags=frozenset(ignored_source_tags),
        work_tag_blocks=work_tag_blocks,
        catalog_items=items,
        catalog_brands=c_brands,
        catalog_tags=c_tags,
        catalog_relations=c_rels,
        cache_stats=stats,
        thumbs_dir=thumbs,
    )


def _brand_map(brands) -> dict[int, meta.Brand]:
    if isinstance(brands, dict):
        return brands
    return {b.id: b for b in brands}


def _tag_map(tags) -> dict[int, meta.Tag]:
    if isinstance(tags, dict):
        return tags
    return {t.id: t for t in tags}


def _work_map(works) -> dict[int, object]:
    if isinstance(works, dict):
        return works
    return {w.id: w for w in works}


def _work_title_keys(works_by_id: dict[int, object], infos: dict[int, object]) -> dict[str, int]:
    """Map normalized non-trivial title keys to local work IDs for dedup."""
    out: dict[str, int] = {}
    for wid, w in works_by_id.items():
        if getattr(w, "hidden", False):
            continue
        k = records.match_key(getattr(w, "title", "") or "")
        if len(k) >= 4:
            out.setdefault(k, wid)
        info = infos.get(wid)
        if info is not None:
            for t, _kind, _site in getattr(info, "titles", ()) or ():
                tk = records.match_key(t or "")
                if len(tk) >= 4:
                    out.setdefault(tk, wid)
    return out


def _local_features(
    wid: int,
    metas: dict[int, meta.WorkMeta],
    tags_by_id: dict[int, meta.Tag],
    snapshot: DiscoverSnapshot,
) -> tuple[dict[tuple, float], dict[tuple, str]]:
    """Return ({feature_key: base_weight}, {feature_key: display_label}) for a local work."""
    feats: dict[tuple, float] = {}
    labels: dict[tuple, str] = {}
    wm = metas.get(wid)
    blocked = snapshot.work_tag_blocks.get(wid, frozenset())
    if wm is not None:
        for tid in wm.tag_ids:
            tag = tags_by_id.get(tid)
            if tag is None:
                continue
            fk = ("tag", tid)
            feats[fk] = GROUP_WEIGHTS.get(tag.group_id, 0.70)
            labels[fk] = tag.name
    for site, tag_key in snapshot.work_source_tags.get(wid, ()):
        if (site, tag_key) in snapshot.ignored_source_tags:
            continue
        mapped = snapshot.source_tag_map.get((site, tag_key))
        if mapped is not None:
            tid, text, suggestion = mapped
            if tid is not None and tid in tags_by_id:
                if tid in blocked:
                    continue
                fk = ("tag", tid)
                feats.setdefault(fk, GROUP_WEIGHTS.get(tags_by_id[tid].group_id, 0.70))
                labels.setdefault(fk, tags_by_id[tid].name)
                continue
            label = suggestion or text or tag_key
        else:
            label = tag_key
        fk = ("src", site, tag_key)
        feats.setdefault(fk, UNMAPPED_SOURCE_TAG_WEIGHT)
        labels.setdefault(fk, label)
    return feats, labels


def _catalog_features(
    key: tuple[str, str],
    tags_by_id: dict[int, meta.Tag],
    snapshot: DiscoverSnapshot,
) -> tuple[dict[tuple, float], dict[tuple, str], tuple[str, ...]]:
    feats: dict[tuple, float] = {}
    labels: dict[tuple, str] = {}
    display_tags: list[str] = []
    seen_display: set[str] = set()
    for ct in snapshot.catalog_tags.get(key, ()):
        site, tag_key = key[0], getattr(ct, "tag_key", "")
        if not tag_key or (site, tag_key) in snapshot.ignored_source_tags:
            continue
        raw_weight = getattr(ct, "weight", 1.0)
        try:
            scale = max(0.3, min(1.5, float(raw_weight)))
        except (TypeError, ValueError):
            scale = 1.0
        tag_text = getattr(ct, "tag_text", "") or tag_key
        mapped = snapshot.source_tag_map.get((site, tag_key))
        if mapped is not None and mapped[0] is not None and mapped[0] in tags_by_id:
            tid = mapped[0]
            tag = tags_by_id[tid]
            fk = ("tag", tid)
            weight = GROUP_WEIGHTS.get(tag.group_id, 0.70) * scale
            label = tag.name
        else:
            fk = ("src", site, tag_key)
            weight = UNMAPPED_SOURCE_TAG_WEIGHT * scale
            label = (mapped[2] or mapped[1]) if mapped is not None else tag_text
            if site == "vndb" and (mapped is None or not mapped[2]):
                label = records.tag_translation(tag_text)
        if fk not in feats or weight > feats[fk]:
            feats[fk] = weight
            labels[fk] = label
        nk = meta.name_key(label)
        if nk and nk not in seen_display:
            seen_display.add(nk)
            display_tags.append(label)
    return feats, labels, tuple(display_tags)


def _brand_identity_for_brand(
    brand_id: int,
    brands_by_id: dict[int, meta.Brand],
    snapshot: DiscoverSnapshot,
) -> tuple[set[tuple[str, str]], set[str]]:
    site_links: set[tuple[str, str]] = set(snapshot.brand_links.get(brand_id, ()))
    name_keys: set[str] = set()
    b = brands_by_id.get(brand_id)
    if b is not None:
        for n in (b.name, *b.aliases):
            k = meta.name_key(n)
            if k:
                name_keys.add(k)
    return site_links, name_keys


def _brand_identity_for_work(
    wid: int,
    works_by_id: dict[int, object],
    metas: dict[int, meta.WorkMeta],
    brands_by_id: dict[int, meta.Brand],
    snapshot: DiscoverSnapshot,
) -> tuple[set[int], set[tuple[str, str]], set[str]]:
    wm = metas.get(wid)
    brand_ids = set(wm.brand_ids) if wm is not None else set()
    site_links: set[tuple[str, str]] = set()
    name_keys: set[str] = set()
    for bid in brand_ids:
        sl, nk = _brand_identity_for_brand(bid, brands_by_id, snapshot)
        site_links.update(sl)
        name_keys.update(nk)
    if not brand_ids and wid in works_by_id:
        dev = getattr(works_by_id[wid], "developer", "") or ""
        cleaned = meta.clean_developer(dev)
        dk = meta.name_key(cleaned)
        if len(dk) >= 2 and dk not in meta.IGNORE_WORDS:
            name_keys.add(dk)
    return brand_ids, site_links, name_keys


def _catalog_matches_brand(
    key: tuple[str, str],
    target_site_links: set[tuple[str, str]],
    target_name_keys: set[str],
    snapshot: DiscoverSnapshot,
) -> bool:
    for cb in snapshot.catalog_brands.get(key, ()):
        bsid = getattr(cb, "brand_site_id", None)
        if bsid and (key[0], bsid) in target_site_links:
            return True
        bk = getattr(cb, "brand_key", None) or meta.name_key(getattr(cb, "brand_name", "") or "")
        if bk and bk in target_name_keys:
            return True
    return False


def _thumb_path(item, snapshot: DiscoverSnapshot) -> str | None:
    thumb_file = getattr(item, "thumb_file", None)
    if not thumb_file or not snapshot.thumbs_dir:
        return None
    p = Path(snapshot.thumbs_dir) / thumb_file
    return str(p) if p.is_file() else None


def radar_is_new(
    release_date: str | None,
    first_seen_at: str,
    followed_at: str,
    last_seen_at: str | None,
) -> bool:
    """Return True if an item counts as a new release for radar notifications."""
    baseline = last_seen_at or followed_at
    if not first_seen_at or not followed_at or not baseline or first_seen_at <= baseline:
        return False
    if not release_date or not str(release_date).strip():
        return False
    raw = str(release_date).strip()
    m_full = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
    m_ym = re.match(r"^(\d{4})-(\d{2})$", raw)
    m_y = re.match(r"^(\d{4})$", raw)
    try:
        if m_full:
            norm_release = date(int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))).isoformat()
        elif m_ym:
            norm_release = date(int(m_ym.group(1)), int(m_ym.group(2)), 1).isoformat()
        elif m_y:
            norm_release = date(int(m_y.group(1)), 1, 1).isoformat()
        else:
            return False
        followed_date = date.fromisoformat(str(followed_at)[:10])
    except (TypeError, ValueError):
        return False
    cutoff = (followed_date - timedelta(days=90)).isoformat()
    if norm_release < cutoff:
        return False
    return True


def _is_item_new(item, brand_ids: tuple[int, ...], snapshot: DiscoverSnapshot) -> bool:
    first_seen = getattr(item, "first_seen_at", None) or ""
    if not first_seen or not brand_ids:
        return False
    release_date = getattr(item, "release_date", None)
    for bid in brand_ids:
        follow = snapshot.follows.get(bid)
        if follow is None:
            continue
        if radar_is_new(release_date, first_seen, follow.followed_at, follow.last_seen_at):
            return True
    return False


def _local_release(wid: int, infos: dict[int, object]) -> str | None:
    info = infos.get(wid)
    return getattr(info, "release_date", None) if info is not None else None


def _local_summary(wid: int, infos: dict[int, object]) -> str | None:
    info = infos.get(wid)
    return getattr(info, "summary", None) if info is not None else None


def _local_brand_names(
    wid: int,
    works_by_id: dict[int, object],
    metas: dict[int, meta.WorkMeta],
    brands_by_id: dict[int, meta.Brand],
) -> tuple[tuple[int, ...], tuple[str, ...]]:
    wm = metas.get(wid)
    bids = tuple(bid for bid in (wm.brand_ids if wm is not None else ()) if bid in brands_by_id)
    if bids:
        return bids, tuple(brands_by_id[bid].name for bid in bids)
    dev = (getattr(works_by_id.get(wid), "developer", "") or "").strip()
    return (), (dev,) if dev else ()


def _catalog_brand_match_ids(
    key: tuple[str, str],
    brands_by_id: dict[int, meta.Brand],
    snapshot: DiscoverSnapshot,
) -> tuple[tuple[int, ...], tuple[str, ...]]:
    matched_ids: list[int] = []
    names: list[str] = []
    seen_names: set[str] = set()
    link_to_brand: dict[tuple[str, str], int] = {}
    name_to_brand: dict[str, int] = {}
    for bid, sls in snapshot.brand_links.items():
        for sl in sls:
            link_to_brand.setdefault(sl, bid)
    for bid, b in brands_by_id.items():
        for n in (b.name, *b.aliases):
            k = meta.name_key(n)
            if k:
                name_to_brand.setdefault(k, bid)
    for cb in snapshot.catalog_brands.get(key, ()):
        bsid = getattr(cb, "brand_site_id", None)
        bname = (getattr(cb, "brand_name", "") or "").strip()
        bkey = getattr(cb, "brand_key", None) or (meta.name_key(bname) if bname else "")
        bid = link_to_brand.get((key[0], bsid)) if bsid else None
        if bid is None and bkey:
            bid = name_to_brand.get(bkey)
        if bid is not None and bid not in matched_ids:
            matched_ids.append(bid)
        shown = brands_by_id[bid].name if bid is not None and bid in brands_by_id else bname
        if shown:
            sk = meta.name_key(shown)
            if sk not in seen_names:
                seen_names.add(sk)
                names.append(shown)
    return tuple(matched_ids), tuple(names)


def _relation_map_for_work(
    work_id: int,
    links: dict[int, dict[str, str]],
    snapshot: DiscoverSnapshot,
) -> dict[tuple[str, str], tuple[str, float]]:
    """Return {(dst_site, dst_site_id): (kind, weight)} for a work's bound links."""
    out: dict[tuple[str, str], tuple[str, float]] = {}
    work_links = links.get(work_id) or {}
    for site, sid in work_links.items():
        for rel in snapshot.catalog_relations.get((site, sid), ()):
            dst = (getattr(rel, "dst_site", ""), getattr(rel, "dst_site_id", ""))
            if not dst[0] or not dst[1] or dst == (site, sid):
                continue
            kind = getattr(rel, "kind", "similar") or "similar"
            w = float(getattr(rel, "weight", 1.0) or 1.0)
            if dst not in out or w > out[dst][1]:
                out[dst] = (kind, w)
    return out


def _reason_list(
    shared_feats: list[tuple[float, str]],
    same_brand: bool,
    rel_kind: str | None,
) -> tuple[str, ...]:
    reasons: list[str] = []
    seen: set[str] = set()

    def add(label: str) -> None:
        k = meta.name_key(label)
        if k and k not in seen:
            seen.add(k)
            reasons.append(label)

    if rel_kind is not None:
        add("系列关联" if rel_kind in ("sequel", "prequel", "parent", "side") else "站点关联")
    if same_brand:
        add("同厂商")
    shared_feats.sort(key=lambda pair: (-pair[0], pair[1]))
    for _contrib, label in shared_feats:
        if len(reasons) >= 3:
            break
        add(label)
    return tuple(reasons[:3])


def _cosine_similarity(
    a_vecs: dict[tuple, float],
    a_norm: float,
    b_vecs: dict[tuple, float],
    b_norm: float,
    b_labels: dict[tuple, str],
) -> tuple[float, list[tuple[float, str]]]:
    if a_norm <= 0.0 or b_norm <= 0.0:
        return 0.0, []
    dot = 0.0
    shared: list[tuple[float, str]] = []
    for fk, aw in a_vecs.items():
        bw = b_vecs.get(fk)
        if bw is not None:
            prod = aw * bw
            dot += prod
            shared.append((prod, b_labels.get(fk, str(fk))))
    return dot / (a_norm * b_norm), shared


def _build_local_rec(
    wid: int,
    w,
    score: float,
    reasons: tuple[str, ...],
    same_brand: bool,
    metas: dict[int, meta.WorkMeta],
    brands_by_id: dict[int, meta.Brand],
    tags_by_id: dict[int, meta.Tag],
    infos: dict[int, object],
    links: dict[int, dict[str, str]],
    works_by_id: dict[int, object],
) -> RecItem:
    bids, bnames = _local_brand_names(wid, works_by_id, metas, brands_by_id)
    wm = metas.get(wid)
    tag_names = tuple(tags_by_id[tid].name for tid in (wm.tag_ids if wm else ()) if tid in tags_by_id)
    work_links = links.get(wid) or {}
    pref_site = next((s for s in records.SITE_ORDER if s in work_links), None)
    pref_sid = work_links.get(pref_site) if pref_site else None
    url = records.site_url(pref_site, pref_sid) if pref_site and pref_sid else ""
    info = infos.get(wid)
    trans = None
    if info is not None:
        for title, kind, _site in getattr(info, "titles", ()) or ():
            if kind == "translated" and meta.name_key(title) != meta.name_key(w.title):
                trans = title
                break
    return RecItem(
        in_library=True,
        work_id=wid,
        site=pref_site,
        site_id=pref_sid,
        url=url,
        title=w.title,
        translated_title=trans,
        brand_names=bnames,
        brand_ids=bids,
        release_date=_local_release(wid, infos),
        score=score,
        reasons=reasons,
        same_brand=same_brand,
        thumb_path=None,
        summary=_local_summary(wid, infos),
        tags=tag_names,
        feedback=None,
        is_new=False,
    )


def _build_external_rec(
    key: tuple[str, str],
    item,
    score: float,
    reasons: tuple[str, ...],
    same_brand: bool,
    display_tags: tuple[str, ...],
    brands_by_id: dict[int, meta.Brand],
    snapshot: DiscoverSnapshot,
) -> RecItem:
    site, site_id = key
    bids, bnames = _catalog_brand_match_ids(key, brands_by_id, snapshot)
    fb = snapshot.feedback.get(key)
    return RecItem(
        in_library=False,
        work_id=None,
        site=site,
        site_id=site_id,
        url=getattr(item, "url", "") or records.site_url(site, site_id),
        title=getattr(item, "title", "") or site_id,
        translated_title=getattr(item, "translated_title", None),
        brand_names=bnames,
        brand_ids=bids,
        release_date=getattr(item, "release_date", None),
        score=score,
        reasons=reasons,
        same_brand=same_brand,
        thumb_path=_thumb_path(item, snapshot),
        summary=getattr(item, "summary", None),
        tags=display_tags,
        feedback=fb.state if fb is not None else None,
        is_new=_is_item_new(item, bids, snapshot),
    )


def _local_ext_dedup_keys(
    works_by_id: dict[int, object],
    infos: dict[int, object],
    links: dict[int, dict[str, str]],
) -> tuple[dict[tuple[str, str], int], dict[str, int]]:
    bound_map: dict[tuple[str, str], int] = {}
    for wid, site_map in links.items():
        for site, sid in (site_map or {}).items():
            bound_map[(site, sid)] = wid
    title_map = _work_title_keys(works_by_id, infos)
    return bound_map, title_map


def _is_external_in_library(
    key: tuple[str, str],
    item,
    bound_map: dict[tuple[str, str], int],
    title_map: dict[str, int],
) -> int | None:
    if key in bound_map:
        return bound_map[key]
    for raw in (getattr(item, "title", None), getattr(item, "translated_title", None)):
        tk = records.match_key(raw or "")
        if len(tk) >= 4 and tk in title_map:
            return title_map[tk]
    return None


@dataclass(frozen=True)
class _IndexedLocal:
    work_id: int
    vec: dict[tuple, float]
    norm: float
    labels: dict[tuple, str]
    brand_ids_set: frozenset[int]
    site_links_set: frozenset[tuple[str, str]]
    brand_keys_set: frozenset[str]
    work_links_items: tuple[tuple[str, str], ...]
    title: str
    title_casefold: str
    translated_title: str | None
    brand_names: tuple[str, ...]
    brand_ids: tuple[int, ...]
    release_date: str | None
    release_sort_int: int
    url: str
    pref_site: str | None
    pref_sid: str | None
    summary: str | None
    tags: tuple[str, ...]


@dataclass(frozen=True)
class _IndexedExt:
    key: tuple[str, str]
    vec: dict[tuple, float]
    norm: float
    cb_site_links: tuple[tuple[str, str], ...]
    cb_brand_keys: tuple[str, ...]
    title_match_key: str
    site_rank: int
    release_date: str | None
    release_sort_int: int
    title_casefold: str
    is_new: bool
    brand_rec: RecItem


@dataclass(frozen=True)
class RecIndex:
    """Precomputed TF-IDF vectors, inverted postings, dedup maps, and brand groups."""

    works_by_id: dict[int, object]
    metas: dict[int, meta.WorkMeta]
    brands_by_id: dict[int, meta.Brand]
    tags_by_id: dict[int, meta.Tag]
    infos: dict[int, object]
    links: dict[int, dict[str, str]]
    snapshot: DiscoverSnapshot
    local_items: tuple[_IndexedLocal, ...]
    local_idx_by_wid: dict[int, int]
    ext_items: tuple[_IndexedExt, ...]
    ext_idx_by_key: dict[tuple[str, str], int]
    local_postings: dict[tuple, tuple[tuple[int, float], ...]]
    ext_postings: dict[tuple, tuple[tuple[int, float], ...]]
    local_by_brand_id: dict[int, tuple[int, ...]]
    local_by_brand_key: dict[str, tuple[int, ...]]
    local_by_link: dict[tuple[str, str], tuple[int, ...]]
    ext_by_site_link: dict[tuple[str, str], tuple[int, ...]]
    ext_by_brand_key: dict[str, tuple[int, ...]]
    local_ids_by_brand: dict[int, tuple[int, ...]]
    brand_ext_indices: dict[int, tuple[int, ...]]


def _release_sort_int(release_date: str | None) -> int:
    if release_date and release_date[:4].isdigit():
        return int(release_date.replace("-", ""))
    return 0


def _local_release_sort_int(release_date: str | None) -> int:
    if release_date and release_date[:4].isdigit():
        return int(release_date.replace("-", "")[:8])
    return 0


def build_rec_index(
    works,
    metas: dict[int, meta.WorkMeta],
    brands,
    tags,
    infos: dict[int, object],
    links: dict[int, dict[str, str]],
    snapshot: DiscoverSnapshot,
) -> RecIndex:
    """Precompute TF-IDF vectors, dedup tables, and brand groupings for fast queries."""
    works_by_id = _work_map(works)
    brands_by_id = _brand_map(brands)
    tags_by_id = _tag_map(tags)

    bound_map, title_map = _local_ext_dedup_keys(works_by_id, infos, links)

    # Prebuild brand lookup tables once (matches _catalog_brand_match_ids & _brand_identity_for_brand).
    nk_cache: dict[str, str] = {}

    def nkey(s: str) -> str:
        res = nk_cache.get(s)
        if res is None:
            res = meta.name_key(s)
            nk_cache[s] = res
        return res

    link_to_brand: dict[tuple[str, str], int] = {}
    name_to_brand: dict[str, int] = {}
    for bid, sls in snapshot.brand_links.items():
        for sl in sls:
            link_to_brand.setdefault(sl, bid)
    for bid, b in brands_by_id.items():
        for n in (b.name, *b.aliases):
            k = nkey(n)
            if k:
                name_to_brand.setdefault(k, bid)

    site_link_to_all_bids: dict[tuple[str, str], list[int]] = defaultdict(list)
    name_key_to_all_bids: dict[str, list[int]] = defaultdict(list)
    for bid, b in brands_by_id.items():
        for sl in snapshot.brand_links.get(bid, ()):
            site_link_to_all_bids[sl].append(bid)
        seen_bk: set[str] = set()
        for n in (b.name, *b.aliases):
            k = nkey(n)
            if k and k not in seen_bk:
                seen_bk.add(k)
                name_key_to_all_bids[k].append(bid)

    # Scan thumbs directory once to avoid thousands of stat() syscalls.
    thumbs_dir = snapshot.thumbs_dir
    thumb_files: set[str] | None = None
    if thumbs_dir and os.path.isdir(thumbs_dir):
        try:
            thumb_files = {e.name for e in os.scandir(thumbs_dir) if e.is_file()}
        except OSError:
            thumb_files = None

    # Precompute catalog tag translations cache and display tags.
    tag_trans_cache: dict[str, str] = {}

    def tag_trans(t: str) -> str:
        res = tag_trans_cache.get(t)
        if res is None:
            res = records.tag_translation(t)
            tag_trans_cache[t] = res
        return res

    raw_local: list[tuple[int, object, dict[tuple, float], dict[tuple, str]]] = []
    df: Counter[tuple] = Counter()

    for wid, w in works_by_id.items():
        if getattr(w, "hidden", False):
            continue
        f, lbl = _local_features(wid, metas, tags_by_id, snapshot)
        raw_local.append((wid, w, f, lbl))
        df.update(f.keys())

    raw_ext: list[tuple[tuple[str, str], object, dict[tuple, float], tuple[str, ...]]] = []
    for key, item in snapshot.catalog_items.items():
        fb = snapshot.feedback.get(key)
        if fb is not None and fb.state == "dismissed":
            continue
        if _is_external_in_library(key, item, bound_map, title_map) is not None:
            continue
        # Inline _catalog_features using cached nkey/tag_trans.
        site = key[0]
        feats: dict[tuple, float] = {}
        display_tags: list[str] = []
        seen_display: set[str] = set()
        for ct in snapshot.catalog_tags.get(key, ()):
            tag_key = getattr(ct, "tag_key", "")
            if not tag_key or (site, tag_key) in snapshot.ignored_source_tags:
                continue
            raw_weight = getattr(ct, "weight", 1.0)
            try:
                scale = max(0.3, min(1.5, float(raw_weight)))
            except (TypeError, ValueError):
                scale = 1.0
            tag_text = getattr(ct, "tag_text", "") or tag_key
            mapped = snapshot.source_tag_map.get((site, tag_key))
            if mapped is not None and mapped[0] is not None and mapped[0] in tags_by_id:
                tid = mapped[0]
                tag = tags_by_id[tid]
                fk = ("tag", tid)
                weight = GROUP_WEIGHTS.get(tag.group_id, 0.70) * scale
                label = tag.name
            else:
                fk = ("src", site, tag_key)
                weight = UNMAPPED_SOURCE_TAG_WEIGHT * scale
                label = (mapped[2] or mapped[1]) if mapped is not None else tag_text
                if site == "vndb" and (mapped is None or not mapped[2]):
                    label = tag_trans(tag_text)
            if fk not in feats or weight > feats[fk]:
                feats[fk] = weight
            nk = nkey(label)
            if nk and nk not in seen_display:
                seen_display.add(nk)
                display_tags.append(label)
        raw_ext.append((key, item, feats, tuple(display_tags)))
        df.update(feats.keys())

    n_docs = max(1, len(raw_local) + len(raw_ext))
    idf = {fk: math.log((n_docs + 1.0) / (cnt + 1.0)) + 1.0 for fk, cnt in df.items()}

    local_items: list[_IndexedLocal] = []
    local_idx_by_wid: dict[int, int] = {}
    local_postings_mut: dict[tuple, list[tuple[int, float]]] = defaultdict(list)
    local_by_brand_id_mut: dict[int, list[int]] = defaultdict(list)
    local_by_brand_key_mut: dict[str, list[int]] = defaultdict(list)
    local_by_link_mut: dict[tuple[str, str], list[int]] = defaultdict(list)
    local_ids_by_brand_mut: dict[int, list[int]] = defaultdict(list)

    for li, (wid, w, f, lbl) in enumerate(raw_local):
        local_idx_by_wid[wid] = li
        vec = {fk: wt * idf.get(fk, 1.0) for fk, wt in f.items()}
        norm = math.sqrt(sum(v * v for v in vec.values()))
        for fk, vw in vec.items():
            local_postings_mut[fk].append((li, vw))

        c_brand_ids, c_site_links, c_brand_keys = _brand_identity_for_work(
            wid, works_by_id, metas, brands_by_id, snapshot
        )
        for bid in c_brand_ids:
            local_by_brand_id_mut[bid].append(li)
            if bid in brands_by_id:
                local_ids_by_brand_mut[bid].append(wid)
        for bk in c_brand_keys:
            local_by_brand_key_mut[bk].append(li)

        work_links = links.get(wid) or {}
        wl_items = tuple(work_links.items())
        for s, sid in wl_items:
            local_by_link_mut[(s, sid)].append(li)

        bids, bnames = _local_brand_names(wid, works_by_id, metas, brands_by_id)
        wm = metas.get(wid)
        tag_names = tuple(tags_by_id[tid].name for tid in (wm.tag_ids if wm else ()) if tid in tags_by_id)
        pref_site = next((s for s in records.SITE_ORDER if s in work_links), None)
        pref_sid = work_links.get(pref_site) if pref_site else None
        url = records.site_url(pref_site, pref_sid) if pref_site and pref_sid else ""
        info = infos.get(wid)
        trans = None
        if info is not None:
            for title_val, kind_val, _site in getattr(info, "titles", ()) or ():
                if kind_val == "translated" and nkey(title_val) != nkey(w.title):
                    trans = title_val
                    break
        rel_date = getattr(info, "release_date", None) if info is not None else None
        summary = getattr(info, "summary", None) if info is not None else None

        local_items.append(
            _IndexedLocal(
                work_id=wid,
                vec=vec,
                norm=norm,
                labels=lbl,
                brand_ids_set=frozenset(c_brand_ids),
                site_links_set=frozenset(c_site_links),
                brand_keys_set=frozenset(c_brand_keys),
                work_links_items=wl_items,
                title=w.title,
                title_casefold=w.title.casefold(),
                translated_title=trans,
                brand_names=bnames,
                brand_ids=bids,
                release_date=rel_date,
                release_sort_int=_release_sort_int(rel_date),
                url=url,
                pref_site=pref_site,
                pref_sid=pref_sid,
                summary=summary,
                tags=tag_names,
            )
        )

    ext_items: list[_IndexedExt] = []
    ext_idx_by_key: dict[tuple[str, str], int] = {}
    ext_postings_mut: dict[tuple, list[tuple[int, float]]] = defaultdict(list)
    ext_by_site_link_mut: dict[tuple[str, str], list[int]] = defaultdict(list)
    ext_by_brand_key_mut: dict[str, list[int]] = defaultdict(list)
    brand_ext_mut: dict[int, list[int]] = defaultdict(list)

    for ei, (key, item, f, display_tags) in enumerate(raw_ext):
        site, site_id = key
        ext_idx_by_key[key] = ei
        vec = {fk: wt * idf.get(fk, 1.0) for fk, wt in f.items()}
        norm = math.sqrt(sum(v * v for v in vec.values()))
        for fk, vw in vec.items():
            ext_postings_mut[fk].append((ei, vw))

        matched_ids: list[int] = []
        bnames: list[str] = []
        seen_bnames: set[str] = set()
        cb_sls: list[tuple[str, str]] = []
        cb_bks: list[str] = []
        matched_bids_for_ei: set[int] = set()
        for cb in snapshot.catalog_brands.get(key, ()):
            bsid = getattr(cb, "brand_site_id", None)
            bname = (getattr(cb, "brand_name", "") or "").strip()
            bkey = getattr(cb, "brand_key", None) or (nkey(bname) if bname else "")
            if bsid:
                sl = (site, bsid)
                cb_sls.append(sl)
                ext_by_site_link_mut[sl].append(ei)
                for obid in site_link_to_all_bids.get(sl, ()):
                    matched_bids_for_ei.add(obid)
            if bkey:
                cb_bks.append(bkey)
                ext_by_brand_key_mut[bkey].append(ei)
                for obid in name_key_to_all_bids.get(bkey, ()):
                    matched_bids_for_ei.add(obid)
            bid = link_to_brand.get((site, bsid)) if bsid else None
            if bid is None and bkey:
                bid = name_to_brand.get(bkey)
            if bid is not None and bid not in matched_ids:
                matched_ids.append(bid)
            shown = brands_by_id[bid].name if bid is not None and bid in brands_by_id else bname
            if shown:
                sk = nkey(shown)
                if sk not in seen_bnames:
                    seen_bnames.add(sk)
                    bnames.append(shown)

        for obid in matched_bids_for_ei:
            brand_ext_mut[obid].append(ei)

        bids_tup = tuple(matched_ids)
        bnames_tup = tuple(bnames)

        thumb_file = getattr(item, "thumb_file", None)
        thumb_path = None
        if thumb_file and thumbs_dir:
            if thumb_files is not None and "/" not in thumb_file and "\\" not in thumb_file:
                if thumb_file in thumb_files:
                    thumb_path = os.path.join(thumbs_dir, thumb_file)
            else:
                p = Path(thumbs_dir) / thumb_file
                if p.is_file():
                    thumb_path = str(p)

        title = getattr(item, "title", "") or site_id
        rel_date = getattr(item, "release_date", None)
        fb = snapshot.feedback.get(key)
        is_new = _is_item_new(item, bids_tup, snapshot)
        brand_rec = RecItem(
            in_library=False,
            work_id=None,
            site=site,
            site_id=site_id,
            url=getattr(item, "url", "") or records.site_url(site, site_id),
            title=title,
            translated_title=getattr(item, "translated_title", None),
            brand_names=bnames_tup,
            brand_ids=bids_tup,
            release_date=rel_date,
            score=1.0,
            reasons=("同厂商",),
            same_brand=True,
            thumb_path=thumb_path,
            summary=getattr(item, "summary", None),
            tags=display_tags,
            feedback=fb.state if fb is not None else None,
            is_new=is_new,
        )
        ext_items.append(
            _IndexedExt(
                key=key,
                vec=vec,
                norm=norm,
                cb_site_links=tuple(cb_sls),
                cb_brand_keys=tuple(cb_bks),
                title_match_key=records.match_key(title),
                site_rank=_SITE_RANK.get(site, 0),
                release_date=rel_date,
                release_sort_int=_release_sort_int(rel_date),
                title_casefold=title.casefold(),
                is_new=is_new,
                brand_rec=brand_rec,
            )
        )

    local_ids_by_brand: dict[int, tuple[int, ...]] = {}
    for bid in brands_by_id:
        wids = local_ids_by_brand_mut.get(bid, [])
        wids.sort(
            key=lambda wid: (
                -_local_release_sort_int(_local_release(wid, infos)),
                works_by_id[wid].title.casefold(),
            )
        )
        local_ids_by_brand[bid] = tuple(wids)

    return RecIndex(
        works_by_id=works_by_id,
        metas=metas,
        brands_by_id=brands_by_id,
        tags_by_id=tags_by_id,
        infos=infos,
        links=links,
        snapshot=snapshot,
        local_items=tuple(local_items),
        local_idx_by_wid=local_idx_by_wid,
        ext_items=tuple(ext_items),
        ext_idx_by_key=ext_idx_by_key,
        local_postings={fk: tuple(v) for fk, v in local_postings_mut.items()},
        ext_postings={fk: tuple(v) for fk, v in ext_postings_mut.items()},
        local_by_brand_id={k: tuple(v) for k, v in local_by_brand_id_mut.items()},
        local_by_brand_key={k: tuple(v) for k, v in local_by_brand_key_mut.items()},
        local_by_link={k: tuple(v) for k, v in local_by_link_mut.items()},
        ext_by_site_link={k: tuple(v) for k, v in ext_by_site_link_mut.items()},
        ext_by_brand_key={k: tuple(v) for k, v in ext_by_brand_key_mut.items()},
        local_ids_by_brand=local_ids_by_brand,
        brand_ext_indices={bid: tuple(v) for bid, v in brand_ext_mut.items()},
    )


def recommend_for_work(
    work_id: int,
    works,
    metas: dict[int, meta.WorkMeta],
    brands,
    tags,
    infos: dict[int, object],
    links: dict[int, dict[str, str]],
    snapshot: DiscoverSnapshot,
    *,
    scope: str = "all",
    limit: int = 12,
    index: RecIndex | None = None,
) -> list[RecItem]:
    if scope not in ("all", "local", "external"):
        raise ValueError(f"Unknown scope: {scope!r}")

    if index is not None:
        w_obj = index.works_by_id.get(work_id)
        if w_obj is None:
            return []
        target_li = index.local_idx_by_wid.get(work_id)
        if target_li is not None:
            t_item = index.local_items[target_li]
            target_vec = t_item.vec
            target_norm = t_item.norm
            target_labels = t_item.labels
            t_brand_ids = t_item.brand_ids_set
            t_site_links = t_item.site_links_set
            t_brand_keys = t_item.brand_keys_set
            rels = _relation_map_for_work(work_id, index.links, index.snapshot)

            results: list[RecItem] = []
            if scope in ("all", "local"):
                dots: dict[int, float] = {}
                shared_map: dict[int, list[tuple[float, str]]] = {}
                if target_norm > 0.0:
                    for fk, aw in target_vec.items():
                        label = target_labels.get(fk, str(fk))
                        for li, cw in index.local_postings.get(fk, ()):
                            if li == target_li:
                                continue
                            prod = aw * cw
                            dots[li] = dots.get(li, 0.0) + prod
                            lst = shared_map.get(li)
                            if lst is None:
                                shared_map[li] = [(prod, label)]
                            else:
                                lst.append((prod, label))
                cand_lis: set[int] = set(dots.keys())
                for bid in t_brand_ids:
                    cand_lis.update(index.local_by_brand_id.get(bid, ()))
                for bk in t_brand_keys:
                    cand_lis.update(index.local_by_brand_key.get(bk, ()))
                for s_key in rels:
                    cand_lis.update(index.local_by_link.get(s_key, ()))
                cand_lis.discard(target_li)

                local_items = index.local_items
                for li in sorted(cand_lis):
                    cand = local_items[li]
                    if target_norm > 0.0 and cand.norm > 0.0 and li in dots:
                        tag_sim = dots[li] / (target_norm * cand.norm)
                        shared = shared_map[li]
                    else:
                        tag_sim = 0.0
                        shared = []
                    same_brand = bool(
                        (t_brand_ids and (t_brand_ids & cand.brand_ids_set))
                        or (t_brand_keys and (t_brand_keys & cand.brand_keys_set))
                    )
                    rel_kind = None
                    if rels:
                        for s, sid in cand.work_links_items:
                            if (s, sid) in rels:
                                rel_kind = rels[(s, sid)][0]
                                break
                    if tag_sim <= 0.0 and not same_brand and rel_kind is None:
                        continue
                    score = round(
                        TAG_SIM_WEIGHT * tag_sim
                        + (SAME_BRAND_WEIGHT if same_brand else 0.0)
                        + (RELATED_WEIGHT if rel_kind is not None else 0.0),
                        4,
                    )
                    reasons = _reason_list(shared, same_brand, rel_kind)
                    results.append(
                        RecItem(
                            in_library=True,
                            work_id=cand.work_id,
                            site=cand.pref_site,
                            site_id=cand.pref_sid,
                            url=cand.url,
                            title=cand.title,
                            translated_title=cand.translated_title,
                            brand_names=cand.brand_names,
                            brand_ids=cand.brand_ids,
                            release_date=cand.release_date,
                            score=score,
                            reasons=reasons,
                            same_brand=same_brand,
                            thumb_path=None,
                            summary=cand.summary,
                            tags=cand.tags,
                            feedback=None,
                            is_new=False,
                        )
                    )

            if scope in ("all", "external"):
                ext_dots: dict[int, float] = {}
                ext_shared: dict[int, list[tuple[float, str]]] = {}
                if target_norm > 0.0:
                    for fk, aw in target_vec.items():
                        label = target_labels.get(fk, str(fk))
                        for ei, cw in index.ext_postings.get(fk, ()):
                            prod = aw * cw
                            ext_dots[ei] = ext_dots.get(ei, 0.0) + prod
                            lst = ext_shared.get(ei)
                            if lst is None:
                                ext_shared[ei] = [(prod, label)]
                            else:
                                lst.append((prod, label))
                cand_eis: set[int] = set(ext_dots.keys())
                for sl in t_site_links:
                    cand_eis.update(index.ext_by_site_link.get(sl, ()))
                for bk in t_brand_keys:
                    cand_eis.update(index.ext_by_brand_key.get(bk, ()))
                for r_key in rels:
                    ei = index.ext_idx_by_key.get(r_key)
                    if ei is not None:
                        cand_eis.add(ei)

                dedup_ext: dict[str, tuple[int, RecItem]] = {}
                direct_ext: list[RecItem] = []
                ext_items = index.ext_items
                for ei in sorted(cand_eis):
                    cand = ext_items[ei]
                    if target_norm > 0.0 and cand.norm > 0.0 and ei in ext_dots:
                        tag_sim = ext_dots[ei] / (target_norm * cand.norm)
                        shared = ext_shared[ei]
                    else:
                        tag_sim = 0.0
                        shared = []
                    same_brand = (
                        any(sl in t_site_links for sl in cand.cb_site_links)
                        or any(bk in t_brand_keys for bk in cand.cb_brand_keys)
                    )
                    rel_kind = rels[cand.key][0] if cand.key in rels else None
                    if tag_sim <= 0.0 and not same_brand and rel_kind is None:
                        continue
                    score = round(
                        TAG_SIM_WEIGHT * tag_sim
                        + (SAME_BRAND_WEIGHT if same_brand else 0.0)
                        + (RELATED_WEIGHT if rel_kind is not None else 0.0),
                        4,
                    )
                    reasons = _reason_list(shared, same_brand, rel_kind)
                    base = cand.brand_rec
                    rec = RecItem(
                        in_library=False,
                        work_id=None,
                        site=base.site,
                        site_id=base.site_id,
                        url=base.url,
                        title=base.title,
                        translated_title=base.translated_title,
                        brand_names=base.brand_names,
                        brand_ids=base.brand_ids,
                        release_date=base.release_date,
                        score=score,
                        reasons=reasons,
                        same_brand=same_brand,
                        thumb_path=base.thumb_path,
                        summary=base.summary,
                        tags=base.tags,
                        feedback=base.feedback,
                        is_new=base.is_new,
                    )
                    tk = cand.title_match_key
                    if len(tk) >= 4:
                        prev = dedup_ext.get(tk)
                        if prev is None or (score, cand.site_rank) > (prev[1].score, prev[0]):
                            dedup_ext[tk] = (cand.site_rank, rec)
                    else:
                        direct_ext.append(rec)
                for _rank, rec in dedup_ext.values():
                    results.append(rec)
                results.extend(direct_ext)

            results.sort(
                key=lambda r: (
                    -r.score,
                    0 if r.in_library else 1,
                    -(int(r.release_date.replace("-", "")) if r.release_date and r.release_date[:4].isdigit() else 0),
                    r.title.casefold(),
                )
            )
            return results[: max(0, limit)]

    works_by_id = _work_map(works)
    if work_id not in works_by_id:
        return []
    brands_by_id = _brand_map(brands)
    tags_by_id = _tag_map(tags)

    bound_map, title_map = _local_ext_dedup_keys(works_by_id, infos, links)

    # Collect raw feature maps for IDF calculation across local + non-duplicate catalog pool.
    doc_feats: dict[tuple, dict[tuple, float]] = {}
    doc_labels: dict[tuple, dict[tuple, str]] = {}

    target_feats, target_labels = _local_features(work_id, metas, tags_by_id, snapshot)
    doc_feats[("local", work_id)] = target_feats
    doc_labels[("local", work_id)] = target_labels

    local_candidates: list[int] = []
    for wid, w in works_by_id.items():
        if wid == work_id or getattr(w, "hidden", False):
            continue
        local_candidates.append(wid)
        f, l = _local_features(wid, metas, tags_by_id, snapshot)
        doc_feats[("local", wid)] = f
        doc_labels[("local", wid)] = l

    ext_candidates: list[tuple[tuple[str, str], object, tuple[str, ...]]] = []
    for key, item in snapshot.catalog_items.items():
        fb = snapshot.feedback.get(key)
        if fb is not None and fb.state == "dismissed":
            continue
        if _is_external_in_library(key, item, bound_map, title_map) is not None:
            continue
        f, l, display_tags = _catalog_features(key, tags_by_id, snapshot)
        doc_feats[("ext", key)] = f
        doc_labels[("ext", key)] = l
        ext_candidates.append((key, item, display_tags))

    df: Counter[tuple] = Counter()
    for f in doc_feats.values():
        df.update(f.keys())
    n_docs = max(1, len(doc_feats))
    idf = {fk: math.log((n_docs + 1.0) / (cnt + 1.0)) + 1.0 for fk, cnt in df.items()}

    def weighted(f: dict[tuple, float]) -> tuple[dict[tuple, float], float]:
        vec = {fk: w * idf.get(fk, 1.0) for fk, w in f.items()}
        norm = math.sqrt(sum(v * v for v in vec.values()))
        return vec, norm

    target_vec, target_norm = weighted(target_feats)
    t_brand_ids, t_site_links, t_brand_keys = _brand_identity_for_work(
        work_id, works_by_id, metas, brands_by_id, snapshot
    )
    rels = _relation_map_for_work(work_id, links, snapshot)

    results: list[RecItem] = []

    if scope in ("all", "local"):
        for wid in local_candidates:
            w = works_by_id[wid]
            c_feats = doc_feats[("local", wid)]
            c_vec, c_norm = weighted(c_feats)
            tag_sim, shared = _cosine_similarity(
                target_vec, target_norm, c_vec, c_norm, target_labels
            )
            c_brand_ids, _, c_brand_keys = _brand_identity_for_work(
                wid, works_by_id, metas, brands_by_id, snapshot
            )
            same_brand = bool(
                (t_brand_ids and (t_brand_ids & c_brand_ids))
                or (t_brand_keys and (t_brand_keys & c_brand_keys))
            )
            rel_kind = None
            for s, sid in (links.get(wid) or {}).items():
                if (s, sid) in rels:
                    rel_kind = rels[(s, sid)][0]
                    break
            if tag_sim <= 0.0 and not same_brand and rel_kind is None:
                continue
            score = round(
                TAG_SIM_WEIGHT * tag_sim
                + (SAME_BRAND_WEIGHT if same_brand else 0.0)
                + (RELATED_WEIGHT if rel_kind is not None else 0.0),
                4,
            )
            reasons = _reason_list(shared, same_brand, rel_kind)
            results.append(
                _build_local_rec(
                    wid, w, score, reasons, same_brand,
                    metas, brands_by_id, tags_by_id, infos, links, works_by_id,
                )
            )

    if scope in ("all", "external"):
        dedup_ext: dict[str, RecItem] = {}
        direct_ext: list[RecItem] = []
        for key, item, display_tags in ext_candidates:
            c_feats = doc_feats[("ext", key)]
            c_vec, c_norm = weighted(c_feats)
            tag_sim, shared = _cosine_similarity(
                target_vec, target_norm, c_vec, c_norm, target_labels
            )
            same_brand = _catalog_matches_brand(key, t_site_links, t_brand_keys, snapshot)
            rel_kind = rels[key][0] if key in rels else None
            if tag_sim <= 0.0 and not same_brand and rel_kind is None:
                continue
            score = round(
                TAG_SIM_WEIGHT * tag_sim
                + (SAME_BRAND_WEIGHT if same_brand else 0.0)
                + (RELATED_WEIGHT if rel_kind is not None else 0.0),
                4,
            )
            reasons = _reason_list(shared, same_brand, rel_kind)
            rec = _build_external_rec(
                key, item, score, reasons, same_brand, display_tags, brands_by_id, snapshot
            )
            tk = records.match_key(rec.title or "")
            if len(tk) >= 4:
                prev = dedup_ext.get(tk)
                if prev is None or (rec.score, -records.SITE_ORDER.index(rec.site)) > (
                    prev.score, -records.SITE_ORDER.index(prev.site)
                ):
                    dedup_ext[tk] = rec
            else:
                direct_ext.append(rec)
        results.extend(dedup_ext.values())
        results.extend(direct_ext)

    results.sort(
        key=lambda r: (
            -r.score,
            0 if r.in_library else 1,
            -(int(r.release_date.replace("-", "")) if r.release_date and r.release_date[:4].isdigit() else 0),
            r.title.casefold(),
        )
    )
    return results[: max(0, limit)]


def same_brand_works(
    work_id: int,
    works,
    metas: dict[int, meta.WorkMeta],
    brands,
    tags,
    infos: dict[int, object],
    links: dict[int, dict[str, str]],
    snapshot: DiscoverSnapshot,
    *,
    limit: int = 20,
    index: RecIndex | None = None,
) -> list[RecItem]:
    if index is not None:
        wm = index.metas.get(work_id)
        if work_id not in index.works_by_id or wm is None or not wm.brand_ids:
            return []
        target_bids = [bid for bid in wm.brand_ids if bid in index.brands_by_id]
        if not target_bids:
            return []

        seen_lis: set[int] = set()
        out: list[RecItem] = []
        for bid in target_bids:
            for li in index.local_by_brand_id.get(bid, ()):
                if li not in seen_lis:
                    seen_lis.add(li)
        target_li = index.local_idx_by_wid.get(work_id)
        if target_li is not None:
            seen_lis.discard(target_li)
        for li in sorted(seen_lis):
            cand = index.local_items[li]
            out.append(
                RecItem(
                    in_library=True,
                    work_id=cand.work_id,
                    site=cand.pref_site,
                    site_id=cand.pref_sid,
                    url=cand.url,
                    title=cand.title,
                    translated_title=cand.translated_title,
                    brand_names=cand.brand_names,
                    brand_ids=cand.brand_ids,
                    release_date=cand.release_date,
                    score=1.0,
                    reasons=("同厂商",),
                    same_brand=True,
                    thumb_path=None,
                    summary=cand.summary,
                    tags=cand.tags,
                    feedback=None,
                    is_new=False,
                )
            )

        seen_eis: set[int] = set()
        for bid in target_bids:
            seen_eis.update(index.brand_ext_indices.get(bid, ()))
        dedup_ext: dict[str, tuple[int, RecItem]] = {}
        direct_ext: list[RecItem] = []
        for ei in sorted(seen_eis):
            cand = index.ext_items[ei]
            base = cand.brand_rec
            rec = RecItem(
                in_library=False,
                work_id=None,
                site=base.site,
                site_id=base.site_id,
                url=base.url,
                title=base.title,
                translated_title=base.translated_title,
                brand_names=base.brand_names,
                brand_ids=base.brand_ids,
                release_date=base.release_date,
                score=0.8,
                reasons=("同厂商",),
                same_brand=True,
                thumb_path=base.thumb_path,
                summary=base.summary,
                tags=base.tags,
                feedback=base.feedback,
                is_new=base.is_new,
            )
            tk = cand.title_match_key
            if len(tk) >= 4:
                prev = dedup_ext.get(tk)
                if prev is None or (rec.release_date or "", cand.site_rank) > (prev[1].release_date or "", prev[0]):
                    dedup_ext[tk] = (cand.site_rank, rec)
            else:
                direct_ext.append(rec)
        for _rank, rec in dedup_ext.values():
            out.append(rec)
        out.extend(direct_ext)
        out.sort(
            key=lambda r: (
                0 if r.in_library else 1,
                -(int(r.release_date.replace("-", "")) if r.release_date and r.release_date[:4].isdigit() else 0),
                r.title.casefold(),
            )
        )
        return out[: max(0, limit)]

    works_by_id = _work_map(works)
    wm = metas.get(work_id)
    if work_id not in works_by_id or wm is None or not wm.brand_ids:
        return []
    brands_by_id = _brand_map(brands)
    tags_by_id = _tag_map(tags)
    target_bids = {bid for bid in wm.brand_ids if bid in brands_by_id}
    if not target_bids:
        return []

    target_site_links: set[tuple[str, str]] = set()
    target_name_keys: set[str] = set()
    for bid in target_bids:
        sl, nk = _brand_identity_for_brand(bid, brands_by_id, snapshot)
        target_site_links.update(sl)
        target_name_keys.update(nk)

    out: list[RecItem] = []
    for wid, w in works_by_id.items():
        if wid == work_id or getattr(w, "hidden", False):
            continue
        c_wm = metas.get(wid)
        if c_wm is None or not (target_bids & set(c_wm.brand_ids)):
            continue
        out.append(
            _build_local_rec(
                wid, w, 1.0, ("同厂商",), True,
                metas, brands_by_id, tags_by_id, infos, links, works_by_id,
            )
        )

    bound_map, title_map = _local_ext_dedup_keys(works_by_id, infos, links)
    dedup_ext: dict[str, RecItem] = {}
    direct_ext: list[RecItem] = []
    for key, item in snapshot.catalog_items.items():
        fb = snapshot.feedback.get(key)
        if fb is not None and fb.state == "dismissed":
            continue
        if _is_external_in_library(key, item, bound_map, title_map) is not None:
            continue
        if not _catalog_matches_brand(key, target_site_links, target_name_keys, snapshot):
            continue
        _, _, display_tags = _catalog_features(key, tags_by_id, snapshot)
        rec = _build_external_rec(
            key, item, 0.8, ("同厂商",), True, display_tags, brands_by_id, snapshot
        )
        tk = records.match_key(rec.title or "")
        if len(tk) >= 4:
            prev = dedup_ext.get(tk)
            if prev is None or (rec.release_date or "", -records.SITE_ORDER.index(rec.site)) > (
                prev.release_date or "", -records.SITE_ORDER.index(prev.site)
            ):
                dedup_ext[tk] = rec
        else:
            direct_ext.append(rec)
    out.extend(dedup_ext.values())
    out.extend(direct_ext)

    out.sort(
        key=lambda r: (
            0 if r.in_library else 1,
            -(int(r.release_date.replace("-", "")) if r.release_date and r.release_date[:4].isdigit() else 0),
            r.title.casefold(),
        )
    )
    return out[: max(0, limit)]


def brand_overview(index: RecIndex) -> dict[int, tuple[list[int], list[RecItem]]]:
    """Compute ``{brand_id: (local_work_ids, external_rec_items)}`` in one pass from ``RecIndex``."""
    out: dict[int, tuple[list[int], list[RecItem]]] = {}
    ext_items_pool = index.ext_items
    for bid in index.brands_by_id:
        local_ids = list(index.local_ids_by_brand.get(bid, ()))
        eis = index.brand_ext_indices.get(bid, ())
        if not eis:
            out[bid] = (local_ids, [])
            continue
        dedup_ext: dict[str, tuple[int, RecItem]] = {}
        direct_ext: list[tuple[int, RecItem]] = []
        for ei in eis:
            cand = ext_items_pool[ei]
            rec = cand.brand_rec
            tk = cand.title_match_key
            if len(tk) >= 4:
                prev = dedup_ext.get(tk)
                if prev is None or (rec.is_new, rec.release_date or "", cand.site_rank) > (
                    prev[1].is_new, prev[1].release_date or "", prev[0]
                ):
                    dedup_ext[tk] = (cand.site_rank, rec)
            else:
                direct_ext.append((cand.release_sort_int, rec))
        ext_list: list[RecItem] = [pair[1] for pair in dedup_ext.values()]
        ext_list.extend(pair[1] for pair in direct_ext)
        ext_list.sort(
            key=lambda r: (
                0 if r.is_new else 1,
                -(int(r.release_date.replace("-", "")) if r.release_date and r.release_date[:4].isdigit() else 0),
                r.title.casefold(),
            )
        )
        out[bid] = (local_ids, ext_list)
    return out


def works_for_brand(
    brand_id: int,
    works,
    metas: dict[int, meta.WorkMeta],
    brands,
    tags,
    infos: dict[int, object],
    links: dict[int, dict[str, str]],
    snapshot: DiscoverSnapshot,
) -> tuple[list[int], list[RecItem]]:
    works_by_id = _work_map(works)
    brands_by_id = _brand_map(brands)
    tags_by_id = _tag_map(tags)
    if brand_id not in brands_by_id:
        return [], []

    local_ids = [
        wid for wid, w in works_by_id.items()
        if not getattr(w, "hidden", False) and brand_id in (metas.get(wid).brand_ids if wid in metas else ())
    ]
    local_ids.sort(
        key=lambda wid: (
            -(int((_local_release(wid, infos) or "0000-00-00").replace("-", "")[:8])
              if (_local_release(wid, infos) or "")[:4].isdigit() else 0),
            works_by_id[wid].title.casefold(),
        )
    )

    sl, nk = _brand_identity_for_brand(brand_id, brands_by_id, snapshot)
    bound_map, title_map = _local_ext_dedup_keys(works_by_id, infos, links)
    dedup_ext: dict[str, RecItem] = {}
    direct_ext: list[RecItem] = []
    for key, item in snapshot.catalog_items.items():
        fb = snapshot.feedback.get(key)
        if fb is not None and fb.state == "dismissed":
            continue
        if _is_external_in_library(key, item, bound_map, title_map) is not None:
            continue
        if not _catalog_matches_brand(key, sl, nk, snapshot):
            continue
        _, _, display_tags = _catalog_features(key, tags_by_id, snapshot)
        rec = _build_external_rec(
            key, item, 1.0, ("同厂商",), True, display_tags, brands_by_id, snapshot
        )
        tk = records.match_key(rec.title or "")
        if len(tk) >= 4:
            prev = dedup_ext.get(tk)
            if prev is None or (rec.is_new, rec.release_date or "", -records.SITE_ORDER.index(rec.site)) > (
                prev.is_new, prev.release_date or "", -records.SITE_ORDER.index(prev.site)
            ):
                dedup_ext[tk] = rec
        else:
            direct_ext.append(rec)
    ext_items = list(dedup_ext.values()) + direct_ext
    ext_items.sort(
        key=lambda r: (
            0 if r.is_new else 1,
            -(int(r.release_date.replace("-", "")) if r.release_date and r.release_date[:4].isdigit() else 0),
            r.title.casefold(),
        )
    )
    return local_ids, ext_items


def list_radar_items(
    snapshot: DiscoverSnapshot,
    brands,
    tags,
    links: dict[int, dict[str, str]],
    works,
    infos: dict[int, object] | None = None,
) -> list[RecItem]:
    """Return unowned catalog items from followed brands sorted newest-first."""
    if not snapshot.follows or not snapshot.catalog_items:
        return []
    works_by_id = _work_map(works)
    brands_by_id = _brand_map(brands)
    tags_by_id = _tag_map(tags)
    infos = infos or {}
    bound_map, title_map = _local_ext_dedup_keys(works_by_id, infos, links)

    follow_identities = {
        bid: _brand_identity_for_brand(bid, brands_by_id, snapshot)
        for bid in snapshot.follows
        if bid in brands_by_id
    }
    dedup_ext: dict[str, RecItem] = {}
    direct_ext: list[RecItem] = []
    for key, item in snapshot.catalog_items.items():
        fb = snapshot.feedback.get(key)
        if fb is not None and fb.state == "dismissed":
            continue
        if _is_external_in_library(key, item, bound_map, title_map) is not None:
            continue
        matched_bids = tuple(
            bid for bid, (sl, nk) in follow_identities.items()
            if _catalog_matches_brand(key, sl, nk, snapshot)
        )
        if not matched_bids:
            continue
        _, _, display_tags = _catalog_features(key, tags_by_id, snapshot)
        rec = _build_external_rec(
            key, item, 1.0, ("关注厂商动态",), True, display_tags, brands_by_id, snapshot
        )
        # Ensure all followed brand ids and names are represented even if matched via alias.
        merged_bids = tuple(dict.fromkeys([*rec.brand_ids, *matched_bids]))
        if merged_bids != rec.brand_ids:
            bnames = tuple(dict.fromkeys([*rec.brand_names, *(brands_by_id[b].name for b in matched_bids)]))
            rec = RecItem(
                in_library=rec.in_library,
                work_id=rec.work_id,
                site=rec.site,
                site_id=rec.site_id,
                url=rec.url,
                title=rec.title,
                translated_title=rec.translated_title,
                brand_names=bnames,
                brand_ids=merged_bids,
                release_date=rec.release_date,
                score=rec.score,
                reasons=rec.reasons,
                same_brand=rec.same_brand,
                thumb_path=rec.thumb_path,
                summary=rec.summary,
                tags=rec.tags,
                feedback=rec.feedback,
                is_new=_is_item_new(item, merged_bids, snapshot),
            )
        tk = records.match_key(rec.title or "")
        if len(tk) >= 4:
            prev = dedup_ext.get(tk)
            if prev is None or (rec.is_new, rec.release_date or "", -records.SITE_ORDER.index(rec.site)) > (
                prev.is_new, prev.release_date or "", -records.SITE_ORDER.index(prev.site)
            ):
                dedup_ext[tk] = rec
        else:
            direct_ext.append(rec)
    out = list(dedup_ext.values()) + direct_ext
    out.sort(
        key=lambda r: (
            0 if r.is_new else 1,
            -(int(r.release_date.replace("-", "")) if r.release_date and r.release_date[:4].isdigit() else 0),
            r.title.casefold(),
        )
    )
    return out


def list_wishlist_items(
    snapshot: DiscoverSnapshot,
    brands,
    tags,
    links: dict[int, dict[str, str]],
    works,
    infos: dict[int, object] | None = None,
    metas: dict[int, meta.WorkMeta] | None = None,
) -> list[RecItem]:
    """Return items marked as 'wishlist'; works now bound in library reflect in_library=True."""
    works_by_id = _work_map(works)
    brands_by_id = _brand_map(brands)
    tags_by_id = _tag_map(tags)
    infos = infos or {}
    metas = metas or {}
    bound_map, title_map = _local_ext_dedup_keys(works_by_id, infos, links)

    out: list[RecItem] = []
    seen_local: set[int] = set()
    for (site, site_id), fb in sorted(
        snapshot.feedback.items(), key=lambda kv: kv[1].updated_at, reverse=True
    ):
        if fb.state != "wishlist":
            continue
        item = snapshot.catalog_items.get((site, site_id))
        wid = None
        if (site, site_id) in bound_map:
            wid = bound_map[(site, site_id)]
        elif item is not None:
            wid = _is_external_in_library((site, site_id), item, bound_map, title_map)
        if wid is not None and wid in works_by_id:
            if wid in seen_local:
                continue
            seen_local.add(wid)
            out.append(
                _build_local_rec(
                    wid, works_by_id[wid], 1.0, ("已在库",), False,
                    metas, brands_by_id, tags_by_id, infos, links, works_by_id,
                )
            )
            continue
        if item is not None:
            _, _, display_tags = _catalog_features((site, site_id), tags_by_id, snapshot)
            out.append(
                _build_external_rec(
                    (site, site_id), item, 1.0, ("★ 想玩清单",), False,
                    display_tags, brands_by_id, snapshot,
                )
            )
        else:
            out.append(
                RecItem(
                    in_library=False,
                    work_id=None,
                    site=site,
                    site_id=site_id,
                    url=records.site_url(site, site_id),
                    title=f"{records.SITE_LABEL.get(site, site)} {site_id}",
                    translated_title=None,
                    brand_names=(),
                    brand_ids=(),
                    release_date=None,
                    score=1.0,
                    reasons=("★ 想玩清单",),
                    same_brand=False,
                    thumb_path=None,
                    summary=None,
                    tags=(),
                    feedback="wishlist",
                    is_new=False,
                )
            )
    return out
