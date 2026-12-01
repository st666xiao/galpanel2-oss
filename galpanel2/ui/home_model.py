"""Pure-Python home snapshot and launch-cover selection logic."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import random


@dataclass(frozen=True)
class HeroItem:
    work_id: int
    kicker: str


@dataclass(frozen=True)
class HomeStats:
    works: int
    folders: int
    recent_played: int
    no_cover: int


@dataclass(frozen=True)
class HomeSnapshot:
    hero: tuple[HeroItem, ...]
    continue_ids: tuple[int, ...]
    recent_ids: tuple[int, ...]
    new_ids: frozenset[int]
    category_rows: tuple[tuple[str, tuple[int, ...], int], ...]
    stats: HomeStats


CATEGORY_ORDER = ("日系", "同人", "欧美", "其他")


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _as_aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _is_packed_only(work) -> bool:
    return "archive" in work.kinds and "folder" not in work.kinds


def daily_seed(now: datetime) -> int:
    """Deterministic daily seed from ``now``'s local calendar date."""
    return _as_aware(now).astimezone().date().toordinal()


def build_home(works, playtimes, shelves, sources, *, now: datetime, seed: int) -> HomeSnapshot:
    """Build an immutable HomeSnapshot from LibraryPage projection inputs."""
    now_utc = _as_aware(now).astimezone(timezone.utc)
    eligible = [w for w in works if not w.hidden and w.has_cover and not _is_packed_only(w)]
    eligible_ids = {w.id for w in eligible}

    # Continue playing: latest played first, tie-break by id ascending, top 8.
    played_pairs: list[tuple[float, int, datetime]] = []
    for w in eligible:
        pt = playtimes.get(w.id)
        dt = _parse_dt(pt.last_played_at) if pt is not None else None
        if dt is not None:
            played_pairs.append((-dt.timestamp(), w.id, dt))
    played_pairs.sort(key=lambda item: (item[0], item[1]))
    played_dt_by_id = {wid: dt for _, wid, dt in played_pairs}
    continue_ids = tuple(wid for _, wid, _ in played_pairs[:8])

    # Recently added: newest added_at first, tie-break by id descending, top 12.
    added_pairs: list[tuple[float, int, datetime | None]] = []
    for w in eligible:
        dt = _parse_dt(w.added_at)
        ts = -dt.timestamp() if dt is not None else float("inf")
        added_pairs.append((ts, -w.id, dt))
    added_pairs.sort(key=lambda item: (item[0], item[1]))
    recent_slice = added_pairs[:12]
    recent_ids = tuple(-neg_id for _, neg_id, _ in recent_slice)
    new_ids = frozenset(
        -neg_id
        for _, neg_id, dt in recent_slice
        if dt is not None and (now_utc - dt.astimezone(timezone.utc)) < timedelta(days=7)
    )

    # Category rows in fixed order, skipping empty categories.
    category_rows: list[tuple[str, tuple[int, ...], int]] = []
    for cat in CATEGORY_ORDER:
        cat_ids = sorted(
            wid for wid in eligible_ids
            if wid in shelves and shelves[wid].category == cat
        )
        if not cat_ids:
            continue
        sampled = tuple(random.Random(f"{seed}-{cat}").sample(cat_ids, min(12, len(cat_ids))))
        category_rows.append((cat, sampled, len(cat_ids)))

    # Hero banner: up to 5 unique items [c0, r0, c1, r1, random...].
    hero: list[HeroItem] = []
    seen: set[int] = set()
    for src, idx in (("c", 0), ("r", 0), ("c", 1), ("r", 1)):
        pool = continue_ids if src == "c" else recent_ids
        if idx >= len(pool):
            continue
        wid = pool[idx]
        if wid in seen:
            continue
        seen.add(wid)
        if src == "c":
            local_day = played_dt_by_id[wid].astimezone().strftime("%m-%d")
            kicker = f"继续游戏 · 上次 {local_day}"
        else:
            kicker = "最近加入"
        hero.append(HeroItem(wid, kicker))

    rng = random.Random(seed)
    rest = sorted(eligible_ids - seen)
    while len(hero) < 5 and rest:
        pick = rng.choice(rest)
        rest.remove(pick)
        seen.add(pick)
        hero.append(HeroItem(pick, "随便看看"))

    # Library summary stats.
    recent_played_count = sum(
        1 for _, _, dt in played_pairs
        if (now_utc - dt.astimezone(timezone.utc)) <= timedelta(days=30)
    )
    stats = HomeStats(
        works=sum(1 for w in works if not w.hidden),
        folders=len(sources),
        recent_played=recent_played_count,
        no_cover=sum(
            1 for w in works
            if not w.hidden and not _is_packed_only(w) and not w.has_cover
        ),
    )

    return HomeSnapshot(
        hero=tuple(hero),
        continue_ids=continue_ids,
        recent_ids=recent_ids,
        new_ids=new_ids,
        category_rows=tuple(category_rows),
        stats=stats,
    )


def pick_launch_cover(candidates, seed: int, motion_ids=()) -> int | None:
    """Choose a background work id for LaunchPage from [(work_id, w, h), ...]."""
    valid = [(int(wid), int(w), int(h)) for wid, w, h in candidates if w > 0 and h > 0]
    if not valid:
        return None
    if motion_ids:
        motion_set = {int(mid) for mid in motion_ids}
        preferred = sorted({wid for wid, _, _ in valid if wid in motion_set})
        if preferred:
            return random.Random(seed).choice(preferred)
    tier1 = sorted(wid for wid, w, h in valid if w >= 1200 and (w / h) >= 1.3)
    if tier1:
        return random.Random(seed).choice(tier1)
    tier2 = [(wid, w, h) for wid, w, h in valid if (w / h) >= 1.3]
    if tier2:
        return min(tier2, key=lambda item: (-item[1], item[0]))[0]
    return min(valid, key=lambda item: (-item[1], item[0]))[0]
