"""AI proposal sidecar queue and human-confirmed application (stdlib only).

Proposals live in ``<lib>.ai_proposals.json`` protected by an OS lock on
``<lib>.ai_proposals.lock`` and atomic temp-file replacement.
MCP servers may only enqueue, list, or cancel proposals; applying proposals is
restricted to GUI user confirmation or explicit human CLI invocations.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time

from . import ai_log, artstyle, binding, meta, records, repository, routes, shelf, sites, storage, tidy
from .domain import Cancelled, WriteConflict, path_key, utc_now

MAX_PENDING = 100
MAX_PAYLOAD_BYTES = 65536
MAX_SUMMARY_CHARS = 500
MAX_REASON_CHARS = 2000

VALID_KINDS: dict[str, int] = {
    "shelf_update": 1,
    "tags_update": 1,
    "notes_update": 1,
    "art_style_tags": 2,
    "bind_metadata": 2,
    "retitle": 2,
    "merge_works": 2,
    "remove_from_library": 2,
    "route_save": 2,
    "storage_move": 3,
    "storage_organize": 3,
}

FORBIDDEN_KINDS = frozenset({"delete_files", "delete_copies", "unlink_files"})
VALID_STATUSES = frozenset({"pending", "applied", "rejected", "cancelled", "stale", "failed"})


def proposals_path(lib_path: str) -> str:
    return str(lib_path) + ".ai_proposals.json"


def proposals_lock_path(lib_path: str) -> str:
    return str(lib_path) + ".ai_proposals.lock"


def _canonical_hash(kind: str, work_ids: list[int], payload: dict) -> str:
    data = {"kind": kind, "work_ids": sorted(work_ids), "payload": payload}
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _normalize_revisions(base_revisions: dict | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for k, v in (base_revisions or {}).items():
        out[str(int(k))] = int(v)
    return out


def _comparable_path_key(path: str) -> str:
    try:
        return path_key(path)
    except (TypeError, ValueError):
        if os.name == "nt":
            raise
        return os.path.normcase(os.path.abspath(str(path)))


def payload_work_ids(prop: dict) -> list[int] | None:
    """Extract sorted unique work IDs from a proposal's payload, or None for storage kinds."""
    if not isinstance(prop, dict):
        return None
    kind = prop.get("kind")
    payload = prop.get("payload") or {}
    if not isinstance(payload, dict):
        return []
    if kind in ("shelf_update", "tags_update", "notes_update", "bind_metadata", "route_save"):
        wid = payload.get("work_id")
        return [int(wid)] if wid is not None else []
    if kind == "art_style_tags":
        items = payload.get("items")
        if items:
            return sorted(
                {int(it["work_id"]) for it in items if isinstance(it, dict) and it.get("work_id") is not None}
            )
        wid = payload.get("work_id")
        return [int(wid)] if wid is not None else []
    if kind == "retitle":
        items = payload.get("items")
        if items:
            return sorted(
                {int(it["work_id"]) for it in items if isinstance(it, dict) and it.get("work_id") is not None}
            )
        titles = payload.get("titles")
        if isinstance(titles, dict):
            return sorted({int(k) for k in titles})
        return []
    if kind == "merge_works":
        ids: set[int] = set()
        if payload.get("keep_id") is not None:
            ids.add(int(payload["keep_id"]))
        for oid in payload.get("other_ids") or ():
            ids.add(int(oid))
        return sorted(ids)
    if kind == "remove_from_library":
        return sorted({int(x) for x in (payload.get("work_ids") or ())})
    if kind in ("storage_move", "storage_organize"):
        return None
    return None


