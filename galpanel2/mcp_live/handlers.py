"""MCP tool and resource handlers backed by ``galpanel2.core``."""
from __future__ import annotations

import base64
from dataclasses import asdict
import json
import re
from typing import Any

from galpanel2.core import (
    ai_log,
    artstyle,
    binding,
    ipc,
    profile,
    proposals,
    records,
    repository,
    routes,
    shelf,
    sites,
    storage,
    store,
)
from galpanel2.core.domain import LibraryLocked, WriteConflict
from . import sanitize, schemas

WRITE_POLICIES = ("tiered", "propose_only", "ro")
_WORK_RESOURCE_RE = re.compile(r"^galpanel://works/(\d+)$")


class ToolCallError(Exception):
    """Domain or validation error surfaced as an MCP tool ``isError=True`` result."""


class ResourceNotFoundError(Exception):
    """Raised when a requested MCP resource URI does not exist."""


class GalPanelMcpBackend:
    """Stateless-per-call backend wrapping a single ``.galdb`` library."""

    def __init__(
        self,
        library_path: str,
        *,
        write_policy: str = "tiered",
        allow_network: bool = False,
        source_client: str = "mcp",
    ):
        if write_policy not in WRITE_POLICIES:
            raise ValueError(f"Unsupported write_policy: {write_policy!r}")
        self.library_path = str(library_path)
        self.write_policy = write_policy
        self.allow_network = bool(allow_network)
        self.source_client = str(source_client or "mcp")
        # Validate library identity at startup without acquiring any writer lock.
        with store.open_library(self.library_path, readonly=True) as lib:
            self.library_uuid = lib.uuid
        self.router = ipc.WriteRouter(self.library_path, self.library_uuid)

    def _open_ro(self):
        return store.open_library(self.library_path, readonly=True)

    def _proposal_store(self) -> proposals.ProposalStore:
        return proposals.ProposalStore(self.library_path, self.library_uuid)

    def _require_writable_policy(self) -> None:
        if self.write_policy == "ro":
            raise ToolCallError("MCP Server 当前处于只读模式（--write-policy ro），禁止写操作或生成提案")

    def _work_revisions(self, lib, work_ids: list[int]) -> dict[str, int]:
        revs: dict[str, int] = {}
        with lib.connection() as c:
            for wid in work_ids:
                row = c.execute("SELECT revision FROM works WHERE id=?", (int(wid),)).fetchone()
                if row is None:
                    raise KeyError(f"Work {wid} not found")
                revs[str(int(wid))] = int(row[0])
        return revs

    def _enqueue_proposal(
        self,
        *,
        kind: str,
        work_ids: list[int],
        base_revisions: dict[str, int],
        summary: str,
        reason: str,
        payload: dict,
        confidence: float | None = None,
    ) -> dict:
        self._require_writable_policy()
        pstore = self._proposal_store()
        res = pstore.add(
            kind=kind,
            work_ids=work_ids,
            base_revisions=base_revisions,
            summary=summary,
            reason=reason,
            payload=payload,
            confidence=confidence,
            source_client=self.source_client,
        )
        pending = pstore.count_pending()
        gui_notified = self.router.notify_gui("proposals_updated", {"pending_count": pending})
        return {
            "mode": "proposal",
            "proposal_id": res["proposal"]["id"],
            "status": res["proposal"]["status"],
            "risk_tier": res["proposal"]["risk_tier"],
            "deduplicated": res["deduplicated"],
            "pending_count": pending,
            "gui_notified": gui_notified,
            "proposal": res["proposal"],
        }

    # ------------------------------------------------------------------ resources
    def list_resources(self) -> list[dict]:
        return list(schemas.RESOURCES)

    def list_resource_templates(self) -> list[dict]:
        return list(schemas.RESOURCE_TEMPLATES)

    def read_resource(self, uri: str) -> dict:
        uri_str = str(uri or "").strip()
        try:
            if uri_str == "galpanel://library/summary":
                ipc_online = self.router.is_gui_online()
                with self._open_ro() as lib:
                    data = profile.get_library_summary(
                        lib, write_policy=self.write_policy, ipc_online=ipc_online
                    )
            elif uri_str == "galpanel://profile/taste":
                with self._open_ro() as lib:
                    data = profile.get_taste_profile(lib)
            elif uri_str == "galpanel://taxonomy":
                with self._open_ro() as lib:
                    data = profile.get_taxonomy(lib)
            elif uri_str == "galpanel://proposals/pending":
                data = {
                    "library_uuid": self.library_uuid,
                    "proposals": self._proposal_store().list(status="pending", limit=100),
                }
            else:
                m = _WORK_RESOURCE_RE.fullmatch(uri_str)
                if not m:
                    raise ResourceNotFoundError(f"Unknown resource URI: {uri_str}")
                wid = int(m[1])
                with self._open_ro() as lib:
                    data = profile.get_work_detail(lib, wid)
        except ResourceNotFoundError:
            raise
        except KeyError as exc:
            raise ResourceNotFoundError(f"Resource not found: {uri_str} ({exc})") from None
        clean = sanitize.sanitize_value(data)
        return {
            "contents": [
                {
                    "uri": uri_str,
                    "mimeType": "application/json",
                    "text": json.dumps(clean, ensure_ascii=False, indent=2),
                }
            ]
        }

    # ------------------------------------------------------------------ tools
    def list_tools(self) -> list[dict]:
        return list(schemas.TOOLS)

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        args = arguments if isinstance(arguments, dict) else {}
        if arguments is not None and not isinstance(arguments, dict):
            return self._error_result("ValueError", "Tool arguments must be an object")
        try:
            content = self._dispatch_tool(name, args)
            return {
                "content": sanitize.sanitize_value(content),
                "isError": False,
            }
        except routes.RouteValidationError as exc:
            return self._route_validation_error_result(exc)
        except Exception as exc:
            return self._error_result(type(exc).__name__, str(exc))

    def _route_validation_error_result(self, exc: routes.RouteValidationError) -> dict:
        payload = sanitize.sanitize_value(
            {
                "error": "RouteValidationError",
                "message": str(exc),
                "errors": list(exc.errors),
            }
        )
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": True,
        }

    def _error_result(self, error_type: str, message: str) -> dict:
        payload = sanitize.sanitize_value({"error": error_type, "message": message})
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": True,
        }

    @staticmethod
    def _json_content(obj: Any) -> list[dict]:
        return [{"type": "text", "text": json.dumps(obj, ensure_ascii=False)}]

    def _dispatch_tool(self, name: str, args: dict) -> list[dict]:
        if name == "get_taste_profile":
            with self._open_ro() as lib:
                res = profile.get_taste_profile(
                    lib,
                    top_tags=args.get("top_tags", 20),
                    top_brands=args.get("top_brands", 15),
                    recent_days=args.get("recent_days", 90),
                    recent_limit=args.get("recent_limit", 15),
                    include_hidden=bool(args.get("include_hidden", False)),
                )
            return self._json_content(res)

        if name == "query_works":
            with self._open_ro() as lib:
                res = profile.query_works(
                    lib,
                    keyword=args.get("keyword"),
                    categories=args.get("categories"),
                    statuses=args.get("statuses"),
                    brands_in=args.get("brands_in"),
                    brands_out=args.get("brands_out"),
                    tags_in=args.get("tags_in"),
                    tags_out=args.get("tags_out"),
                    locations=args.get("locations"),
                    drive=args.get("drive"),
                    min_size_gb=args.get("min_size_gb"),
                    max_size_gb=args.get("max_size_gb"),
                    bound=args.get("bound"),
                    availability=args.get("availability"),
                    include_hidden=bool(args.get("include_hidden", False)),
                    sort_by=args.get("sort_by", "last_played"),
                    sort_order=args.get("sort_order", "desc"),
                    limit=args.get("limit", 20),
                    offset=args.get("offset", 0),
                )
            return self._json_content(res)

        if name == "get_work_detail":
            wid = int(args["work_id"])
            with self._open_ro() as lib:
                res = profile.get_work_detail(
                    lib,
                    wid,
                    include_sessions=bool(args.get("include_sessions", True)),
                    sessions_limit=args.get("sessions_limit", 20),
                    include_source_tags=bool(args.get("include_source_tags", False)),
                    summary_max_chars=args.get("summary_max_chars", 2000),
                )
            return self._json_content(res)

        if name == "get_tidy_and_storage_summary":
            with self._open_ro() as lib:
                res = profile.get_tidy_and_storage_summary(
                    lib,
                    cold_candidate_min_gb=args.get("cold_candidate_min_gb", 2.0),
                    cold_candidate_inactive_days=args.get("cold_candidate_inactive_days", 60),
                    detail_limit=args.get("detail_limit", 20),
                )
            return self._json_content(res)

        if name == "search_external_sites":
            if not self.allow_network:
                raise ToolCallError("外部站点联网查询未启用：请使用 --allow-network 启动 MCP Server")
            query = str(args.get("query") or "").strip()
            if not query:
                raise ValueError("query must not be empty")
            selected = tuple(args.get("sites") or records.SITES)
            if any(s not in records.SITES for s in selected):
                raise ValueError("Unknown site in sites filter")
            limit = max(1, min(30, int(args.get("limit", 10))))
            work_id = args.get("work_id")
            client = sites.SiteClient(sites.default_transport(), token=sites.read_token())
            candidates, errors = client.search_all(query, selected)
            items = []
            ro_lib = self._open_ro() if work_id is not None else None
            try:
                if ro_lib is not None:
                    repository.get_work(ro_lib, int(work_id))
                for c in candidates[:limit]:
                    rec = c.record
                    entry = {
                        "site": rec.site,
                        "site_id": rec.site_id,
                        "ref": f"{rec.site}:{rec.site_id}",
                        "url": rec.url,
                        "title": rec.title,
                        "translated_title": rec.translated_title,
                        "brands": [b.name for b in rec.brands],
                        "release_date": rec.release_date,
                        "summary": (rec.summary[:400] + "…") if rec.summary and len(rec.summary) > 400 else rec.summary,
                        "grade": c.grade,
                        "score": c.score,
                        "complete": rec.complete,
                    }
                    if ro_lib is not None and rec.complete:
                        try:
                            plan = binding.plan_bind(ro_lib, int(work_id), rec)
                            entry["bind_preview"] = asdict(plan)
                        except Exception as exc:
                            entry["bind_preview_error"] = str(exc)
                    items.append(entry)
            finally:
                if ro_lib is not None:
                    ro_lib.close()
            return self._json_content({"candidates": items, "errors": errors})

        if name == "get_art_style_candidates":
            with self._open_ro() as lib:
                res = artstyle.list_works_needing_art_style(
                    lib,
                    limit=args.get("limit", 20),
                    offset=args.get("offset", 0),
                    include_hidden=bool(args.get("include_hidden", False)),
                    only_with_cover=bool(args.get("only_with_cover", True)),
                )
            return self._json_content(res)

        if name == "get_work_cover":
            wid = int(args["work_id"])
            with self._open_ro() as lib:
                work = repository.get_work(lib, wid)
                cover = artstyle.read_cover_image(lib, wid)
            if cover is None:
                raise ToolCallError(f"作品 {wid}（{work.title}）没有可用的本地封面")
            data, mime = cover
            meta_obj = {
                "work_id": wid,
                "title": work.title,
                "mime_type": mime,
                "size_bytes": len(data),
            }
            return [
                {"type": "text", "text": json.dumps(meta_obj, ensure_ascii=False)},
                {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": mime},
            ]

        if name == "update_work_shelf":
            self._require_writable_policy()
            wid = int(args["work_id"])
            payload: dict[str, Any] = {"work_id": wid}
            if "category" in args:
                if args["category"] is not None and args["category"] not in shelf.CATEGORIES:
                    raise ValueError(f"invalid category: {args['category']!r}")
                payload["category"] = args["category"]
            if "status" in args:
                if args["status"] is not None and args["status"] not in shelf.STATUSES:
                    raise ValueError(f"invalid status: {args['status']!r}")
                payload["status"] = args["status"]
            if len(payload) == 1:
                raise ValueError("Must provide category and/or status")
            if args.get("expected_revision") is not None:
                payload["expected_revision"] = int(args["expected_revision"])

            if self.write_policy == "propose_only" or args.get("as_proposal"):
                with self._open_ro() as lib:
                    revs = self._work_revisions(lib, [wid])
                    title = repository.get_work(lib, wid).title
                parts = []
                if "category" in payload:
                    parts.append(f"分类={payload['category']}")
                if "status" in payload:
                    parts.append(f"状态={payload['status']}")
                return self._json_content(
                    self._enqueue_proposal(
                        kind="shelf_update",
                        work_ids=[wid],
                        base_revisions=revs,
                        summary=f"调整《{title}》书架字段（{', '.join(parts)}）",
                        reason=str(args.get("reason") or "AI 建议修改分类/状态"),
                        payload=payload,
                    )
                )

            res = self.router.execute_action("set_shelf", payload)
            return self._json_content({"mode": "direct", **res})

        if name == "update_work_tags":
            self._require_writable_policy()
            wid = int(args["work_id"])
            expected_rev = int(args["expected_revision"])
            default_group = str(args.get("default_group") or "其他").strip() or "其他"
            if default_group == artstyle.ART_STYLE_GROUP_NAME:
                raise ValueError("画风标签请用画风提案")
            payload = {
                "work_id": wid,
                "expected_revision": expected_rev,
                "add_tags": list(args.get("add_tags") or []),
                "remove_tags": list(args.get("remove_tags") or []),
                "create_missing": bool(args.get("create_missing", False)),
                "default_group": default_group,
            }
            if not payload["add_tags"] and not payload["remove_tags"]:
                raise ValueError("Must provide add_tags and/or remove_tags")

            if self.write_policy == "propose_only" or args.get("as_proposal"):
                with self._open_ro() as lib:
                    revs = self._work_revisions(lib, [wid])
                    if revs[str(wid)] != expected_rev:
                        raise WriteConflict("Work changed or was removed")
                    title = repository.get_work(lib, wid).title
                return self._json_content(
                    self._enqueue_proposal(
                        kind="tags_update",
                        work_ids=[wid],
                        base_revisions=revs,
                        summary=f"调整《{title}》标签（+{len(payload['add_tags'])} / -{len(payload['remove_tags'])}）",
                        reason=str(args.get("reason") or "AI 建议修改标签"),
                        payload=payload,
                    )
                )

            res = self.router.execute_action("update_tags", payload)
            return self._json_content({"mode": "direct", **res})

        if name == "update_work_notes":
            self._require_writable_policy()
            wid = int(args["work_id"])
            expected_rev = int(args["expected_revision"])
            payload = {
                "work_id": wid,
                "expected_revision": expected_rev,
                "notes": str(args.get("notes") if args.get("notes") is not None else ""),
                "mode": str(args.get("mode") or "replace"),
            }
            if payload["mode"] not in ("replace", "append"):
                raise ValueError("mode must be replace or append")

            if self.write_policy == "propose_only" or args.get("as_proposal"):
                with self._open_ro() as lib:
                    revs = self._work_revisions(lib, [wid])
                    if revs[str(wid)] != expected_rev:
                        raise WriteConflict("Work changed or was removed")
                    detail = repository.get_work(lib, wid)
                    ai_log.compute_ai_notes(detail.notes, payload["notes"], payload["mode"])
                    title = detail.title
                return self._json_content(
                    self._enqueue_proposal(
                        kind="notes_update",
                        work_ids=[wid],
                        base_revisions=revs,
                        summary=f"更新《{title}》备注（{payload['mode']}）",
                        reason=str(args.get("reason") or "AI 建议更新备注"),
                        payload=payload,
                    )
                )

            res = self.router.execute_action("update_notes", payload)
            return self._json_content({"mode": "direct", **res})

        if name == "propose_art_style":
            self._require_writable_policy()
            raw_items = list(args.get("items") or [])
            if not raw_items:
                raise ValueError("items must be non-empty")
            norm_items = []
            wids = []
            for it in raw_items:
                wid = int(it["work_id"])
                tags = [str(t).strip() for t in (it.get("tags") or []) if str(t).strip()]
                if not tags:
                    raise ValueError(f"work_id {wid} has empty tags")
                wids.append(wid)
                norm_items.append(
                    {"work_id": wid, "tags": tags, "replace": bool(it.get("replace", False))}
                )
            with self._open_ro() as lib:
                revs = self._work_revisions(lib, wids)
                titles = {wid: repository.get_work(lib, wid).title for wid in wids}
            summary = (
                f"为《{titles[wids[0]]}》标记画风：{'、'.join(norm_items[0]['tags'])}"
                if len(norm_items) == 1
                else f"为 {len(norm_items)} 部作品批量标记画风"
            )
            return self._json_content(
                self._enqueue_proposal(
                    kind="art_style_tags",
                    work_ids=wids,
                    base_revisions=revs,
                    summary=summary,
                    reason=str(args["reason"]),
                    payload={"items": norm_items},
                    confidence=args.get("confidence"),
                )
            )

        if name == "propose_bind":
            self._require_writable_policy()
            wid = int(args["work_id"])
            ref_str = str(args["ref"]).strip()
            parsed = records.parse_ref(ref_str)
            if parsed is None:
                raise ValueError(f"无法识别的外部引用：{ref_str}")
            with self._open_ro() as lib:
                revs = self._work_revisions(lib, [wid])
                title = repository.get_work(lib, wid).title
                preview = None
                if bool(args.get("fetch_preview", True)) and self.allow_network:
                    client = sites.SiteClient(sites.default_transport(), token=sites.read_token())
                    record = client.fetch(parsed)
                    plan = binding.plan_bind(lib, wid, record)
                    preview = {
                        "site": record.site,
                        "site_id": record.site_id,
                        "record_title": record.title,
                        "translated_title": record.translated_title,
                        "plan": asdict(plan),
                    }
            payload = {
                "work_id": wid,
                "ref": f"{parsed.site}:{parsed.site_id}",
                "title_choice": args.get("title_choice"),
                "download_cover": bool(args.get("download_cover", True)),
                "bind_preview": preview,
            }
            return self._json_content(
                self._enqueue_proposal(
                    kind="bind_metadata",
                    work_ids=[wid],
                    base_revisions=revs,
                    summary=f"将《{title}》绑定到 {parsed.site}:{parsed.site_id}",
                    reason=str(args["reason"]),
                    payload=payload,
                    confidence=args.get("confidence"),
                )
            )

        if name == "propose_tidy_action":
            self._require_writable_policy()
            action = str(args["action"])
            summary = str(args["summary"])
            reason = str(args["reason"])
            with self._open_ro() as lib:
                if action == "retitle":
                    items = list(args.get("items") or [])
                    if not items:
                        raise ValueError("retitle requires items")
                    norm_items = [
                        {"work_id": int(it["work_id"]), "new_title": str(it["new_title"]).strip()}
                        for it in items
                    ]
                    if any(not it["new_title"] for it in norm_items):
                        raise ValueError("new_title must not be blank")
                    wids = [it["work_id"] for it in norm_items]
                    revs = self._work_revisions(lib, wids)
                    payload = {"items": norm_items}
                elif action == "merge_works":
                    keep_id = int(args["keep_id"])
                    other_ids = [int(x) for x in (args.get("other_ids") or [])]
                    if not other_ids or keep_id in other_ids:
                        raise ValueError("merge_works requires distinct other_ids excluding keep_id")
                    wids = [keep_id, *other_ids]
                    revs = self._work_revisions(lib, wids)
                    payload = {"keep_id": keep_id, "other_ids": other_ids}
                elif action == "remove_from_library":
                    wids = [int(x) for x in (args.get("work_ids") or [])]
                    if not wids:
                        raise ValueError("remove_from_library requires work_ids")
                    revs = self._work_revisions(lib, wids)
                    payload = {"work_ids": wids, "ignore": bool(args.get("ignore", True))}
                else:
                    raise ValueError(f"Unsupported tidy action: {action!r}")
            return self._json_content(
                self._enqueue_proposal(
                    kind=action,
                    work_ids=wids,
                    base_revisions=revs,
                    summary=summary,
                    reason=reason,
                    payload=payload,
                    confidence=args.get("confidence"),
                )
            )

        if name == "propose_storage_move":
            self._require_writable_policy()
            action = str(args["action"])
            copy_ids = [int(c) for c in (args.get("copy_ids") or [])]
            if not copy_ids:
                raise ValueError("copy_ids must not be empty")
            cold_root = args.get("cold_root")
            target_source_id = args.get("target_source_id")
            with self._open_ro() as lib:
                moves = storage.plan_moves(
                    lib,
                    copy_ids,
                    action,
                    cold_root=cold_root,
                    target_source_id=target_source_id,
                )
                storages = storage.list_storage(lib)
                wids = sorted({storages[m.copy_id].work_id for m in moves if m.copy_id in storages})
                revs = self._work_revisions(lib, wids)
            total_bytes = sum(int(m.size_bytes) for m in moves)
            summary = args.get("summary") or (
                f"搬盘计划（{action}）：{len(moves)} 份副本，约 {total_bytes / storage.GIB:.2f} GB"
            )
            payload = {
                "action": action,
                "copy_ids": [m.copy_id for m in moves],
                "cold_root": cold_root,
                "target_source_id": target_source_id,
                "estimated_bytes": total_bytes,
                "planned_moves": [
                    {
                        "copy_id": m.copy_id,
                        "src": m.src,
                        "dst": m.dst,
                        "size_bytes": int(m.size_bytes),
                    }
                    for m in moves
                ],
            }
            return self._json_content(
                self._enqueue_proposal(
                    kind="storage_move",
                    work_ids=wids,
                    base_revisions=revs,
                    summary=summary,
                    reason=str(args["reason"]),
                    payload=payload,
                    confidence=args.get("confidence"),
                )
            )

        if name == "propose_organize":
            self._require_writable_policy()
            raw_copy_ids = args.get("copy_ids")
            if not isinstance(raw_copy_ids, list) or not raw_copy_ids:
                raise ValueError("copy_ids must not be empty")
            copy_ids = [int(x) for x in raw_copy_ids]
            source_ids = [int(x) for x in args["source_ids"]] if args.get("source_ids") is not None else None
            with self._open_ro() as lib:
                plan = storage.plan_organize(lib, copy_ids=copy_ids, source_ids=source_ids)
                if not plan.moves:
                    raise ValueError(
                        f"没有需要整理的副本（跳过 {len(plan.skipped)} 份，已规范 {plan.already_ok} 份）"
                    )
                storages = storage.list_storage(lib)
                actual_copy_ids = [m.copy_id for m in plan.moves]
                wids = sorted({storages[m.copy_id].work_id for m in plan.moves if m.copy_id in storages})
                revs = self._work_revisions(lib, wids)
            total_bytes = sum(int(m.size_bytes) for m in plan.moves)
            summary = args.get("summary") or (
                f"目录整理计划：移动 {len(plan.moves)} 份，跳过 {len(plan.skipped)} 份，已规范 {plan.already_ok} 份"
            )
            planned_moves = [
                {"copy_id": m.copy_id, "src": m.src, "dst": m.dst, "size_bytes": int(m.size_bytes)}
                for m in plan.moves
            ]
            payload = {
                "copy_ids": actual_copy_ids,
                "source_ids": source_ids,
                "estimated_bytes": total_bytes,
                "planned_moves_count": len(plan.moves),
                "skipped_count": len(plan.skipped),
                "already_ok": plan.already_ok,
                "planned_moves": planned_moves,
                "sample_moves": planned_moves[:20],
            }
            return self._json_content(
                self._enqueue_proposal(
                    kind="storage_organize",
                    work_ids=wids,
                    base_revisions=revs,
                    summary=summary,
                    reason=str(args["reason"]),
                    payload=payload,
                    confidence=args.get("confidence"),
                )
            )

        if name == "get_work_route":
            wid = int(args["work_id"])
            with self._open_ro() as lib:
                repository.get_work(lib, wid)
                rt = routes.get_route(lib, wid)
            if rt is None:
                return self._json_content({"work_id": wid, "route": None})
            return self._json_content(routes.route_to_dict(rt))

        if name == "propose_route":
            self._require_writable_policy()
            wid = int(args["work_id"])
            reason = str(args.get("reason") or "").strip()
            if not reason:
                raise ValueError("reason must not be empty")
            raw_source_label = args.get("source_label")
            if raw_source_label is not None:
                if not isinstance(raw_source_label, str):
                    raise ValueError("source_label must be a string")
                source_label = raw_source_label.strip()
                if len(source_label) > 100:
                    raise ValueError("source_label 不能超过 100 字")
            else:
                source_label = ""
            spoiler_mode = args.get("spoiler_mode")
            if spoiler_mode is not None and spoiler_mode not in routes.SPOILER_MODES:
                raise ValueError(f"invalid spoiler_mode: {spoiler_mode!r}")

            validated_graph = routes.validate_route_graph(args.get("graph"))
            graph_dict = routes.graph_to_dict(validated_graph)

            with self._open_ro() as lib:
                revs = self._work_revisions(lib, [wid])
                title = repository.get_work(lib, wid).title
                existing = routes.get_route(lib, wid)

            base_route_updated_at = existing.updated_at if existing is not None else None
            payload = {
                "work_id": wid,
                "graph": graph_dict,
                "source_label": source_label,
                "spoiler_mode": spoiler_mode,
                "base_route_updated_at": base_route_updated_at,
            }
            node_count = len(validated_graph.nodes)
            ending_count = sum(1 for n in validated_graph.nodes if n.kind == "ending")
            summary = f"为《{title}》提交剧情路线图（{node_count} 节点 · {ending_count} 结局）"
            return self._json_content(
                self._enqueue_proposal(
                    kind="route_save",
                    work_ids=[wid],
                    base_revisions=revs,
                    summary=summary,
                    reason=reason,
                    payload=payload,
                    confidence=args.get("confidence"),
                )
            )

        if name == "list_proposals":
            pstore = self._proposal_store()
            items = pstore.list(
                status=args.get("status", "pending"),
                kind=args.get("kind"),
                limit=args.get("limit", 50),
            )
            return self._json_content(
                {
                    "library_uuid": self.library_uuid,
                    "pending_count": pstore.count_pending(),
                    "proposals": items,
                }
            )

        if name == "cancel_proposal":
            self._require_writable_policy()
            cancelled = self._proposal_store().cancel(
                str(args["proposal_id"]),
                reason=str(args.get("reason") or ""),
            )
            pending = self._proposal_store().count_pending()
            self.router.notify_gui("proposals_updated", {"pending_count": pending})
            return self._json_content({"proposal": cancelled, "pending_count": pending})

        raise KeyError(f"Unknown tool: {name}")
