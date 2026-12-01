"""Incremental discovery sync planner and executor (stdlib only).

Planning reads .galdb and .discover.db watermarks to produce pure-data SyncTasks.
Execution runs purely against SiteClient + DiscoverCache so network threads never
hold a connection to the main .galdb file.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import math
from typing import Callable

from . import binding, discover_cache, meta, recommend, records, repository
from .domain import Cancelled, SiteError, SiteUnreachable, check_cancel

UNREACHABLE_LIMIT = 3
TTL_FOLLOWED_BRAND_DAYS = 1.0
TTL_TOP_BRAND_DAYS = 7.0
TTL_TAG_COMBO_DAYS = 14.0
TTL_RELATIONS_DAYS = 30.0


@dataclass(frozen=True)
class SyncOptions:
    followed_brands: bool = True
    top_brands: bool = True
    tag_combos: bool = True
    relations: bool = True
    download_thumbs: bool = True
    force: bool = False
    max_tag_queries: int = 15
    max_thumbs: int = 80


@dataclass(frozen=True)
class SyncTask:
    scope: str        # "brand" | "tag_combo" | "relations"
    site: str         # "vndb" | "dlsite" | "f95" | "bangumi"
    scope_key: str
    label: str
    params: dict = field(default_factory=dict)
    followed: bool = False


@dataclass(frozen=True)
class SyncProgress:
    done: int
    total: int
    label: str
    new_items: int
    updated_items: int
    new_radar: int
    thumbs_done: int
    skipped_sites: tuple[str, ...]


@dataclass(frozen=True)
class SyncSummary:
    tasks_total: int
    tasks_done: int
    tasks_failed: int
    new_items: int
    updated_items: int
    new_radar: int
    relations_saved: int
    thumbs_done: int
    skipped_sites: tuple[str, ...]
    cancelled: bool = False
    errors: tuple[str, ...] = ()


def _brand_tasks_for(
    brand_id: int,
    brand_name: str,
    brand_links: dict[int, list[tuple[str, str]]],
    f95_brand_ids: set[int],
    followed: bool,
) -> list[SyncTask]:
    tasks: list[SyncTask] = []
    seen: set[tuple[str, str]] = set()
    for site, sid in brand_links.get(brand_id, ()):
        if not sid:
            continue
        if site == "vndb" and ("vndb", sid) not in seen:
            seen.add(("vndb", sid))
            tasks.append(
                SyncTask(
                    "brand",
                    "vndb",
                    sid,
                    f"VNDB 厂商：{brand_name}",
                    {"dev_id": sid, "brand_id": brand_id},
                    followed=followed,
                )
            )
        elif site == "dlsite" and ("dlsite", sid) not in seen:
            seen.add(("dlsite", sid))
            tasks.append(
                SyncTask(
                    "brand",
                    "dlsite",
                    sid,
                    f"DLsite 社团：{brand_name}",
                    {"maker_id": sid, "brand_id": brand_id},
                    followed=followed,
                )
            )
    if brand_id in f95_brand_ids and brand_name:
        key = f"creator:{meta.name_key(brand_name)}"
        if ("f95", key) not in seen:
            tasks.append(
                SyncTask(
                    "brand",
                    "f95",
                    key,
                    f"F95zone 作者：{brand_name}",
                    {"creator": brand_name, "brand_id": brand_id},
                    followed=followed,
                )
            )
    return tasks


def _f95_brand_ids(metas: dict[int, meta.WorkMeta], links: dict[int, dict[str, str]]) -> set[int]:
    out: set[int] = set()
    for wid, site_map in links.items():
        if "f95" in site_map and wid in metas:
            out.update(metas[wid].brand_ids)
    return out


def _source_tags_by_local_tag(lib) -> dict[int, list[tuple[str, str, str]]]:
    """Return {local_tag_id: [(site, tag_key, text), ...]} from source_tags."""
    out: dict[int, list[tuple[str, str, str]]] = defaultdict(list)
    if lib.schema_version < 4:
        return out
    with lib.connection() as c:
        for site, tag_key, text, action, tag_id in c.execute(
            "SELECT site, tag_key, text, action, tag_id FROM source_tags"
        ):
            if action == "map" and tag_id is not None and site in ("vndb", "dlsite", "f95"):
                out[tag_id].append((site, tag_key, text))
    return out


def _tag_combo_tasks(
    lib,
    works,
    metas: dict[int, meta.WorkMeta],
    tags_by_id: dict[int, meta.Tag],
    snapshot: recommend.DiscoverSnapshot,
    limit: int,
    work_id: int | None = None,
) -> list[SyncTask]:
    if limit <= 0 or lib.schema_version < 4:
        return []
    visible_wids = [w.id for w in works if not getattr(w, "hidden", False)]
    if not visible_wids:
        return []

    # Score local tags by IDF * group weight across the library.
    df: Counter[int] = Counter()
    for wid in visible_wids:
        wm = metas.get(wid)
        if wm:
            df.update(set(wm.tag_ids))
    n_docs = max(1, len(visible_wids))
    tag_score: dict[int, float] = {}
    for tid, cnt in df.items():
        t = tags_by_id.get(tid)
        if t is None:
            continue
        gw = recommend.GROUP_WEIGHTS.get(t.group_id, 0.70)
        idf = math.log((n_docs + 1.0) / (cnt + 1.0)) + 1.0
        tag_score[tid] = gw * idf

    mapped_src = _source_tags_by_local_tag(lib)
    tasks: list[SyncTask] = []
    seen_task: set[tuple[str, str]] = set()

    def add_task(site: str, tag_keys: list[str], label: str) -> None:
        if len(tasks) >= limit:
            return
        clean = sorted(dict.fromkeys(k for k in tag_keys if k))
        if not clean:
            return
        skey = ",".join(clean)
        if (site, skey) in seen_task:
            return
        seen_task.add((site, skey))
        tasks.append(SyncTask("tag_combo", site, skey, label, {"tag_keys": clean}))

    if work_id is not None:
        # Work-scoped: use the work's highest-IDF tags (mapped or direct source tags).
        wm = metas.get(work_id)
        work_tids = sorted(
            (tid for tid in (wm.tag_ids if wm else ()) if tid in tags_by_id),
            key=lambda tid: (-tag_score.get(tid, 1.0), tid),
        )
        per_site: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for tid in work_tids:
            for site, tkey, _ in mapped_src.get(tid, ()):
                per_site[site].append((tkey, tags_by_id[tid].name))
        for site, tkey in snapshot.work_source_tags.get(work_id, ()):
            if site in ("vndb", "dlsite", "f95") and (site, tkey) not in snapshot.ignored_source_tags:
                m = snapshot.source_tag_map.get((site, tkey))
                disp = (m[2] or m[1]) if m else tkey
                per_site[site].append((tkey, disp))
        for site in ("vndb", "dlsite", "f95"):
            pairs = per_site.get(site) or []
            if not pairs:
                continue
            dedup_keys: list[str] = []
            dedup_names: list[str] = []
            for k, name in pairs:
                if k not in dedup_keys:
                    dedup_keys.append(k)
                    dedup_names.append(name)
            if len(dedup_keys) >= 2:
                add_task(site, dedup_keys[:2], f"{records.SITE_LABEL[site]} 标签：{' + '.join(dedup_names[:2])}")
            add_task(site, [dedup_keys[0]], f"{records.SITE_LABEL[site]} 标签：{dedup_names[0]}")
        return tasks

    # Library-wide: top co-occurring high-IDF tag pairs first, then top single high-IDF tags.
    pair_counts: Counter[tuple[int, int]] = Counter()
    for wid in visible_wids:
        wm = metas.get(wid)
        if not wm:
            continue
        tids = sorted({t for t in wm.tag_ids if t in tag_score})
        for i in range(len(tids)):
            for j in range(i + 1, len(tids)):
                pair_counts[(tids[i], tids[j])] += 1

    ranked_pairs = sorted(
        pair_counts.items(),
        key=lambda kv: (-(tag_score[kv[0][0]] + tag_score[kv[0][1]]) * min(3, kv[1]), kv[0]),
    )
    for (t1, t2), _cnt in ranked_pairs:
        if len(tasks) >= limit:
            break
        s1 = {s: k for s, k, _ in mapped_src.get(t1, ())}
        s2 = {s: k for s, k, _ in mapped_src.get(t2, ())}
        for site in ("vndb", "dlsite", "f95"):
            if site in s1 and site in s2:
                add_task(
                    site,
                    [s1[site], s2[site]],
                    f"{records.SITE_LABEL[site]} 标签：{tags_by_id[t1].name} + {tags_by_id[t2].name}",
                )

    ranked_singles = sorted(tag_score.items(), key=lambda kv: (-kv[1], kv[0]))
    for tid, _sc in ranked_singles:
        if len(tasks) >= limit:
            break
        for site, tkey, _ in mapped_src.get(tid, ()):
            add_task(site, [tkey], f"{records.SITE_LABEL[site]} 标签：{tags_by_id[tid].name}")

    return tasks[:limit]


def _relation_task(site: str, sid: str, title: str) -> SyncTask | None:
    if site == "vndb":
        return SyncTask("relations", "vndb", sid, f"VNDB 关联：{title}", {"site_id": sid})
    if site == "dlsite":
        return SyncTask("relations", "dlsite", sid, f"DLsite 推荐：{title}", {"site_id": sid})
    if site == "bangumi":
        return SyncTask("relations", "bangumi", sid, f"Bangumi 关联：{title}", {"site_id": sid})
    return None


def _filter_fresh(
    tasks: list[SyncTask],
    cache: discover_cache.DiscoverCache,
    force: bool,
    followed_brands: set[int] | None = None,
) -> list[SyncTask]:
    if force:
        return tasks
    out: list[SyncTask] = []
    seen: set[tuple[str, str, str]] = set()
    for t in tasks:
        id_key = (t.scope, t.site, t.scope_key)
        if id_key in seen:
            continue
        seen.add(id_key)
        if t.scope == "brand":
            ttl = TTL_FOLLOWED_BRAND_DAYS if t.followed else TTL_TOP_BRAND_DAYS
        elif t.scope == "tag_combo":
            ttl = TTL_TAG_COMBO_DAYS
        else:
            ttl = TTL_RELATIONS_DAYS
        if cache.is_fresh(t.scope, t.site, t.scope_key, ttl):
            continue
        out.append(t)
    return out


def plan_full_sync(lib, options: SyncOptions | None = None) -> list[SyncTask]:
    opts = options or SyncOptions()
    works = repository.list_works(lib, include_hidden=True)
    metas = meta.list_work_meta(lib)
    brands = {b.id: b for b in meta.list_brands(lib)}
    tags_by_id = {t.id: t for t in meta.list_tags(lib)}
    links = binding.list_links(lib)
    snap = recommend.load_discover_snapshot(lib)
    cache = discover_cache.DiscoverCache(lib.path, lib.uuid, readonly=True)

    f95_bids = _f95_brand_ids(metas, links)
    tasks: list[SyncTask] = []

    if opts.followed_brands:
        for bid in sorted(snap.follows):
            b = brands.get(bid)
            if b is not None:
                tasks.extend(_brand_tasks_for(bid, b.name, snap.brand_links, f95_bids, followed=True))

    if opts.top_brands:
        ranked_brands = sorted(
            (b for b in brands.values() if b.id not in snap.follows and b.work_count > 0),
            key=lambda b: (-b.work_count, b.id),
        )[:15]
        for b in ranked_brands:
            tasks.extend(_brand_tasks_for(b.id, b.name, snap.brand_links, f95_bids, followed=False))

    if opts.tag_combos:
        tasks.extend(_tag_combo_tasks(lib, works, metas, tags_by_id, snap, opts.max_tag_queries))

    if opts.relations:
        works_by_id = {w.id: w for w in works if not w.hidden}
        for wid, w in works_by_id.items():
            for site, sid in (links.get(wid) or {}).items():
                t = _relation_task(site, sid, w.title)
                if t is not None:
                    tasks.append(t)

    return _filter_fresh(tasks, cache, opts.force)


def plan_work_sync(lib, work_id: int, force: bool = True) -> list[SyncTask]:
    works = repository.list_works(lib, include_hidden=True)
    works_by_id = {w.id: w for w in works}
    if work_id not in works_by_id:
        raise KeyError(work_id)
    work = works_by_id[work_id]
    metas = meta.list_work_meta(lib)
    brands = {b.id: b for b in meta.list_brands(lib)}
    tags_by_id = {t.id: t for t in meta.list_tags(lib)}
    links = binding.list_links(lib)
    snap = recommend.load_discover_snapshot(lib)
    cache = discover_cache.DiscoverCache(lib.path, lib.uuid, readonly=True)
    f95_bids = _f95_brand_ids(metas, links)

    tasks: list[SyncTask] = []
    for site, sid in (links.get(work_id) or {}).items():
        t = _relation_task(site, sid, work.title)
        if t is not None:
            tasks.append(t)
    wm = metas.get(work_id)
    for bid in (wm.brand_ids if wm else ()):
        b = brands.get(bid)
        if b is not None:
            tasks.extend(
                _brand_tasks_for(bid, b.name, snap.brand_links, f95_bids, followed=(bid in snap.follows))
            )
    tasks.extend(_tag_combo_tasks(lib, works, metas, tags_by_id, snap, limit=4, work_id=work_id))
    return _filter_fresh(tasks, cache, force)


def plan_brand_sync(lib, brand_id: int, force: bool = True) -> list[SyncTask]:
    brands = {b.id: b for b in meta.list_brands(lib)}
    if brand_id not in brands:
        raise KeyError(brand_id)
    metas = meta.list_work_meta(lib)
    links = binding.list_links(lib)
    snap = recommend.load_discover_snapshot(lib)
    cache = discover_cache.DiscoverCache(lib.path, lib.uuid, readonly=True)
    f95_bids = _f95_brand_ids(metas, links)
    tasks = _brand_tasks_for(
        brand_id,
        brands[brand_id].name,
        snap.brand_links,
        f95_bids,
        followed=(brand_id in snap.follows),
    )
    return _filter_fresh(tasks, cache, force)


def _execute_task(client, task: SyncTask) -> tuple[list[discover_cache.CatalogEntry], list[discover_cache.CatalogRelation]]:
    if task.scope == "brand":
        if task.site == "vndb":
            return client.discover_vndb_by_developer(task.params["dev_id"]), []
        if task.site == "dlsite":
            return client.discover_dlsite_by_maker(task.params["maker_id"]), []
        if task.site == "f95":
            return client.discover_f95_by_creator(task.params["creator"]), []
    elif task.scope == "tag_combo":
        keys = task.params.get("tag_keys") or []
        if task.site == "vndb":
            return client.discover_vndb_by_tags(keys), []
        if task.site == "dlsite":
            return client.discover_dlsite_by_genres(keys), []
        if task.site == "f95":
            return client.discover_f95_by_tags(keys), []
    elif task.scope == "relations":
        sid = task.params["site_id"]
        if task.site == "vndb":
            return client.fetch_vndb_relations(sid)
        if task.site == "dlsite":
            return client.fetch_dlsite_recommends(sid)
        if task.site == "bangumi":
            return client.fetch_bgm_relations(sid)
    raise ValueError(f"Unsupported sync task: {task.scope} / {task.site}")


def run_sync(
    lib_path: str,
    library_uuid: str,
    tasks: list[SyncTask],
    client,
    *,
    download_thumbs: bool = True,
    max_thumbs: int = 80,
    cancel=None,
    on_progress: Callable[[SyncProgress], None] | None = None,
) -> SyncSummary:
    cache = discover_cache.DiscoverCache(lib_path, library_uuid, readonly=False)
    streak: dict[str, int] = {}
    skipped: set[str] = set()
    errors: list[str] = []

    total = len(tasks)
    done = failed = new_items = updated_items = new_radar = relations_saved = thumbs_done = 0

    def emit(label: str) -> None:
        if on_progress is not None:
            on_progress(
                SyncProgress(
                    done=done,
                    total=total,
                    label=label,
                    new_items=new_items,
                    updated_items=updated_items,
                    new_radar=new_radar,
                    thumbs_done=thumbs_done,
                    skipped_sites=tuple(sorted(skipped)),
                )
            )

    try:
        for task in tasks:
            check_cancel(cancel)
            if task.site in skipped:
                done += 1
                emit(f"跳过 {task.label}（{records.SITE_LABEL.get(task.site, task.site)}不可达）")
                continue
            emit(f"同步中：{task.label}")
            try:
                entries, rels = _execute_task(client, task)
                ins, upd = cache.upsert_items(entries)
                rel_cnt = cache.upsert_relations(rels)
                new_items += ins
                updated_items += upd
                relations_saved += rel_cnt
                if task.followed:
                    new_radar += ins
                streak[task.site] = 0
                cache.set_watermark(task.scope, task.site, task.scope_key, len(entries), "ok")
            except Cancelled:
                raise
            except SiteUnreachable as exc:
                failed += 1
                streak[task.site] = streak.get(task.site, 0) + 1
                if streak[task.site] >= UNREACHABLE_LIMIT:
                    skipped.add(task.site)
                msg = f"{task.label}：{exc}"
                errors.append(msg)
                cache.set_watermark(task.scope, task.site, task.scope_key, 0, "error", str(exc))
            except SiteError as exc:
                failed += 1
                msg = f"{task.label}：{exc}"
                errors.append(msg)
                cache.set_watermark(task.scope, task.site, task.scope_key, 0, "error", str(exc))
            done += 1
            emit(task.label)

        if download_thumbs and max_thumbs > 0:
            need = cache.list_items_needing_thumbs(limit=max_thumbs)
            for site, sid, url in need:
                check_cancel(cancel)
                if site in skipped:
                    continue
                try:
                    data = client.image(url)
                    cache.save_thumb(site, sid, data)
                    thumbs_done += 1
                    streak[site] = 0
                    emit(f"缓存缩略图 ({thumbs_done}/{len(need)})")
                except Cancelled:
                    raise
                except SiteUnreachable as exc:
                    streak[site] = streak.get(site, 0) + 1
                    if streak[site] >= UNREACHABLE_LIMIT:
                        skipped.add(site)
                    errors.append(f"缩略图 {site}:{sid}：{exc}")
                except (SiteError, ValueError, OSError) as exc:
                    errors.append(f"缩略图 {site}:{sid}：{exc}")
    except Cancelled:
        return SyncSummary(
            tasks_total=total,
            tasks_done=done,
            tasks_failed=failed,
            new_items=new_items,
            updated_items=updated_items,
            new_radar=new_radar,
            relations_saved=relations_saved,
            thumbs_done=thumbs_done,
            skipped_sites=tuple(sorted(skipped)),
            cancelled=True,
            errors=tuple(errors),
        )

    return SyncSummary(
        tasks_total=total,
        tasks_done=done,
        tasks_failed=failed,
        new_items=new_items,
        updated_items=updated_items,
        new_radar=new_radar,
        relations_saved=relations_saved,
        thumbs_done=thumbs_done,
        skipped_sites=tuple(sorted(skipped)),
        cancelled=False,
        errors=tuple(errors),
    )