class ProposalStore:
    """Thread- and process-safe store for ``<lib>.ai_proposals.json``."""

    _thread_locks_guard = threading.Lock()
    _thread_locks: dict[str, threading.Lock] = {}

    def __init__(self, lib_path: str, library_uuid: str):
        self.lib_path = str(lib_path)
        self.library_uuid = str(library_uuid)
        self.path = proposals_path(self.lib_path)
        self.lock_path = proposals_lock_path(self.lib_path)
        key = os.path.normcase(os.path.abspath(self.path))
        with self._thread_locks_guard:
            self._tlock = self._thread_locks.setdefault(key, threading.Lock())

    @contextmanager
    def _locked(self):
        with self._tlock:
            Path(self.lock_path).parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.lock_path, "a+b")
            try:
                if os.name == "nt":
                    import msvcrt
                    if os.fstat(handle.fileno()).st_size == 0:
                        handle.write(b"\0")
                        handle.flush()
                    deadline = time.monotonic() + 5.0
                    while True:
                        try:
                            handle.seek(0)
                            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.02)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                if os.name == "nt":
                    import msvcrt
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                handle.close()

    def _empty(self) -> dict:
        return {
            "version": 1,
            "library_uuid": self.library_uuid,
            "updated_at": None,
            "proposals": [],
        }

    def _read(self) -> dict:
        p = Path(self.path)
        if not p.exists():
            return self._empty()
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Corrupt proposals sidecar")
        uuid_found = raw.get("library_uuid")
        if uuid_found and uuid_found != self.library_uuid:
            raise ValueError("Proposals sidecar belongs to a different library UUID")
        items = raw.get("proposals")
        if not isinstance(items, list):
            items = []
        return {
            "version": int(raw.get("version", 1)),
            "library_uuid": self.library_uuid,
            "updated_at": raw.get("updated_at"),
            "proposals": items,
        }

    def _write(self, data: dict) -> None:
        target = Path(self.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(prefix=".ai-prop-", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(5):
                try:
                    os.replace(tmp, target)
                    tmp = ""
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02)
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)

    def load(self) -> dict:
        with self._locked():
            return copy.deepcopy(self._read())

    def count_pending(self) -> int:
        data = self.load()
        return sum(1 for item in data["proposals"] if item.get("status") == "pending")

    def list(
        self,
        *,
        status: str | None = "pending",
        kind: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        data = self.load()
        items = data["proposals"]
        if status is not None and status != "all":
            if status not in VALID_STATUSES:
                raise ValueError(f"Unknown proposal status: {status!r}")
            items = [x for x in items if x.get("status") == status]
        if kind is not None:
            items = [x for x in items if x.get("kind") == kind]
        items = list(reversed(items))
        lim = max(1, min(200, int(limit)))
        return items[:lim]

    def get(self, proposal_id: str) -> dict:
        data = self.load()
        for item in data["proposals"]:
            if item.get("id") == proposal_id:
                return item
        raise KeyError(proposal_id)

    def add(
        self,
        kind: str,
        work_ids: list[int],
        base_revisions: dict | None,
        summary: str,
        reason: str,
        payload: dict,
        *,
        risk_tier: int | None = None,
        confidence: float | None = None,
        source_client: str = "mcp",
    ) -> dict:
        if kind in FORBIDDEN_KINDS:
            raise ValueError("Disk deletion proposals are forbidden")
        if kind not in VALID_KINDS:
            raise ValueError(f"Unsupported proposal kind: {kind!r}")
        expected_tier = VALID_KINDS[kind]
        tier = expected_tier if risk_tier is None else int(risk_tier)
        if tier < expected_tier:
            tier = expected_tier
        summary_text = str(summary or "").strip()
        reason_text = str(reason or "").strip()
        if not summary_text:
            raise ValueError("Proposal summary must not be empty")
        if len(summary_text) > MAX_SUMMARY_CHARS:
            raise ValueError(f"Proposal summary exceeds {MAX_SUMMARY_CHARS} characters")
        if not reason_text:
            raise ValueError("Proposal reason must not be empty")
        if len(reason_text) > MAX_REASON_CHARS:
            raise ValueError(f"Proposal reason exceeds {MAX_REASON_CHARS} characters")
        if not isinstance(payload, dict):
            raise ValueError("Proposal payload must be an object")
        payload_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        if payload_bytes > MAX_PAYLOAD_BYTES:
            raise ValueError(f"Proposal payload exceeds {MAX_PAYLOAD_BYTES} bytes ({payload_bytes} bytes)")
        if kind == "tags_update":
            dg = str(payload.get("default_group") or "其他").strip() or "其他"
            if dg == artstyle.ART_STYLE_GROUP_NAME:
                raise ValueError("画风标签请用画风提案")

        norm_ids = sorted({int(w) for w in (work_ids or ())})
        p_ids = payload_work_ids({"kind": kind, "payload": payload})
        if p_ids is not None and p_ids != norm_ids:
            raise ValueError("提案内容与涉及作品不一致")
        if kind in ("storage_move", "storage_organize"):
            cids = payload.get("copy_ids")
            if not isinstance(cids, (list, tuple)) or not cids:
                raise ValueError(f"{kind} 必须指定非空的 copy_ids")
            _ = [int(c) for c in cids]
        revs = _normalize_revisions(base_revisions)
        conf = None
        if confidence is not None:
            conf = round(max(0.0, min(1.0, float(confidence))), 3)

        dedup_hash = _canonical_hash(kind, norm_ids, payload)
        now = utc_now()

        with self._locked():
            data = self._read()
            pending_count = sum(1 for item in data["proposals"] if item.get("status") == "pending")
            if pending_count >= MAX_PENDING:
                raise ValueError(f"待确认提案数量已达上限（{MAX_PENDING} 条）")
            for item in data["proposals"]:
                if item.get("status") == "pending" and item.get("payload_hash") == dedup_hash:
                    item["updated_at"] = now
                    item["summary"] = summary_text
                    item["reason"] = reason_text
                    item["base_revisions"] = revs
                    item["confidence"] = conf
                    item["source_client"] = str(source_client or "mcp")
                    item["payload"] = copy.deepcopy(payload)
                    data["updated_at"] = now
                    self._write(data)
                    return {"proposal": copy.deepcopy(item), "deduplicated": True}

            stamp = now.replace("-", "").replace(":", "")
            prop_id = f"prop_{stamp}_{secrets.token_hex(3)}"
            item = {
                "id": prop_id,
                "created_at": now,
                "updated_at": now,
                "source_client": str(source_client or "mcp"),
                "kind": kind,
                "risk_tier": tier,
                "status": "pending",
                "work_ids": norm_ids,
                "base_revisions": revs,
                "summary": summary_text,
                "reason": reason_text,
                "confidence": conf,
                "payload_hash": dedup_hash,
                "payload": copy.deepcopy(payload),
                "resolution": None,
            }
            data["proposals"].append(item)
            data["updated_at"] = now
            self._write(data)
            return {"proposal": copy.deepcopy(item), "deduplicated": False}

    def cancel(self, proposal_id: str, reason: str = "") -> dict:
        now = utc_now()
        with self._locked():
            data = self._read()
            for item in data["proposals"]:
                if item.get("id") == proposal_id:
                    if item.get("status") != "pending":
                        raise ValueError(f"Only pending proposals can be cancelled (current: {item.get('status')})")
                    item["status"] = "cancelled"
                    item["updated_at"] = now
                    item["resolution"] = {"action": "cancelled", "reason": str(reason or "").strip(), "at": now}
                    data["updated_at"] = now
                    self._write(data)
                    return copy.deepcopy(item)
        raise KeyError(proposal_id)

    def reject(self, proposal_id: str, note: str = "") -> dict:
        now = utc_now()
        with self._locked():
            data = self._read()
            for item in data["proposals"]:
                if item.get("id") == proposal_id:
                    if item.get("status") not in ("pending", "stale"):
                        raise ValueError(f"Cannot reject proposal in status {item.get('status')!r}")
                    item["status"] = "rejected"
                    item["updated_at"] = now
                    item["resolution"] = {"action": "rejected", "note": str(note or "").strip(), "at": now}
                    data["updated_at"] = now
                    self._write(data)
                    return copy.deepcopy(item)
        raise KeyError(proposal_id)

    def mark_status(self, proposal_id: str, status: str, resolution: dict | None = None) -> dict:
        if status not in VALID_STATUSES:
            raise ValueError(f"Unknown status: {status!r}")
        now = utc_now()
        with self._locked():
            data = self._read()
            for item in data["proposals"]:
                if item.get("id") == proposal_id:
                    item["status"] = status
                    item["updated_at"] = now
                    item["resolution"] = copy.deepcopy(resolution)
                    data["updated_at"] = now
                    self._write(data)
                    return copy.deepcopy(item)
        raise KeyError(proposal_id)


def _current_revisions(lib, work_ids) -> dict[int, int]:
    out: dict[int, int] = {}
    with lib.connection() as c:
        for wid in work_ids:
            row = c.execute("SELECT revision FROM works WHERE id=?", (int(wid),)).fetchone()
            if row is not None:
                out[int(wid)] = int(row[0])
    return out


def check_staleness(lib, proposal: dict) -> list[str]:
    """Compare ``base_revisions`` (and ``base_route_updated_at``) with current DB state."""
    revs = proposal.get("base_revisions") or {}
    conflicts: list[str] = []
    if revs:
        wanted = [int(k) for k in revs]
        current = _current_revisions(lib, wanted)
        for k, expected in revs.items():
            wid = int(k)
            if wid not in current:
                conflicts.append(f"作品 {wid} 已被移除")
            elif current[wid] != int(expected):
                conflicts.append(f"作品 {wid} 版本已变更（提案时 r{expected}，当前 r{current[wid]}）")
    if proposal.get("kind") == "route_save":
        payload = proposal.get("payload") or {}
        wid = payload.get("work_id")
        if wid is not None:
            cur_route = routes.get_route(lib, int(wid))
            cur_ts = cur_route.updated_at if cur_route is not None else None
            expected_ts = payload.get("base_route_updated_at")
            if cur_ts != expected_ts:
                conflicts.append(
                    f"作品 {int(wid)} 路线图已变更（提案时 {expected_ts or '无'}，当前 {cur_ts or '无'}）"
                )
    return conflicts


def _verify_planned_moves(
    planned_raw: object,
    actual_moves,
    label: str,
    *,
    missing_is_conflict: bool = False,
) -> None:
    """Verify planned move pairs against recomputed storage moves."""
    if not isinstance(planned_raw, list) or (not missing_is_conflict and not planned_raw):
        msg = f"{label}提案缺少 planned_moves，无法校验"
        raise WriteConflict(msg) if missing_is_conflict else ValueError(msg)
    for mv in planned_raw:
        if not isinstance(mv, dict) or not mv.get("src") or not mv.get("dst"):
            raise ValueError("planned_moves 格式无效")
    expected_pairs = {
        (_comparable_path_key(str(mv["src"])), _comparable_path_key(str(mv["dst"])))
        for mv in planned_raw
    }
    actual_pairs = {
        (_comparable_path_key(m.src), _comparable_path_key(m.dst))
        for m in actual_moves
    }
    if actual_pairs != expected_pairs:
        raise WriteConflict(f"{label}计划与确认内容不一致，请重新提交提案")


def apply_proposal(
    lib,
    store: ProposalStore,
    proposal_id: str,
    *,
    cold_root_allowed: str | None = None,
    site_client=None,
    log_path: str | None = None,
    cancel=None,
) -> dict:
    """Validate and apply one proposal via ``core`` transactions/backups."""
    if lib.readonly:
        raise ValueError("Library is read-only")
    prop = store.get(proposal_id)
    status = prop.get("status")
    if status != "pending":
        raise ValueError(f"Proposal {proposal_id} is {status!r} and cannot be applied")

    kind = prop.get("kind")
    payload = prop.get("payload")
    resolution: dict

    try:
        if kind not in VALID_KINDS:
            raise ValueError(f"Unsupported proposal kind: {kind!r}")
        if not isinstance(payload, dict):
            raise ValueError("Proposal payload must be an object")

        prop_wids = sorted({int(w) for w in (prop.get("work_ids") or ())})
        copy_ids: list[int] = []
        if kind in ("storage_move", "storage_organize"):
            raw_cids = payload.get("copy_ids")
            if not isinstance(raw_cids, (list, tuple)) or not raw_cids:
                raise ValueError(f"{kind} 提案缺少非空的 copy_ids")
            copy_ids = [int(cid) for cid in raw_cids]
            with lib.connection() as c:
                placeholders = ",".join("?" for _ in copy_ids)
                rows = c.execute(
                    f"SELECT id, work_id FROM copies WHERE id IN ({placeholders})",
                    copy_ids,
                ).fetchall()
            work_of_copy = {int(r[0]): int(r[1]) for r in rows}
            missing_copies = [cid for cid in copy_ids if cid not in work_of_copy]
            if missing_copies:
                raise ValueError(f"提案中的副本不存在：{missing_copies}")
            expected_wids = sorted({work_of_copy[cid] for cid in copy_ids})
            if expected_wids != prop_wids:
                raise ValueError("提案副本所属作品与涉及作品不一致")
        else:
            p_ids = payload_work_ids(prop)
            if p_ids is None or not p_ids or p_ids != prop_wids:
                raise ValueError("提案内容与涉及作品不一致")
            expected_wids = p_ids

        raw_revs = prop.get("base_revisions")
        if not isinstance(raw_revs, dict):
            raise ValueError("提案缺少 base_revisions")
        base_revs = {int(k): int(v) for k, v in raw_revs.items()}
        missing_revs = [w for w in expected_wids if w not in base_revs]
        if missing_revs:
            raise ValueError(f"提案缺少作品版本号：{missing_revs}")

        if kind == "storage_move":
            cold_root = payload.get("cold_root")
            if cold_root is not None and str(cold_root).strip():
                if not cold_root_allowed or not str(cold_root_allowed).strip():
                    raise ValueError("未提供允许的冷藏目录 cold_root_allowed")
                if _comparable_path_key(str(cold_root)) != _comparable_path_key(str(cold_root_allowed)):
                    raise ValueError(f"提案冷藏目录与允许目录不一致：{cold_root}")

        conflicts = check_staleness(lib, prop)
        if conflicts:
            raise WriteConflict("; ".join(conflicts))

        if kind == "shelf_update":
            wid = int(payload["work_id"])
            with lib.transaction():
                before_sh = shelf.list_shelf(lib).get(wid)
                if "category" in payload:
                    shelf.set_category(lib, wid, payload["category"])
                if "status" in payload:
                    shelf.set_status(lib, wid, payload["status"])
                after_sh = shelf.list_shelf(lib).get(wid)
                ai_log.record_ai_write(
                    lib,
                    action="proposal:shelf_update",
                    work_id=wid,
                    via="proposal",
                    before={
                        "category": before_sh.category if before_sh else None,
                        "status": before_sh.status if before_sh else None,
                    },
                    after={
                        "category": after_sh.category if after_sh else None,
                        "status": after_sh.status if after_sh else None,
                    },
                )
            resolution = {"work_id": wid, "category": payload.get("category"), "status": payload.get("status")}

        elif kind == "tags_update":
            wid = int(payload["work_id"])
            default_group = str(payload.get("default_group") or "其他").strip() or "其他"
            if default_group == artstyle.ART_STYLE_GROUP_NAME:
                raise ValueError("画风标签请用画风提案")
            create_missing = bool(payload.get("create_missing", False))
            with lib.transaction():
                cur_rev = _current_revisions(lib, [wid]).get(wid)
                if cur_rev is None:
                    raise WriteConflict(f"作品 {wid} 不存在")
                rev = base_revs[wid]
                wm = meta.list_work_meta(lib).get(wid, meta.WorkMeta(wid, (), ()))
                before_tag_ids = list(wm.tag_ids)
                add_ids = artstyle.resolve_tag_ids(
                    lib,
                    payload.get("add_tags") or [],
                    create_missing=create_missing,
                    default_group=default_group,
                )
                rem_ids = set(
                    artstyle.resolve_tag_ids(
                        lib,
                        payload.get("remove_tags") or [],
                        create_missing=False,
                        default_group="其他",
                    )
                )
                next_tags = [tid for tid in wm.tag_ids if tid not in rem_ids]
                for tid in add_ids:
                    if tid not in next_tags:
                        next_tags.append(tid)
                new_rev = meta.set_work_meta(lib, wid, rev, wm.brand_ids, next_tags)
                tags_by_id = {t.id: t.name for t in meta.list_tags(lib)}
                ai_log.record_ai_write(
                    lib,
                    action="proposal:tags_update",
                    work_id=wid,
                    via="proposal",
                    before={
                        "tag_ids": before_tag_ids,
                        "tags": [tags_by_id[tid] for tid in before_tag_ids if tid in tags_by_id],
                    },
                    after={
                        "tag_ids": list(next_tags),
                        "tags": [tags_by_id[tid] for tid in next_tags if tid in tags_by_id],
                    },
                )
            resolution = {"work_id": wid, "revision": new_rev, "added": add_ids, "removed": sorted(rem_ids)}

        elif kind == "art_style_tags":
            items = payload.get("items")
            if not items and "work_id" in payload:
                items = [
                    {
                        "work_id": payload["work_id"],
                        "tags": payload.get("tags") or [],
                        "replace": bool(payload.get("replace", False)),
                    }
                ]
            if not items:
                raise ValueError("art_style_tags proposal has no items")
            applied_items = []
            with lib.transaction():
                art_group = artstyle.ensure_art_style_group(lib)
                art_group_tag_ids = {t.id for t in meta.list_tags(lib) if t.group_id == art_group.id}
                work_metas = meta.list_work_meta(lib)
                cur_revs = _current_revisions(lib, [int(it["work_id"]) for it in items])
                work_revs = dict(base_revs)
                for it in items:
                    wid = int(it["work_id"])
                    if wid not in cur_revs:
                        raise WriteConflict(f"作品 {wid} 不存在")
                    rev = work_revs[wid]
                    style_names = list(it.get("tags") or [])
                    new_style_ids = artstyle.ensure_art_style_tags(lib, style_names)
                    art_group_tag_ids.update(new_style_ids)
                    wm = work_metas.get(wid, meta.WorkMeta(wid, (), ()))
                    before_tag_ids = list(wm.tag_ids)
                    replace_styles = bool(it.get("replace", False))
                    kept = [
                        tid
                        for tid in wm.tag_ids
                        if not (replace_styles and tid in art_group_tag_ids)
                    ]
                    for tid in new_style_ids:
                        if tid not in kept:
                            kept.append(tid)
                    new_rev = meta.set_work_meta(lib, wid, rev, wm.brand_ids, kept)
                    tags_by_id = {t.id: t.name for t in meta.list_tags(lib)}
                    ai_log.record_ai_write(
                        lib,
                        action="proposal:art_style_tags",
                        work_id=wid,
                        via="proposal",
                        before={
                            "tag_ids": before_tag_ids,
                            "tags": [tags_by_id[tid] for tid in before_tag_ids if tid in tags_by_id],
                        },
                        after={
                            "tag_ids": list(kept),
                            "tags": [tags_by_id[tid] for tid in kept if tid in tags_by_id],
                        },
                    )
                    work_revs[wid] = new_rev
                    work_metas[wid] = meta.WorkMeta(wid, wm.brand_ids, tuple(kept))
                    applied_items.append({"work_id": wid, "revision": new_rev, "tag_ids": new_style_ids})
            resolution = {"updated": len(applied_items), "items": applied_items}

        elif kind == "notes_update":
            wid = int(payload["work_id"])
            with lib.transaction():
                detail = repository.get_work(lib, wid)
                rev = base_revs[wid]
                mode = str(payload.get("mode") or "replace")
                raw_notes = payload.get("notes")
                if raw_notes is None:
                    raise ValueError("notes must be provided")
                notes_text = ai_log.compute_ai_notes(detail.notes, str(raw_notes), mode)
                updated = repository.edit_work(lib, wid, rev, notes=notes_text)
                ai_log.record_ai_write(
                    lib,
                    action="proposal:notes_update",
                    work_id=wid,
                    via="proposal",
                    before={"notes": detail.notes},
                    after={"notes": updated.notes},
                )
            resolution = {"work_id": wid, "revision": updated.revision}

        elif kind == "retitle":
            pairs = payload.get("items") or []
            if not pairs and "titles" in payload:
                pairs = [{"work_id": int(k), "new_title": v} for k, v in payload["titles"].items()]
            if not pairs:
                raise ValueError("retitle proposal has no items")
            cur_revs = _current_revisions(lib, [int(it["work_id"]) for it in pairs])
            titles_arg = {}
            for it in pairs:
                wid = int(it["work_id"])
                if wid not in cur_revs:
                    raise WriteConflict(f"作品 {wid} 不存在")
                titles_arg[wid] = (base_revs[wid], str(it["new_title"]))
            backup = tidy.backup_library(lib, "ai-retitle")
            changed = tidy.retitle(lib, titles_arg)
            resolution = {"changed": changed, "backup": backup}

        elif kind == "merge_works":
            keep_id = int(payload["keep_id"])
            other_ids = [int(x) for x in payload["other_ids"]]
            cur_revs = _current_revisions(lib, [keep_id, *other_ids])
            if keep_id not in cur_revs or any(oid not in cur_revs for oid in other_ids):
                raise WriteConflict("待合并的作品中至少有一部已不存在")
            keep_rev = base_revs[keep_id]
            others_arg = {oid: base_revs[oid] for oid in other_ids}
            resolution = tidy.merge_works(lib, keep_id, keep_rev, others_arg)

        elif kind == "remove_from_library":
            ids = sorted({int(x) for x in payload["work_ids"]})
            cur_revs = _current_revisions(lib, ids)
            if any(wid not in cur_revs for wid in ids):
                raise WriteConflict("待移除的作品中至少有一部已不存在")
            revs_arg = {wid: base_revs[wid] for wid in ids}
            resolution = tidy.remove_works(lib, revs_arg, ignore=bool(payload.get("ignore", True)))

        elif kind == "route_save":
            wid = int(payload["work_id"])
            validated_graph = routes.validate_route_graph(payload.get("graph"))
            spoiler_mode = payload.get("spoiler_mode")
            if spoiler_mode is not None and spoiler_mode not in routes.SPOILER_MODES:
                raise ValueError(f"invalid spoiler_mode: {spoiler_mode!r}")
            raw_label = str(payload.get("source_label") or "").strip()[:100]
            source_label = "AI 助手：" + raw_label
            expected_route_ts = payload.get("base_route_updated_at")

            existing_pre = routes.get_route(lib, wid)
            pre_ts = existing_pre.updated_at if existing_pre is not None else None
            if pre_ts != expected_route_ts:
                raise WriteConflict(f"作品 {wid} 路线图已变更，请重新提交提案")
            if existing_pre is not None:
                routes._maybe_backup_for_route(lib, wid)

            with lib.transaction():
                cur_rev = _current_revisions(lib, [wid]).get(wid)
                if cur_rev is None:
                    raise WriteConflict(f"作品 {wid} 不存在")
                if cur_rev != base_revs[wid]:
                    raise WriteConflict(f"作品 {wid} 版本已变更（提案时 r{base_revs[wid]}，当前 r{cur_rev}）")
                existing = routes.get_route(lib, wid)
                cur_ts = existing.updated_at if existing is not None else None
                if cur_ts != expected_route_ts:
                    raise WriteConflict(f"作品 {wid} 路线图已变更，请重新提交提案")
                before_info = {
                    "node_count": len(existing.graph.nodes) if existing is not None else 0,
                    "updated_at": existing.updated_at if existing is not None else None,
                }
                saved = routes.save_route(
                    lib,
                    wid,
                    validated_graph,
                    source_kind="manual",
                    source_label=source_label,
                    spoiler_mode=spoiler_mode,
                    backup_on_overwrite=False,
                )
                after_info = {
                    "node_count": len(saved.graph.nodes),
                    "updated_at": saved.updated_at,
                    "source_label": saved.source.label,
                }
                ai_log.record_ai_write(
                    lib,
                    action="proposal:route_save",
                    work_id=wid,
                    via="proposal",
                    before=before_info,
                    after=after_info,
                )
            resolution = {
                "work_id": wid,
                "node_count": len(saved.graph.nodes),
                "updated_at": saved.updated_at,
                "dropped_progress": saved.dropped_progress,
            }

        elif kind == "bind_metadata":
            wid = int(payload["work_id"])
            ref_text = str(payload["ref"])
            ref = records.parse_ref(ref_text)
            if ref is None:
                raise ValueError(f"Unrecognized reference: {ref_text!r}")
            client = site_client if site_client is not None else sites.SiteClient(
                sites.default_transport(), token=sites.read_token()
            )
            record = client.fetch(ref)
            cur_revs = _current_revisions(lib, [wid])
            if wid not in cur_revs:
                raise WriteConflict(f"作品 {wid} 不存在")
            rev = base_revs[wid]
            plan = binding.plan_bind(lib, wid, record)
            title_choice = payload.get("title_choice")
            chosen_title = None
            if title_choice == "original":
                chosen_title = record.title if record.title in plan.title_options else None
            elif title_choice == "translated":
                chosen_title = record.translated_title if record.translated_title in plan.title_options else None
            elif isinstance(title_choice, str) and title_choice in plan.title_options:
                chosen_title = title_choice
            cover_bytes, cover_error = None, None
            if plan.cover == "set" and payload.get("download_cover", True):
                cover_bytes, cover_error = binding.download_cover(client, record)
            backup = tidy.backup_library(lib, "ai-bind")
            new_rev = binding.apply_bind(lib, wid, rev, record, chosen_title, cover_bytes)
            resolution = {
                "work_id": wid,
                "site": record.site,
                "site_id": record.site_id,
                "revision": new_rev,
                "backup": backup,
                "cover_error": cover_error,
            }

        elif kind == "storage_move":
            action = str(payload["action"])
            cold_root = payload.get("cold_root")
            target_source_id = payload.get("target_source_id")
            planned_raw = payload.get("planned_moves")
            if not isinstance(planned_raw, list):
                raise WriteConflict("搬盘提案缺少 planned_moves，无法校验")
            moves = storage.plan_moves(
                lib,
                copy_ids,
                action,
                cold_root=cold_root,
                target_source_id=target_source_id,
            )
            _verify_planned_moves(planned_raw, moves, "搬盘", missing_is_conflict=True)
            storage_log = log_path or str(Path(lib.path).parent / "storage-log.jsonl")
            left: list = []
            done = storage.run_moves(lib, moves, cancel=cancel, log_path=storage_log, left=left)
            resolution = {"action": action, "moved_copy_ids": done, "left": left}

        elif kind == "storage_organize":
            planned_moves = payload.get("planned_moves")
            if not isinstance(planned_moves, list) or not planned_moves:
                raise ValueError("整理提案缺少 planned_moves，无法校验")
            source_ids = payload.get("source_ids")
            plan = storage.plan_organize(lib, copy_ids=copy_ids, source_ids=source_ids)
            _verify_planned_moves(planned_moves, plan.moves, "目录整理", missing_is_conflict=False)
            storage_log = log_path or str(Path(lib.path).parent / "storage-log.jsonl")
            res = storage.run_organize(lib, plan, cancel=cancel, log_path=storage_log)
            resolution = {
                "moved": res.moved,
                "failed": list(res.failed),
                "skipped": list(res.skipped),
                "backup_path": res.backup_path,
                "batch": res.batch,
            }

    except WriteConflict as exc:
        store.mark_status(
            proposal_id,
            "stale",
            {"error": "WriteConflict", "message": str(exc), "at": utc_now()},
        )
        raise
    except (Cancelled, storage.Cancelled):
        raise
    except Exception as exc:
        store.mark_status(
            proposal_id,
            "failed",
            {"error": type(exc).__name__, "message": str(exc), "at": utc_now()},
        )
        raise

    resolution["applied_at"] = utc_now()
    store.mark_status(proposal_id, "applied", resolution)
    return resolution
