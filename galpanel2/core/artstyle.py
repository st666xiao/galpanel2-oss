"""Art style tag group, preset vocabulary, and safe cover reads (stdlib only).

Read operations never create the ``画风`` tag group or mutate the library.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

from . import binding, meta, repository, shelf

ART_STYLE_GROUP_NAME = "画风"
MAX_CREATE_TAGS = 5
MAX_TAG_NAME_CHARS = 40

PRESET_ART_STYLES: tuple[str, ...] = (
    "厚涂",
    "赛璐璐",
    "水彩风",
    "现代萌系",
    "复古90年代",
    "复古00年代",
    "暗黑写实",
    "像素风",
    "Q版/SD",
    "欧美3D渲染",
    "欧美手绘2D",
    "Live2D/动态",
    "高饱和鲜艳",
    "柔和粉彩",
    "低饱和阴郁",
    "油画质感",
    "肉感丰腴",
    "纤细骨感",
)

_IMAGE_MIME = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
}


def find_art_style_group(lib) -> meta.TagGroup | None:
    """Return the ``画风`` tag group if present; never writes."""
    if lib.schema_version < 3:
        return None
    with lib.connection() as c:
        row = c.execute(
            "SELECT id, name, position FROM tag_groups WHERE name=?",
            (ART_STYLE_GROUP_NAME,),
        ).fetchone()
    if row is None:
        return None
    return meta.TagGroup(int(row[0]), str(row[1]), int(row[2]))


def ensure_art_style_group(lib) -> meta.TagGroup:
    """Create the ``画风`` tag group on demand and return it."""
    if lib.schema_version < 3:
        raise ValueError("Library needs version 3")
    if lib.readonly:
        raise ValueError("Library is read-only")
    with lib.transaction() as c:
        row = c.execute(
            "SELECT id, name, position FROM tag_groups WHERE name=?",
            (ART_STYLE_GROUP_NAME,),
        ).fetchone()
        if row is not None:
            return meta.TagGroup(int(row[0]), str(row[1]), int(row[2]))
        pos = int(c.execute("SELECT COALESCE(MAX(position), 5) + 1 FROM tag_groups").fetchone()[0])
        gid = int(
            c.execute(
                "INSERT INTO tag_groups(name, position) VALUES(?, ?)",
                (ART_STYLE_GROUP_NAME, pos),
            ).lastrowid
        )
        return meta.TagGroup(gid, ART_STYLE_GROUP_NAME, pos)


def list_art_style_tags(lib) -> list[meta.Tag]:
    """Return tags belonging to the ``画风`` group without mutating the DB."""
    group = find_art_style_group(lib)
    if group is None:
        return []
    return [t for t in meta.list_tags(lib) if t.group_id == group.id]


def ensure_art_style_tags(lib, names: Iterable[str]) -> list[int]:
    """Ensure ``画风`` tags exist (reusing existing tags by name_key) and return their IDs."""
    if lib.schema_version < 3:
        raise ValueError("Library needs version 3")
    if lib.readonly:
        raise ValueError("Library is read-only")
    cleaned: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for raw in names:
        normalized = meta._name(raw)
        key = meta.name_key(normalized)
        if key not in seen_keys:
            seen_keys.add(key)
            cleaned.append((normalized, key))
    if not cleaned:
        return []
    with lib.transaction() as c:
        group = ensure_art_style_group(lib)
        existing = {
            str(r[1]): int(r[0])
            for r in c.execute("SELECT id, name_key FROM tags")
        }
        ids: list[int] = []
        for normalized, key in cleaned:
            tid = existing.get(key)
            if tid is None:
                tid = int(meta.create_tag(lib, normalized, group.id))
                existing[key] = tid
            ids.append(tid)
        return ids


def resolve_tag_ids(
    lib,
    tokens: Iterable[int | str],
    *,
    create_missing: bool = False,
    default_group: str = "其他",
) -> list[int]:
    """Resolve tag IDs (int) or names (str), optionally creating up to 5 missing tags."""
    dg = str(default_group or "其他").strip()
    if dg == ART_STYLE_GROUP_NAME:
        raise ValueError("画风标签请用画风提案")

    items = list(tokens or ())
    if not items:
        return []
    with lib.connection() as c:
        by_id = {int(r[0]) for r in c.execute("SELECT id FROM tags")}
        by_key = {str(r[1]): int(r[0]) for r in c.execute("SELECT id, name_key FROM tags")}
        group_by_name = {str(r[1]): int(r[0]) for r in c.execute("SELECT id, name FROM tag_groups")}
    if create_missing and dg not in group_by_name:
        raise ValueError(f"Unknown default_group: {default_group!r}")

    # Pass 1: validate every token and count new creations before mutating the DB.
    plan: list[tuple[str, int | str]] = []
    to_create: dict[str, str] = {}
    for tok in items:
        if isinstance(tok, bool):
            raise ValueError("Invalid tag identifier")
        if isinstance(tok, int):
            if tok not in by_id:
                raise KeyError(f"Unknown tag_id: {tok}")
            plan.append(("id", tok))
            continue
        if tok is None:
            continue
        if not isinstance(tok, str):
            raise ValueError("Invalid tag identifier")
        text = tok.strip()
        if not text:
            continue
        key = meta.name_key(text)
        tid = by_key.get(key)
        if tid is not None:
            plan.append(("id", tid))
            continue
        if not create_missing:
            raise KeyError(f"Unknown tag: {text}")
        if len(text) > MAX_TAG_NAME_CHARS or any(ord(ch) < 32 for ch in text):
            raise ValueError(f"标签名长度须为 1–{MAX_TAG_NAME_CHARS} 字符且不含控制字符：{text!r}")
        to_create.setdefault(key, text)
        if len(to_create) > MAX_CREATE_TAGS:
            raise ValueError(f"一次调用最多新建 {MAX_CREATE_TAGS} 个标签")
        plan.append(("new", key))

    created_ids: dict[str, int] = {}
    if to_create:
        gid = group_by_name[dg]
        with lib.transaction():
            for key, text in to_create.items():
                created_ids[key] = int(meta.create_tag(lib, text, gid))

    resolved: list[int] = []
    for kind, val in plan:
        if kind == "id":
            resolved.append(int(val))
        else:
            resolved.append(created_ids[str(val)])
    return list(dict.fromkeys(resolved))


def list_works_needing_art_style(
    lib,
    *,
    limit: int = 20,
    offset: int = 0,
    include_hidden: bool = False,
    only_with_cover: bool = True,
) -> dict:
    """List works that do not yet have any tag from the ``画风`` group."""
    limit = max(1, min(100, int(limit)))
    offset = max(0, int(offset))
    works = repository.list_works(lib, include_hidden=include_hidden)
    shelves = shelf.list_shelf(lib)
    work_metas = meta.list_work_meta(lib)
    brands_by_id = {b.id: b.name for b in meta.list_brands(lib)}
    art_group = find_art_style_group(lib)
    art_tags = list_art_style_tags(lib)
    art_tag_ids = {t.id for t in art_tags}

    cover_sources: dict[int, str | None] = {}
    revisions: dict[int, int] = {}
    with lib.connection() as c:
        for wid, rev in c.execute("SELECT id, revision FROM works"):
            revisions[int(wid)] = int(rev)
        if lib.schema_version >= 4:
            for wid, src in c.execute("SELECT work_id, cover_source FROM work_info"):
                cover_sources[int(wid)] = src

    candidates: list[dict] = []
    for w in works:
        if only_with_cover and not w.has_cover:
            continue
        wm = work_metas.get(w.id)
        tag_ids = wm.tag_ids if wm else ()
        if art_tag_ids and any(tid in art_tag_ids for tid in tag_ids):
            continue
        sh = shelves.get(w.id)
        brand_names = [brands_by_id[bid] for bid in (wm.brand_ids if wm else ()) if bid in brands_by_id]
        candidates.append(
            {
                "work_id": w.id,
                "revision": revisions.get(w.id, 1),
                "title": w.title,
                "category": sh.category if sh else None,
                "status": sh.status if sh else None,
                "brands": brand_names,
                "has_cover": w.has_cover,
                "cover_source": cover_sources.get(w.id),
            }
        )

    total = len(candidates)
    page = candidates[offset : offset + limit]
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "art_style_group_exists": art_group is not None,
        "existing_art_style_tags": [
            {"tag_id": t.id, "name": t.name, "work_count": t.work_count} for t in art_tags
        ],
        "preset_art_styles": list(PRESET_ART_STYLES),
        "items": page,
    }


def read_cover_image(
    lib,
    work_id: int,
    *,
    max_bytes: int = 4 * 1024 * 1024,
) -> tuple[bytes, str] | None:
    """Safely read a work's cover bytes and MIME type within ``<lib>.covers``."""
    work = repository.get_work(lib, int(work_id))
    if not work.cover_path:
        return None
    covers_dir = Path(lib.path + ".covers").resolve()
    target = Path(work.cover_path).resolve()
    if not target.is_relative_to(covers_dir):
        raise ValueError("Cover path escapes library covers directory")
    if not target.is_file():
        return None
    size = target.stat().st_size
    if size > max_bytes:
        raise ValueError(f"Cover file exceeds {max_bytes} bytes limit ({size} bytes)")
    data = target.read_bytes()
    if len(data) > max_bytes:
        raise ValueError(f"Cover file exceeds {max_bytes} bytes limit")
    ext = repository.image_extension(data)
    mime = _IMAGE_MIME[ext]
    return data, mime
