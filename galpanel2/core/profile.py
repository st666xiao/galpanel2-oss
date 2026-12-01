"""High-signal read-only player profile, search, detail, and storage summary (stdlib only)."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import math
import ntpath
import re
from typing import Iterable

from . import artstyle, binding, meta, play, records, repository, shelf, sites, storage, tidy

GROUP_WEIGHTS_BY_NAME: dict[str, float] = {
    "H 内容": 1.35,
    "画风": 1.20,
    "题材": 1.15,
    "角色": 1.15,
    "系统": 0.85,
    "其他": 0.70,
}

STATUS_WEIGHTS: dict[str | None, float] = {
    "在玩": 2.0,
    "玩过": 1.8,
    "想玩": 1.0,
    None: 0.6,
    "不玩了": -1.5,
}

_BYTES_PER_GIB = float(storage.GIB)


def _table_exists(c, name: str) -> bool:
    return (
        c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def _round_gb(size_bytes: int | float) -> float:
    return round(float(size_bytes) / _BYTES_PER_GIB, 2)


def _round_hours(seconds: int | float) -> float:
    return round(float(seconds) / 3600.0, 2)


def drive_of(path: str) -> str:
    """Extract normalized drive label (e.g. ``D:``, ``UNC``, ``/``) without disk access."""
    text = str(path or "").strip()
    if not text:
        return "UNKNOWN"
    win = text.replace("/", "\\")
    drive, _tail = ntpath.splitdrive(win)
    if re.fullmatch(r"[A-Za-z]:", drive):
        return drive.upper()
    if drive.startswith("\\\\"):
        return "UNC"
    if text.startswith("/"):
        return "/"
    return "UNKNOWN"


def external_url(site: str, site_id: str) -> str:
    """Build canonical external site URL."""
    if site == "dlsite" and site_id:
        section = sites.DLSITE_SECTION.get(str(site_id)[:2].upper(), "maniax")
        return f"https://www.dlsite.com/{section}/work/=/product_id/{site_id}.html"
    return records.site_url(site, site_id)


def _load_copies_bundle(lib) -> tuple[dict[int, list[dict]], dict[int, int]]:
    """Read copies merged with ``copy_storage`` and works revisions without mutating DB."""
    storages = storage.list_storage(lib)
    by_work: dict[int, list[dict]] = defaultdict(list)
    revisions: dict[int, int] = {}
    with lib.connection() as c:
        for wid, rev in c.execute("SELECT id, revision FROM works"):
            revisions[int(wid)] = int(rev)
        for r in c.execute(
            "SELECT id, work_id, kind, path, exe_relpath, size_bytes, availability, checked_at, source_id, origin "
            "FROM copies ORDER BY id"
        ):
            cid = int(r[0])
            wid = int(r[1])
            st = storages.get(cid)
            location = st.location if st is not None else "常用"
            home_path = st.home_path if st is not None else None
            path = str(r[3])
            size_bytes = int(r[5]) if r[5] is not None else None
            by_work[wid].append(
                {
                    "copy_id": cid,
                    "work_id": wid,
                    "kind": str(r[2]),
                    "path": path,
                    "drive": drive_of(path),
                    "location": location,
                    "home_path": home_path,
                    "exe_relpath": r[4],
                    "size_bytes": size_bytes,
                    "size_gb": _round_gb(size_bytes) if size_bytes is not None else None,
                    "availability": str(r[6]),
                    "checked_at": r[7],
                    "source_id": int(r[8]) if r[8] is not None else None,
                    "origin": str(r[9]),
                }
            )
    return by_work, revisions


def _load_followed_brands(lib) -> set[int]:
    if lib.schema_version < 3:
        return set()
    with lib.connection() as c:
        if not _table_exists(c, "brand_follows"):
            return set()
        return {int(r[0]) for r in c.execute("SELECT brand_id FROM brand_follows")}


def _load_tag_blocks(lib) -> dict[int, list[int]]:
    if lib.schema_version < 4:
        return {}
    out: dict[int, list[int]] = defaultdict(list)
    with lib.connection() as c:
        if not _table_exists(c, "work_tag_blocks"):
            return {}
        for wid, tid in c.execute("SELECT work_id, tag_id FROM work_tag_blocks"):
            out[int(wid)].append(int(tid))
    return out


def _pending_proposals_count(lib) -> int:
    try:
        from . import proposals
        return proposals.ProposalStore(lib.path, lib.uuid).count_pending()
    except Exception:
        return 0


def get_library_summary(lib, *, write_policy: str = "tiered", ipc_online: bool = False) -> dict:
    """Return high-level summary metadata for the library."""
    works = repository.list_works(lib, include_hidden=True)
    copies_by_work, _ = _load_copies_bundle(lib)
    playtimes = play.list_playtimes(lib)
    links = binding.list_links(lib)
    visible = [w for w in works if not w.hidden]
    total_bytes = sum(
        (cp["size_bytes"] or 0) for cps in copies_by_work.values() for cp in cps
    )
    total_seconds = sum(pt.total_seconds for pt in playtimes.values())
    copy_count = sum(len(cps) for cps in copies_by_work.values())
    return {
        "library_uuid": lib.uuid,
        "library_path": lib.path,
        "schema_version": lib.schema_version,
        "works_total": len(works),
        "works_visible": len(visible),
        "works_hidden": len(works) - len(visible),
        "bound_works": sum(1 for w in visible if links.get(w.id)),
        "unbound_works": sum(1 for w in visible if not links.get(w.id)),
        "copies_total": copy_count,
        "total_size_bytes": total_bytes,
        "total_size_gb": _round_gb(total_bytes),
        "total_play_seconds": total_seconds,
        "total_play_hours": _round_hours(total_seconds),
        "art_style_initialized": artstyle.find_art_style_group(lib) is not None,
        "pending_proposals_count": _pending_proposals_count(lib),
        "gui_ipc_online": bool(ipc_online),
        "write_policy": write_policy,
    }


def get_taxonomy(lib) -> dict:
    """Return controlled vocabularies (categories, statuses, groups, tags, brands)."""
    groups = meta.list_tag_groups(lib)
    group_names = {g.id: g.name for g in groups}
    tags = meta.list_tags(lib)
    brands = meta.list_brands(lib)
    return {
        "categories": list(shelf.CATEGORIES),
        "statuses": list(shelf.STATUSES),
        "locations": list(storage.LOCATIONS),
        "tag_groups": [{"id": g.id, "name": g.name, "position": g.position} for g in groups],
        "art_style_initialized": artstyle.find_art_style_group(lib) is not None,
        "preset_art_styles": list(artstyle.PRESET_ART_STYLES),
        "tags": [
            {
                "id": t.id,
                "name": t.name,
                "group_id": t.group_id,
                "group_name": group_names.get(t.group_id, "其他"),
                "work_count": t.work_count,
            }
            for t in tags
        ],
        "brands": [
            {
                "id": b.id,
                "name": b.name,
                "aliases": list(b.aliases),
                "work_count": b.work_count,
            }
            for b in brands
        ],
    }


def get_taste_profile(
    lib,
    *,
    top_tags: int = 20,
    top_brands: int = 15,
    recent_days: int = 90,
    recent_limit: int = 15,
    include_hidden: bool = False,
) -> dict:
    """Compute a high-signal weighted player taste & library profile."""
    top_tags = max(1, min(100, int(top_tags)))
    top_brands = max(1, min(100, int(top_brands)))
    recent_days = max(1, min(3650, int(recent_days)))
    recent_limit = max(1, min(100, int(recent_limit)))

    works = repository.list_works(lib, include_hidden=include_hidden)
    visible_ids = {w.id for w in works}
    copies_by_work, _ = _load_copies_bundle(lib)
    shelves = shelf.list_shelf(lib)
    playtimes = play.list_playtimes(lib)
    work_metas = meta.list_work_meta(lib)
    brands_map = {b.id: b for b in meta.list_brands(lib)}
    tags_map = {t.id: t for t in meta.list_tags(lib)}
    groups_map = {g.id: g for g in meta.list_tag_groups(lib)}
    links = binding.list_links(lib)
    followed_brands = _load_followed_brands(lib)
    tag_blocks = _load_tag_blocks(lib)

    cat_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    loc_counts: Counter[str] = Counter()
    loc_bytes: Counter[str] = Counter()
    kind_counts: Counter[str] = Counter()
    drive_stats: dict[str, dict] = defaultdict(lambda: {"copy_count": 0, "size_bytes": 0})

    pos_tag_scores: Counter[int] = Counter()
    pos_tag_works: Counter[int] = Counter()
    pos_tag_seconds: Counter[int] = Counter()
    neg_tag_scores: Counter[int] = Counter()
    dropped_tag_works: Counter[int] = Counter()
    blocked_tag_works: Counter[int] = Counter()

    art_style_works: Counter[int] = Counter()
    art_style_scores: Counter[int] = Counter()
    art_style_seconds: Counter[int] = Counter()

    brand_works: Counter[int] = Counter()
    brand_scores: Counter[int] = Counter()
    brand_seconds: Counter[int] = Counter()
    brand_playing_or_done: Counter[int] = Counter()

    total_bytes = 0
    total_seconds = 0
    bound_count = 0
    copy_count = 0

    work_rows_for_highlights: list[dict] = []

    for w in works:
        if links.get(w.id):
            bound_count += 1
        sh = shelves.get(w.id)
        cat = sh.category if sh and sh.category else "未分类"
        st = sh.status if sh else None
        cat_counts[cat] += 1
        status_counts[st or "未标记"] += 1

        cps = copies_by_work.get(w.id, [])
        w_bytes = 0
        for cp in cps:
            copy_count += 1
            sz = cp["size_bytes"] or 0
            w_bytes += sz
            total_bytes += sz
            loc_counts[cp["location"]] += 1
            loc_bytes[cp["location"]] += sz
            kind_counts[cp["kind"]] += 1
            drv = cp["drive"]
            drive_stats[drv]["copy_count"] += 1
            drive_stats[drv]["size_bytes"] += sz

        pt = playtimes.get(w.id)
        w_sec = pt.total_seconds if pt else 0
        total_seconds += w_sec
        w_hours = w_sec / 3600.0

        wm = work_metas.get(w.id)
        b_ids = wm.brand_ids if wm else ()
        t_ids = wm.tag_ids if wm else ()

        base_weight = STATUS_WEIGHTS.get(st, 0.6)
        time_bonus = min(2.5, math.log1p(max(0.0, w_hours)) * 0.9)
        follow_bonus = 0.4 if any(bid in followed_brands for bid in b_ids) else 0.0
        pos_weight = (base_weight + time_bonus + follow_bonus) if st != "不玩了" else 0.0

        for tid in t_ids:
            tag = tags_map.get(tid)
            if tag is None:
                continue
            gname = groups_map[tag.group_id].name if tag.group_id in groups_map else "其他"
            gw = GROUP_WEIGHTS_BY_NAME.get(gname, 0.70)
            if st == "不玩了":
                neg_tag_scores[tid] += abs(base_weight) * gw
                dropped_tag_works[tid] += 1
            elif pos_weight > 0:
                pos_tag_scores[tid] += pos_weight * gw
                pos_tag_works[tid] += 1
                pos_tag_seconds[tid] += w_sec
            if gname == artstyle.ART_STYLE_GROUP_NAME:
                art_style_works[tid] += 1
                art_style_seconds[tid] += w_sec
                if st == "不玩了":
                    art_style_scores[tid] -= abs(base_weight) * gw
                else:
                    art_style_scores[tid] += pos_weight * gw

        for tid in tag_blocks.get(w.id, ()):
            tag = tags_map.get(tid)
            if tag is None:
                continue
            gname = groups_map[tag.group_id].name if tag.group_id in groups_map else "其他"
            gw = GROUP_WEIGHTS_BY_NAME.get(gname, 0.70)
            neg_tag_scores[tid] += 1.5 * gw
            blocked_tag_works[tid] += 1

        for bid in b_ids:
            if bid not in brands_map:
                continue
            brand_works[bid] += 1
            brand_seconds[bid] += w_sec
            if st in ("在玩", "玩过"):
                brand_playing_or_done[bid] += 1
            if st == "不玩了":
                brand_scores[bid] += base_weight
            else:
                brand_scores[bid] += pos_weight

        work_rows_for_highlights.append(
            {
                "work_id": w.id,
                "title": w.title,
                "status": st,
                "category": sh.category if sh else None,
                "added_at": w.added_at,
                "total_seconds": w_sec,
                "total_hours": _round_hours(w_sec),
                "last_played_at": pt.last_played_at if pt else None,
                "size_gb": _round_gb(w_bytes),
            }
        )

    def _tag_row(tid: int, score: float) -> dict:
        tag = tags_map[tid]
        gname = groups_map[tag.group_id].name if tag.group_id in groups_map else "其他"
        return {
            "tag_id": tid,
            "name": tag.name,
            "group": gname,
            "score": round(score, 2),
            "work_count": pos_tag_works.get(tid, tag.work_count),
            "total_hours": _round_hours(pos_tag_seconds.get(tid, 0)),
        }

    positive_tags = [
        _tag_row(tid, score)
        for tid, score in sorted(pos_tag_scores.items(), key=lambda x: (-x[1], -pos_tag_works[x[0]], x[0]))[:top_tags]
    ]

    negative_tags = []
    for tid, score in sorted(
        neg_tag_scores.items(),
        key=lambda x: (-x[1], -(dropped_tag_works[x[0]] + blocked_tag_works[x[0]]), x[0]),
    )[:top_tags]:
        tag = tags_map[tid]
        gname = groups_map[tag.group_id].name if tag.group_id in groups_map else "其他"
        negative_tags.append(
            {
                "tag_id": tid,
                "name": tag.name,
                "group": gname,
                "score": round(score, 2),
                "dropped_count": dropped_tag_works.get(tid, 0),
                "blocked_count": blocked_tag_works.get(tid, 0),
            }
        )

    art_style_distribution = []
    for tid, count in sorted(art_style_works.items(), key=lambda x: (-art_style_scores[x[0]], -x[1], x[0])):
        tag = tags_map[tid]
        art_style_distribution.append(
            {
                "tag_id": tid,
                "name": tag.name,
                "work_count": count,
                "score": round(art_style_scores.get(tid, 0.0), 2),
                "total_hours": _round_hours(art_style_seconds.get(tid, 0)),
            }
        )

    top_brands_list = []
    for bid, score in sorted(brand_scores.items(), key=lambda x: (-x[1], -brand_seconds[x[0]], -brand_works[x[0]], x[0]))[:top_brands]:
        b = brands_map[bid]
        top_brands_list.append(
            {
                "brand_id": bid,
                "name": b.name,
                "work_count": brand_works[bid],
                "playing_or_done": brand_playing_or_done[bid],
                "total_hours": _round_hours(brand_seconds[bid]),
                "score": round(score, 2),
                "followed": bid in followed_brands,
            }
        )

    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=recent_days)
    cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_sessions = []
    recent_seconds = 0
    work_titles_by_id = {w.id: w.title for w in works}
    for sess in play.list_sessions(lib):
        if sess.work_id not in visible_ids:
            continue
        if sess.started_at < cutoff_iso:
            continue
        recent_seconds += sess.seconds
        if len(recent_sessions) < recent_limit:
            recent_sessions.append(
                {
                    "session_id": sess.id,
                    "work_id": sess.work_id,
                    "title": work_titles_by_id.get(sess.work_id, ""),
                    "local_day": sess.local_day,
                    "minutes": round(sess.seconds / 60.0, 1),
                    "kind": sess.kind,
                }
            )

    recent_played_works = sorted(
        [row for row in work_rows_for_highlights if row["last_played_at"]],
        key=lambda row: row["last_played_at"],
        reverse=True,
    )[:recent_limit]

    most_played = sorted(
        [row for row in work_rows_for_highlights if row["total_seconds"] > 0],
        key=lambda row: (-row["total_seconds"], row["work_id"]),
    )[:5]

    backlog_top = sorted(
        [row for row in work_rows_for_highlights if row["status"] == "想玩"],
        key=lambda row: (row["added_at"], row["work_id"]),
        reverse=True,
    )[:5]

    return {
        "library_stats": {
            "works_count": len(works),
            "bound_count": bound_count,
            "unbound_count": len(works) - bound_count,
            "copies_count": copy_count,
            "total_size_gb": _round_gb(total_bytes),
            "total_play_hours": _round_hours(total_seconds),
            "art_style_tagged_works": len(
                {
                    w.id
                    for w in works
                    if any(
                        (tags_map.get(tid) and groups_map.get(tags_map[tid].group_id)
                         and groups_map[tags_map[tid].group_id].name == artstyle.ART_STYLE_GROUP_NAME)
                        for tid in (work_metas.get(w.id).tag_ids if w.id in work_metas else ())
                    )
                }
            ),
        },
        "distributions": {
            "by_category": dict(cat_counts),
            "by_status": dict(status_counts),
            "by_location": {
                loc: {"copy_count": loc_counts[loc], "size_gb": _round_gb(loc_bytes[loc])}
                for loc in sorted(loc_counts)
            },
            "by_drive": {
                drv: {"copy_count": vals["copy_count"], "size_gb": _round_gb(vals["size_bytes"])}
                for drv, vals in sorted(drive_stats.items())
            },
            "by_kind": dict(kind_counts),
        },
        "positive_tags": positive_tags,
        "negative_tags": negative_tags,
        "art_style_distribution": art_style_distribution,
        "top_brands": top_brands_list,
        "recent_activity": {
            "window_days": recent_days,
            "recent_play_hours": _round_hours(recent_seconds),
            "recent_sessions": recent_sessions,
            "recent_works": [
                {
                    "work_id": r["work_id"],
                    "title": r["title"],
                    "status": r["status"],
                    "last_played_at": r["last_played_at"],
                    "total_hours": r["total_hours"],
                }
                for r in recent_played_works
            ],
        },
        "highlights": {
            "most_played": [
                {
                    "work_id": r["work_id"],
                    "title": r["title"],
                    "status": r["status"],
                    "total_hours": r["total_hours"],
                }
                for r in most_played
            ],
            "backlog_top": [
                {
                    "work_id": r["work_id"],
                    "title": r["title"],
                    "category": r["category"],
                    "size_gb": r["size_gb"],
                    "added_at": r["added_at"],
                }
                for r in backlog_top
            ],
        },
    }


def _resolve_brand_tokens(tokens: Iterable[int | str] | None, brands: list[meta.Brand]) -> tuple[set[int], bool]:
    """Return resolved brand IDs and whether an explicit positive filter had an unknown token."""
    if not tokens:
        return set(), False
    by_key: dict[str, int] = {}
    valid_ids = set()
    for b in brands:
        valid_ids.add(b.id)
        for name in (b.name, *b.aliases):
            by_key[meta.name_key(name)] = b.id
    resolved: set[int] = set()
    had_unknown = False
    for tok in tokens:
        if isinstance(tok, bool):
            had_unknown = True
            continue
        if isinstance(tok, int):
            if tok == meta.NO_BRAND or tok in valid_ids:
                resolved.add(tok)
            else:
                had_unknown = True
            continue
        text = str(tok or "").strip()
        if not text:
            continue
        if text.isdigit():
            num = int(text)
            if num == meta.NO_BRAND or num in valid_ids:
                resolved.add(num)
                continue
        if meta.name_key(text) in ("no_brand", "无品牌", "无厂商"):
            resolved.add(meta.NO_BRAND)
            continue
        bid = by_key.get(meta.name_key(text))
        if bid is not None:
            resolved.add(bid)
        else:
            had_unknown = True
    return resolved, had_unknown


def _resolve_tag_tokens(tokens: Iterable[int | str] | None, tags: list[meta.Tag]) -> tuple[set[int], bool]:
    if not tokens:
        return set(), False
    by_key = {meta.name_key(t.name): t.id for t in tags}
    valid_ids = {t.id for t in tags}
    resolved: set[int] = set()
    had_unknown = False
    for tok in tokens:
        if isinstance(tok, bool):
            had_unknown = True
            continue
        if isinstance(tok, int):
            if tok in valid_ids:
                resolved.add(tok)
            else:
                had_unknown = True
            continue
        text = str(tok or "").strip()
        if not text:
            continue
        tid = by_key.get(meta.name_key(text))
        if tid is not None:
            resolved.add(tid)
        else:
            had_unknown = True
    return resolved, had_unknown


def _norm_drive_filter(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    if not text:
        return None
    if re.fullmatch(r"[A-Z]", text):
        return text + ":"
    if re.fullmatch(r"[A-Z]:[\\/]?", text):
        return text[:2]
    return text


def query_works(
    lib,
    *,
    keyword: str | None = None,
    categories: Iterable[str] | None = None,
    statuses: Iterable[str] | None = None,
    brands_in: Iterable[int | str] | None = None,
    brands_out: Iterable[int | str] | None = None,
    tags_in: Iterable[int | str] | None = None,
    tags_out: Iterable[int | str] | None = None,
    locations: Iterable[str] | None = None,
    drive: str | None = None,
    min_size_gb: float | None = None,
    max_size_gb: float | None = None,
    bound: bool | None = None,
    availability: str | None = None,
    include_hidden: bool = False,
    sort_by: str = "last_played",
    sort_order: str = "desc",
    limit: int = 20,
    offset: int = 0,
) -> dict:
    """Multi-dimensional paginated search across the library."""
    limit = max(1, min(100, int(limit)))
    offset = max(0, int(offset))
    valid_sorts = {"last_played", "playtime", "size", "added_at", "release_date", "title", "id"}
    if sort_by not in valid_sorts:
        raise ValueError(f"Unsupported sort_by: {sort_by!r}")
    if sort_order not in ("asc", "desc"):
        raise ValueError(f"Unsupported sort_order: {sort_order!r}")

    works = repository.list_works(lib, include_hidden=include_hidden)
    copies_by_work, revisions = _load_copies_bundle(lib)
    shelves = shelf.list_shelf(lib)
    playtimes = play.list_playtimes(lib)
    work_metas = meta.list_work_meta(lib)
    brands_list = meta.list_brands(lib)
    tags_list = meta.list_tags(lib)
    groups_map = {g.id: g.name for g in meta.list_tag_groups(lib)}
    brands_by_id = {b.id: b for b in brands_list}
    tags_by_id = {t.id: t for t in tags_list}
    links = binding.list_links(lib)
    alt_titles = binding.list_titles(lib)

    notes_by_id: dict[int, str] = {}
    release_by_id: dict[int, str | None] = {}
    with lib.connection() as c:
        for wid, notes in c.execute("SELECT id, notes FROM works"):
            notes_by_id[int(wid)] = str(notes or "")
        if lib.schema_version >= 4:
            for wid, rel in c.execute("SELECT work_id, release_date FROM work_info"):
                release_by_id[int(wid)] = rel

    cat_filter = set(categories) if categories else None
    status_filter = set(statuses) if statuses else None
    loc_filter = set(locations) if locations else None
    drive_filter = _norm_drive_filter(drive)

    b_in, b_in_unknown = _resolve_brand_tokens(brands_in, brands_list)
    b_out, _ = _resolve_brand_tokens(brands_out, brands_list)
    t_in, t_in_unknown = _resolve_tag_tokens(tags_in, tags_list)
    t_out, _ = _resolve_tag_tokens(tags_out, tags_list)

    if b_in_unknown or t_in_unknown:
        return {"total": 0, "offset": offset, "limit": limit, "has_more": False, "items": []}

    mf = meta.MetaFilter(
        brands_in=frozenset(b_in),
        brands_out=frozenset(b_out),
        tags_in=frozenset(t_in),
        tags_out=frozenset(t_out),
    )

    kw = (keyword or "").strip().casefold()

    matched: list[tuple[tuple, dict]] = []
    for w in works:
        sh = shelves.get(w.id)
        cat = sh.category if sh and sh.category else None
        st = sh.status if sh and sh.status else None
        if cat_filter is not None and (cat or "未分类") not in cat_filter:
            continue
        if status_filter is not None and (st or "未标记") not in status_filter:
            continue
        if availability is not None and w.availability != availability:
            continue

        work_links = links.get(w.id, {})
        if bound is True and not work_links:
            continue
        if bound is False and work_links:
            continue

        wm = work_metas.get(w.id, meta.WorkMeta(w.id, (), ()))
        if not mf.is_empty() and not meta.matches(wm, mf):
            continue

        cps = copies_by_work.get(w.id, [])
        cp_locs = [cp["location"] for cp in cps]
        cp_drives = [cp["drive"] for cp in cps]
        if loc_filter is not None:
            if cps:
                if not (set(cp_locs) & loc_filter):
                    continue
            elif "无副本" not in loc_filter:
                continue
        if drive_filter is not None and drive_filter not in cp_drives:
            continue

        total_bytes = sum((cp["size_bytes"] or 0) for cp in cps)
        size_gb = _round_gb(total_bytes)
        if min_size_gb is not None and size_gb < float(min_size_gb):
            continue
        if max_size_gb is not None and size_gb > float(max_size_gb):
            continue

        brand_names = [brands_by_id[bid].name for bid in wm.brand_ids if bid in brands_by_id]
        brand_aliases = [
            al
            for bid in wm.brand_ids
            if bid in brands_by_id
            for al in brands_by_id[bid].aliases
        ]
        tag_names: list[str] = []
        art_styles: list[str] = []
        for tid in wm.tag_ids:
            tag = tags_by_id.get(tid)
            if tag is None:
                continue
            tag_names.append(tag.name)
            if groups_map.get(tag.group_id) == artstyle.ART_STYLE_GROUP_NAME:
                art_styles.append(tag.name)

        if kw:
            haystack_parts = [
                w.title,
                w.developer,
                notes_by_id.get(w.id, ""),
                *alt_titles.get(w.id, ()),
                *brand_names,
                *brand_aliases,
                *tag_names,
            ]
            if not any(kw in str(part).casefold() for part in haystack_parts if part):
                continue

        pt = playtimes.get(w.id)
        total_sec = pt.total_seconds if pt else 0
        last_played = pt.last_played_at if pt else None
        rel_date = release_by_id.get(w.id)

        primary_loc = cp_locs[0] if cp_locs else "无副本"
        primary_drive = cp_drives[0] if cp_drives else None

        item = {
            "work_id": w.id,
            "revision": revisions.get(w.id, 1),
            "title": w.title,
            "category": cat,
            "status": st,
            "brands": brand_names,
            "tags": tag_names[:8],
            "tags_count": len(tag_names),
            "art_styles": art_styles,
            "total_hours": _round_hours(total_sec),
            "last_played_at": last_played,
            "size_gb": size_gb,
            "location": primary_loc,
            "drive": primary_drive,
            "availability": w.availability,
            "bound_sites": sorted(work_links),
            "has_cover": w.has_cover,
            "release_date": rel_date,
        }

        if sort_by == "last_played":
            key_val = last_played or ""
        elif sort_by == "playtime":
            key_val = total_sec
        elif sort_by == "size":
            key_val = total_bytes
        elif sort_by == "added_at":
            key_val = w.added_at
        elif sort_by == "release_date":
            key_val = rel_date or ""
        elif sort_by == "title":
            key_val = w.title.casefold()
        else:
            key_val = w.id
        matched.append(((key_val, w.id), item))

    reverse = sort_order == "desc"
    if sort_by in ("last_played", "release_date"):
        # Always keep missing dates at the end when descending, or empty first if asc?
        # Putting empty values last in desc happens naturally since "" < "2026...".
        pass
    matched.sort(key=lambda pair: pair[0], reverse=reverse)
    total = len(matched)
    page = [pair[1] for pair in matched[offset : offset + limit]]
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "items": page,
    }


def get_work_detail(
    lib,
    work_id: int,
    *,
    include_sessions: bool = True,
    sessions_limit: int = 20,
    include_source_tags: bool = False,
    summary_max_chars: int = 2000,
) -> dict:
    """Return full structured dossier for one work (no raw snapshots or binary cover)."""
    work_id = int(work_id)
    detail = repository.get_work(lib, work_id)
    copies_by_work, _ = _load_copies_bundle(lib)
    sh = shelf.list_shelf(lib).get(work_id)
    work_meta = meta.list_work_meta(lib).get(work_id, meta.WorkMeta(work_id, (), ()))
    brands_by_id = {b.id: b for b in meta.list_brands(lib)}
    tags_by_id = {t.id: t for t in meta.list_tags(lib)}
    groups_map = {g.id: g.name for g in meta.list_tag_groups(lib)}
    info = binding.get_info(lib, work_id)
    pt = play.playtime(lib, work_id)

    tags_by_group: dict[str, list[dict]] = defaultdict(list)
    art_styles: list[str] = []
    for tid in work_meta.tag_ids:
        tag = tags_by_id.get(tid)
        if tag is None:
            continue
        gname = groups_map.get(tag.group_id, "其他")
        tags_by_group[gname].append({"id": tag.id, "name": tag.name})
        if gname == artstyle.ART_STYLE_GROUP_NAME:
            art_styles.append(tag.name)

    summary = info.summary
    summary_truncated = False
    if summary is not None and summary_max_chars >= 0 and len(summary) > summary_max_chars:
        summary = summary[:summary_max_chars] + "…"
        summary_truncated = True

    sessions_list = []
    if include_sessions:
        lim = max(0, min(100, int(sessions_limit)))
        for s in play.list_sessions(lib, work_id=work_id, limit=lim):
            sessions_list.append(
                {
                    "id": s.id,
                    "copy_id": s.copy_id,
                    "kind": s.kind,
                    "state": s.state,
                    "local_day": s.local_day,
                    "started_at": s.started_at,
                    "ended_at": s.ended_at,
                    "seconds": s.seconds,
                    "minutes": round(s.seconds / 60.0, 1),
                    "end_reason": s.end_reason,
                }
            )

    source_tags_list = []
    if include_source_tags and lib.schema_version >= 4:
        with lib.connection() as c:
            for r in c.execute(
                "SELECT s.site, s.tag_key, s.text, s.suggestion, s.action, s.tag_id "
                "FROM work_source_tags w JOIN source_tags s ON s.site=w.site AND s.tag_key=w.tag_key "
                "WHERE w.work_id=? ORDER BY s.site, s.tag_key",
                (work_id,),
            ):
                source_tags_list.append(
                    {
                        "site": r[0],
                        "tag_key": r[1],
                        "text": r[2],
                        "suggestion": r[3],
                        "action": r[4] or "pending",
                        "tag_id": r[5],
                    }
                )

    result = {
        "work_id": detail.id,
        "uuid": detail.uuid,
        "revision": detail.revision,
        "title": detail.title,
        "developer": detail.developer,
        "notes": detail.notes,
        "hidden": detail.hidden,
        "added_at": detail.added_at,
        "category": sh.category if sh else None,
        "status": sh.status if sh else None,
        "brands": [
            {
                "id": brands_by_id[bid].id,
                "name": brands_by_id[bid].name,
                "aliases": list(brands_by_id[bid].aliases),
            }
            for bid in work_meta.brand_ids
            if bid in brands_by_id
        ],
        "tags_by_group": dict(tags_by_group),
        "art_styles": art_styles,
        "summary": summary,
        "summary_truncated": summary_truncated,
        "summary_source": info.summary_source,
        "release_date": info.release_date,
        "release_source": info.release_source,
        "titles": [
            {"title": t, "kind": kind, "site": site} for t, kind, site in info.titles
        ],
        "links": [
            {"site": site, "site_id": sid, "url": external_url(site, sid)}
            for site, sid in sorted(info.links.items())
        ],
        "copies": copies_by_work.get(work_id, []),
        "playtime": {
            "total_seconds": pt.total_seconds,
            "total_hours": _round_hours(pt.total_seconds),
            "legacy_seconds": pt.legacy_seconds,
            "session_seconds": pt.session_seconds,
            "session_count": pt.session_count,
            "last_played_at": pt.last_played_at,
            "last_played_source": pt.last_played_source,
        },
        "recent_sessions": sessions_list,
        "cover": {
            "has_cover": detail.cover_path is not None,
            "cover_source": info.cover_source,
        },
    }
    if include_source_tags:
        result["source_tags"] = source_tags_list
    return result


def get_tidy_and_storage_summary(
    lib,
    *,
    cold_candidate_min_gb: float = 2.0,
    cold_candidate_inactive_days: int = 60,
    detail_limit: int = 20,
) -> dict:
    """Return actionable shelf-tidying and disk-space optimization perspectives."""
    detail_limit = max(1, min(100, int(detail_limit)))
    min_bytes = int(max(0.0, float(cold_candidate_min_gb)) * _BYTES_PER_GIB)
    inactive_cutoff = (
        datetime.now(timezone.utc) - timedelta(days=max(0, int(cold_candidate_inactive_days)))
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    works = repository.list_works(lib, include_hidden=True)
    visible = [w for w in works if not w.hidden]
    works_by_id = {w.id: w for w in works}
    copies_by_work, revisions = _load_copies_bundle(lib)
    shelves = shelf.list_shelf(lib)
    playtimes = play.list_playtimes(lib)
    links = binding.list_links(lib)

    by_drive: dict[str, dict] = defaultdict(lambda: {"copy_count": 0, "size_bytes": 0})
    by_location: dict[str, dict] = defaultdict(lambda: {"copy_count": 0, "size_bytes": 0})
    all_copies: list[dict] = []
    archives: list[dict] = []
    cold_candidates: list[dict] = []

    for w in visible:
        sh = shelves.get(w.id)
        cat = sh.category if sh else None
        st = sh.status if sh else None
        pt = playtimes.get(w.id)
        last_played = pt.last_played_at if pt else None
        total_hours = _round_hours(pt.total_seconds if pt else 0)

        for cp in copies_by_work.get(w.id, []):
            sz = cp["size_bytes"] or 0
            by_drive[cp["drive"]]["copy_count"] += 1
            by_drive[cp["drive"]]["size_bytes"] += sz
            by_location[cp["location"]]["copy_count"] += 1
            by_location[cp["location"]]["size_bytes"] += sz
            row = {
                "work_id": w.id,
                "revision": revisions.get(w.id, 1),
                "copy_id": cp["copy_id"],
                "title": w.title,
                "category": cat,
                "status": st,
                "kind": cp["kind"],
                "path": cp["path"],
                "drive": cp["drive"],
                "location": cp["location"],
                "availability": cp["availability"],
                "size_bytes": sz,
                "size_gb": _round_gb(sz),
                "total_hours": total_hours,
                "last_played_at": last_played,
            }
            all_copies.append(row)
            if cp["kind"] == "archive" and cp["location"] != "已删除":
                archives.append(row)
            if (
                cp["location"] == "常用"
                and cp["availability"] == "ok"
                and sz >= min_bytes
                and (
                    st in ("玩过", "不玩了")
                    or (st != "在玩" and (last_played is None or last_played < inactive_cutoff))
                )
            ):
                reason = f"状态为「{st}」" if st in ("玩过", "不玩了") else (
                    "从未游玩记录" if last_played is None else f"超过 {cold_candidate_inactive_days} 天未启动"
                )
                cold_candidates.append({**row, "candidate_reason": reason})

    all_copies.sort(key=lambda r: (-r["size_bytes"], r["copy_id"]))
    archives.sort(key=lambda r: (-r["size_bytes"], r["copy_id"]))
    cold_candidates.sort(key=lambda r: (-r["size_bytes"], r["copy_id"]))

    missing = tidy.missing_groups(lib) if lib.schema_version >= 4 else []
    suspects = tidy.suspect_report(lib) if lib.schema_version >= 4 else []
    duplicates = tidy.duplicate_report(lib) if lib.schema_version >= 4 else []
    titles = tidy.title_report(lib) if lib.schema_version >= 4 else []

    pending_source_tags = 0
    if lib.schema_version >= 4:
        with lib.connection() as c:
            pending_source_tags = int(
                c.execute(
                    "SELECT COUNT(*) FROM source_tags WHERE action IS NULL OR (action='map' AND tag_id IS NULL)"
                ).fetchone()[0]
            )

    unbound_works = [
        {"work_id": w.id, "revision": revisions.get(w.id, 1), "title": w.title}
        for w in visible
        if not links.get(w.id)
    ]

    return {
        "storage_overview": {
            "by_drive": {
                k: {"copy_count": v["copy_count"], "size_gb": _round_gb(v["size_bytes"])}
                for k, v in sorted(by_drive.items())
            },
            "by_location": {
                k: {"copy_count": v["copy_count"], "size_gb": _round_gb(v["size_bytes"])}
                for k, v in sorted(by_location.items())
            },
            "top_largest": all_copies[:detail_limit],
            "cold_candidates_count": len(cold_candidates),
            "cold_candidates_total_gb": _round_gb(sum(c["size_bytes"] for c in cold_candidates)),
            "cold_candidates": cold_candidates[:detail_limit],
            "archives_count": len(archives),
            "archives_total_gb": _round_gb(sum(a["size_bytes"] for a in archives)),
            "archives": archives[:detail_limit],
        },
        "tidy_overview": {
            "missing_groups_count": len(missing),
            "missing_works_count": sum(g["count"] for g in missing),
            "missing_groups": missing[:detail_limit],
            "suspects_count": len(suspects),
            "suspects": suspects[:detail_limit],
            "duplicates_count": len(duplicates),
            "duplicates": duplicates[:detail_limit],
            "title_suggestions_count": len(titles),
            "title_suggestions": titles[:detail_limit],
            "unbound_count": len(unbound_works),
            "unbound_sample": unbound_works[:detail_limit],
            "pending_source_tags_count": pending_source_tags,
            "pending_proposals_count": _pending_proposals_count(lib),
        },
    }
