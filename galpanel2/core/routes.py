"""Offline story route graph (DAG) model, validation, and on-demand persistence.

Only the Python standard library is used here.  The ``work_routes`` and
``work_route_progress`` tables are created on demand (like ``shelf.py`` and
``storage.py``) so ``PRAGMA user_version`` stays at 6 and read-only libraries
can always be inspected safely.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import os
import re

from .domain import GalPanelError, utc_now

ROUTE_SCHEMA_VERSION = 1
NODE_KINDS = ("start", "chapter", "choice", "save", "route", "ending")
ENDING_TYPES = ("true", "good", "normal", "bad", "harem", "other")
EDGE_KINDS = ("choice", "auto", "load_save", "unlock")
SOURCE_KINDS = ("2dfan", "url", "text", "file", "manual")
SPOILER_MODES = ("hide", "show")
DEFAULT_SPOILER_MODE = "hide"
COLOR_TOKENS = ("beni", "kin", "wakaba", "yamabuki", "status_want", "sakura", "sub", "ai")

MAX_NODES = 300
MAX_EDGES = 600

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CTRL_INLINE_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_CREATE_ROUTES_SQL = """CREATE TABLE IF NOT EXISTS work_routes(
  work_id INTEGER PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
  schema_version INTEGER NOT NULL DEFAULT 1,
  graph_json TEXT NOT NULL,
  source_kind TEXT NOT NULL CHECK(source_kind IN ('2dfan','url','text','file','manual')),
  source_label TEXT NOT NULL DEFAULT '',
  source_url TEXT,
  raw_text TEXT,
  spoiler_mode TEXT NOT NULL DEFAULT 'hide' CHECK(spoiler_mode IN ('hide','show')),
  updated_at TEXT NOT NULL
)"""

_CREATE_PROGRESS_SQL = """CREATE TABLE IF NOT EXISTS work_route_progress(
  work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
  node_id TEXT NOT NULL,
  checked_at TEXT NOT NULL,
  PRIMARY KEY(work_id, node_id)
)"""


class RouteError(GalPanelError):
    """Base error for story route loading, compilation, or persistence."""


class RouteValidationError(RouteError):
    """Raised when a route graph fails structural or DAG validation."""

    def __init__(self, message: str, *, errors: tuple[str, ...] = ()):
        self.errors = tuple(errors)
        super().__init__(message)


@dataclass(frozen=True)
class RouteDef:
    id: str
    name: str
    spoiler_name: str | None = None
    color_token: str = "sub"
    is_spoiler: bool = False
    unlock_hint: str = ""


@dataclass(frozen=True)
class RouteNode:
    id: str
    kind: str
    title: str
    route_id: str | None = None
    ending_type: str | None = None
    save_slot: str | None = None
    note: str = ""
    spoiler: bool = False
    spoiler_title: str | None = None
    order_hint: int | None = None


@dataclass(frozen=True)
class RouteEdge:
    id: str
    source: str
    target: str
    label: str = ""
    condition: str = ""
    kind: str = "choice"
    spoiler: bool = False


@dataclass(frozen=True)
class RouteGraph:
    schema_version: int
    recommended_order: tuple[str, ...]
    recommended_order_note: str
    routes: tuple[RouteDef, ...]
    nodes: tuple[RouteNode, ...]
    edges: tuple[RouteEdge, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteSource:
    kind: str
    label: str = ""
    url: str | None = None
    fetched_at: str = ""


@dataclass(frozen=True)
class WorkRoute:
    work_id: int
    graph: RouteGraph
    source: RouteSource
    raw_text: str | None
    spoiler_mode: str
    updated_at: str
    progress: frozenset[str] = frozenset()
    dropped_progress: int = 0


def _clean_text(value: object, *, max_len: int = 300, multiline: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    if multiline:
        text = _CTRL_MULTI_RE.sub("", text)
    else:
        text = _CTRL_INLINE_RE.sub(" ", text)
    text = text.strip()
    if len(text) > max_len:
        text = text[:max_len].rstrip()
    return text


def _opt_text(value: object, *, max_len: int = 200, multiline: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("expected string or null")
    cleaned = _clean_text(value, max_len=max_len, multiline=multiline)
    return cleaned or None


def _as_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValueError("expected boolean")


def _find_cycle(adj: dict[str, list[str]], remaining: set[str]) -> list[str]:
    """Return one deterministic cycle path inside ``remaining`` for diagnostics."""
    state: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for nxt in adj.get(node, ()):
            if nxt not in remaining:
                continue
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                idx = stack.index(nxt)
                return stack[idx:] + [nxt]
            if nxt_state == 0:
                found = dfs(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for start in sorted(remaining):
        if state.get(start, 0) == 0:
            found = dfs(start)
            if found:
                return found
    return sorted(remaining)


def graph_to_dict(graph: RouteGraph) -> dict:
    """Serialize a ``RouteGraph`` to canonical schema v1 dictionary form."""
    return {
        "schema_version": graph.schema_version,
        "recommended_order": list(graph.recommended_order),
        "recommended_order_note": graph.recommended_order_note,
        "routes": [
            {
                "id": r.id,
                "name": r.name,
                "spoiler_name": r.spoiler_name,
                "color_token": r.color_token,
                "is_spoiler": r.is_spoiler,
                "unlock_hint": r.unlock_hint,
            }
            for r in graph.routes
        ],
        "nodes": [
            {
                "id": n.id,
                "kind": n.kind,
                "title": n.title,
                "route_id": n.route_id,
                "ending_type": n.ending_type,
                "save_slot": n.save_slot,
                "note": n.note,
                "spoiler": n.spoiler,
                "spoiler_title": n.spoiler_title,
                "order_hint": n.order_hint,
            }
            for n in graph.nodes
        ],
        "edges": [
            {
                "id": e.id,
                "source": e.source,
                "target": e.target,
                "label": e.label,
                "condition": e.condition,
                "kind": e.kind,
                "spoiler": e.spoiler,
            }
            for e in graph.edges
        ],
        "warnings": list(graph.warnings),
    }


def validate_route_graph(data: dict | RouteGraph) -> RouteGraph:
    """Validate and normalize a route graph dict (or RouteGraph) as a strict DAG."""
    if isinstance(data, RouteGraph):
        data = graph_to_dict(data)
    if not isinstance(data, dict):
        raise RouteValidationError("路线图数据必须是 JSON 对象", errors=("root must be an object",))

    errors: list[str] = []
    warnings: list[str] = []

    raw_ver = data.get("schema_version", ROUTE_SCHEMA_VERSION)
    if isinstance(raw_ver, bool) or raw_ver != ROUTE_SCHEMA_VERSION:
        errors.append(f"不支持的 schema_version: {raw_ver!r}")

    raw_routes = data.get("routes", [])
    if raw_routes is None:
        raw_routes = []
    if not isinstance(raw_routes, list):
        errors.append("routes 必须是列表")
        raw_routes = []

    routes_list: list[RouteDef] = []
    routes_by_id: dict[str, RouteDef] = {}
    for idx, item in enumerate(raw_routes):
        if not isinstance(item, dict):
            errors.append(f"routes[{idx}] 必须是对象")
            continue
        rid = item.get("id")
        if not isinstance(rid, str) or not _ID_RE.fullmatch(rid):
            errors.append(f"routes[{idx}].id 无效: {rid!r}")
            continue
        if rid in routes_by_id:
            errors.append(f"routes[{idx}].id 重复: {rid}")
            continue
        name = _clean_text(item.get("name"), max_len=120)
        if not name:
            errors.append(f"routes[{idx}]({rid}) 缺少 name")
            continue
        try:
            spoiler_name = _opt_text(item.get("spoiler_name"), max_len=120)
        except ValueError:
            errors.append(f"routes[{idx}]({rid}).spoiler_name 类型无效")
            spoiler_name = None
        token = item.get("color_token") or "sub"
        if not isinstance(token, str) or token not in COLOR_TOKENS:
            token = "sub"
        try:
            is_spoiler = _as_bool(item.get("is_spoiler"), False)
        except ValueError:
            errors.append(f"routes[{idx}]({rid}).is_spoiler 必须是布尔值")
            is_spoiler = False
        unlock_hint = _clean_text(item.get("unlock_hint", ""), max_len=300, multiline=True)
        rdef = RouteDef(
            id=rid,
            name=name,
            spoiler_name=spoiler_name,
            color_token=token,
            is_spoiler=is_spoiler,
            unlock_hint=unlock_hint,
        )
        routes_by_id[rid] = rdef
        routes_list.append(rdef)

    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        errors.append("nodes 必须是非空列表")
        raw_nodes = []
    elif len(raw_nodes) > MAX_NODES:
        errors.append(f"节点数量 {len(raw_nodes)} 超过上限 {MAX_NODES}")

    nodes_list: list[RouteNode] = []
    node_ids: set[str] = set()
    for idx, item in enumerate(raw_nodes[:MAX_NODES]):
        if not isinstance(item, dict):
            errors.append(f"nodes[{idx}] 必须是对象")
            continue
        nid = item.get("id")
        if not isinstance(nid, str) or not _ID_RE.fullmatch(nid):
            errors.append(f"nodes[{idx}].id 无效: {nid!r}")
            continue
        if nid in node_ids:
            errors.append(f"nodes[{idx}].id 重复: {nid}")
            continue
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in NODE_KINDS:
            errors.append(f"nodes[{idx}]({nid}).kind 无效: {kind!r}")
            continue
        title = _clean_text(item.get("title"), max_len=200)
        if not title:
            errors.append(f"nodes[{idx}]({nid}) 缺少 title")
            continue

        raw_rid = item.get("route_id")
        route_id: str | None = None
        if raw_rid is not None and raw_rid != "":
            if not isinstance(raw_rid, str) or not _ID_RE.fullmatch(raw_rid):
                errors.append(f"nodes[{idx}]({nid}).route_id 无效: {raw_rid!r}")
                continue
            route_id = raw_rid
            if route_id not in routes_by_id:
                auto_route = RouteDef(id=route_id, name=route_id, color_token="sub")
                routes_by_id[route_id] = auto_route
                routes_list.append(auto_route)

        raw_ending = item.get("ending_type")
        ending_type: str | None = None
        if raw_ending is not None and raw_ending != "":
            if not isinstance(raw_ending, str) or raw_ending not in ENDING_TYPES:
                errors.append(f"nodes[{idx}]({nid}).ending_type 无效: {raw_ending!r}")
                continue
            if kind == "ending":
                ending_type = raw_ending
        elif kind == "ending":
            ending_type = "other"

        try:
            save_slot = _opt_text(item.get("save_slot"), max_len=80)
        except ValueError:
            errors.append(f"nodes[{idx}]({nid}).save_slot 类型无效")
            save_slot = None
        note = _clean_text(item.get("note", ""), max_len=800, multiline=True)
        try:
            spoiler = _as_bool(item.get("spoiler"), False)
        except ValueError:
            errors.append(f"nodes[{idx}]({nid}).spoiler 必须是布尔值")
            spoiler = False
        try:
            spoiler_title = _opt_text(item.get("spoiler_title"), max_len=160)
        except ValueError:
            errors.append(f"nodes[{idx}]({nid}).spoiler_title 类型无效")
            spoiler_title = None
        raw_hint = item.get("order_hint")
        order_hint: int | None = None
        if raw_hint is not None:
            if isinstance(raw_hint, bool) or not isinstance(raw_hint, int):
                errors.append(f"nodes[{idx}]({nid}).order_hint 必须是整数")
                continue
            order_hint = raw_hint

        node_ids.add(nid)
        nodes_list.append(
            RouteNode(
                id=nid,
                kind=kind,
                title=title,
                route_id=route_id,
                ending_type=ending_type,
                save_slot=save_slot,
                note=note,
                spoiler=spoiler,
                spoiler_title=spoiler_title,
                order_hint=order_hint,
            )
        )

    raw_edges = data.get("edges", [])
    if raw_edges is None:
        raw_edges = []
    if not isinstance(raw_edges, list):
        errors.append("edges 必须是列表")
        raw_edges = []
    elif len(raw_edges) > MAX_EDGES:
        errors.append(f"连线数量 {len(raw_edges)} 超过上限 {MAX_EDGES}")

    edges_list: list[RouteEdge] = []
    edge_ids: set[str] = set()
    pending_edges: list[tuple[int, dict]] = []
    for idx, item in enumerate(raw_edges[:MAX_EDGES]):
        if not isinstance(item, dict):
            errors.append(f"edges[{idx}] 必须是对象")
            continue
        eid = item.get("id")
        if eid is not None and eid != "":
            if not isinstance(eid, str) or not _ID_RE.fullmatch(eid):
                errors.append(f"edges[{idx}].id 无效: {eid!r}")
                continue
            if eid in edge_ids:
                errors.append(f"edges[{idx}].id 重复: {eid}")
                continue
            edge_ids.add(eid)
        pending_edges.append((idx, item))

    auto_edge_seq = 1
    for idx, item in pending_edges:
        eid = item.get("id")
        if not eid:
            while f"e{auto_edge_seq}" in edge_ids:
                auto_edge_seq += 1
            eid = f"e{auto_edge_seq}"
            edge_ids.add(eid)
            auto_edge_seq += 1
        src = item.get("source")
        dst = item.get("target")
        if not isinstance(src, str) or src not in node_ids:
            errors.append(f"edges[{idx}]({eid}).source 不存在: {src!r}")
            continue
        if not isinstance(dst, str) or dst not in node_ids:
            errors.append(f"edges[{idx}]({eid}).target 不存在: {dst!r}")
            continue
        if src == dst:
            errors.append(f"edges[{idx}]({eid}) 不允许自环 ({src} -> {dst})")
            continue
        ekind = item.get("kind") or "choice"
        if not isinstance(ekind, str) or ekind not in EDGE_KINDS:
            errors.append(f"edges[{idx}]({eid}).kind 无效: {ekind!r}")
            continue
        label = _clean_text(item.get("label", ""), max_len=200)
        condition = _clean_text(item.get("condition", ""), max_len=300, multiline=True)
        try:
            spoiler = _as_bool(item.get("spoiler"), False)
        except ValueError:
            errors.append(f"edges[{idx}]({eid}).spoiler 必须是布尔值")
            spoiler = False
        edges_list.append(
            RouteEdge(
                id=eid,
                source=src,
                target=dst,
                label=label,
                condition=condition,
                kind=ekind,
                spoiler=spoiler,
            )
        )

    # DAG cycle detection via Kahn's topological sort.
    if node_ids:
        indeg: dict[str, int] = {nid: 0 for nid in node_ids}
        adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
        outdeg: dict[str, int] = {nid: 0 for nid in node_ids}
        for edge in edges_list:
            adj[edge.source].append(edge.target)
            indeg[edge.target] += 1
            outdeg[edge.source] += 1

        queue = deque(nid for nid in node_ids if indeg[nid] == 0)
        visited = 0
        while queue:
            cur = queue.popleft()
            visited += 1
            for nxt in adj[cur]:
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    queue.append(nxt)

        if visited < len(node_ids):
            remaining = {nid for nid, deg in indeg.items() if deg > 0}
            cycle = _find_cycle(adj, remaining)
            errors.append("检测到有向环，必须保持无环有向图（DAG）：" + " -> ".join(cycle))

        if not errors and len(node_ids) > 1:
            isolated = [
                n.id for n in nodes_list
                if sum(1 for e in edges_list if e.target == n.id) == 0 and outdeg[n.id] == 0
            ]
            if isolated:
                warnings.append("存在孤立节点：" + "、".join(isolated[:8]))

    raw_order = data.get("recommended_order", [])
    if raw_order is None:
        raw_order = []
    if not isinstance(raw_order, list):
        errors.append("recommended_order 必须是列表")
        raw_order = []

    rec_order: list[str] = []
    unknown_order: list[str] = []
    for entry in raw_order:
        if not isinstance(entry, str):
            errors.append(f"recommended_order 项必须是字符串: {entry!r}")
            continue
        cleaned = _clean_text(entry, max_len=64)
        if not cleaned:
            continue
        if cleaned in routes_by_id:
            if cleaned not in rec_order:
                rec_order.append(cleaned)
        else:
            unknown_order.append(cleaned)
    if unknown_order:
        warnings.append("recommended_order 包含未声明路线：" + "、".join(unknown_order))

    rec_note = _clean_text(data.get("recommended_order_note", ""), max_len=400, multiline=True)
    raw_warnings = data.get("warnings", [])
    if isinstance(raw_warnings, list):
        for w in raw_warnings:
            text = _clean_text(w, max_len=300)
            if text and text not in warnings:
                warnings.append(text)

    if errors:
        summary = "；".join(errors[:5])
        if len(errors) > 5:
            summary += f"（共 {len(errors)} 项错误）"
        raise RouteValidationError(summary, errors=tuple(errors))

    return RouteGraph(
        schema_version=ROUTE_SCHEMA_VERSION,
        recommended_order=tuple(rec_order),
        recommended_order_note=rec_note,
        routes=tuple(routes_list),
        nodes=tuple(nodes_list),
        edges=tuple(edges_list),
        warnings=tuple(warnings),
    )


def ancestor_subgraph(graph: RouteGraph, target_node_id: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(node_ids, edge_ids)`` for all ancestors leading to ``target_node_id``."""
    node_set = {n.id for n in graph.nodes}
    if target_node_id not in node_set:
        return frozenset(), frozenset()
    incoming: dict[str, list[RouteEdge]] = {nid: [] for nid in node_set}
    for edge in graph.edges:
        incoming[edge.target].append(edge)

    seen_nodes: set[str] = {target_node_id}
    seen_edges: set[str] = set()
    queue = deque([target_node_id])
    while queue:
        cur = queue.popleft()
        for edge in incoming.get(cur, ()):
            seen_edges.add(edge.id)
            if edge.source not in seen_nodes:
                seen_nodes.add(edge.source)
                queue.append(edge.source)
    return frozenset(seen_nodes), frozenset(seen_edges)


def _tables_present(c) -> tuple[bool, bool]:
    rows = {
        r[0]
        for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('work_routes','work_route_progress')"
        )
    }
    return ("work_routes" in rows, "work_route_progress" in rows)


def _row_to_work_route(row, progress: frozenset[str]) -> WorkRoute:
    raw_graph = json.loads(row["graph_json"])
    graph = validate_route_graph(raw_graph)
    source = RouteSource(
        kind=row["source_kind"],
        label=row["source_label"] or "",
        url=row["source_url"],
        fetched_at=row["updated_at"],
    )
    valid_ids = {n.id for n in graph.nodes}
    return WorkRoute(
        work_id=int(row["work_id"]),
        graph=graph,
        source=source,
        raw_text=row["raw_text"],
        spoiler_mode=row["spoiler_mode"] if row["spoiler_mode"] in SPOILER_MODES else DEFAULT_SPOILER_MODE,
        updated_at=row["updated_at"],
        progress=frozenset(nid for nid in progress if nid in valid_ids),
    )


def get_route(lib, work_id: int) -> WorkRoute | None:
    """Read the route graph and progress for one work (safe on read-only DBs)."""
    with lib.connection() as c:
        has_routes, has_progress = _tables_present(c)
        if not has_routes:
            return None
        row = c.execute(
            "SELECT r.work_id, r.schema_version, r.graph_json, r.source_kind, r.source_label, "
            "r.source_url, r.raw_text, r.spoiler_mode, r.updated_at "
            "FROM work_routes r JOIN works w ON w.id = r.work_id WHERE r.work_id=?",
            (work_id,),
        ).fetchone()
        if row is None:
            return None
        progress: set[str] = set()
        if has_progress:
            progress = {
                r[0]
                for r in c.execute(
                    "SELECT node_id FROM work_route_progress WHERE work_id=?",
                    (work_id,),
                )
            }
    return _row_to_work_route(row, frozenset(progress))


def list_routes(lib) -> dict[int, WorkRoute]:
    """Read all saved routes and progress keyed by work_id (safe on read-only DBs)."""
    with lib.connection() as c:
        has_routes, has_progress = _tables_present(c)
        if not has_routes:
            return {}
        rows = c.execute(
            "SELECT r.work_id, r.schema_version, r.graph_json, r.source_kind, r.source_label, "
            "r.source_url, r.raw_text, r.spoiler_mode, r.updated_at "
            "FROM work_routes r JOIN works w ON w.id = r.work_id ORDER BY r.work_id"
        ).fetchall()
        progress_map: dict[int, set[str]] = {}
        if has_progress:
            for wid, nid in c.execute("SELECT work_id, node_id FROM work_route_progress"):
                progress_map.setdefault(int(wid), set()).add(nid)
    out: dict[int, WorkRoute] = {}
    for row in rows:
        wid = int(row["work_id"])
        try:
            out[wid] = _row_to_work_route(row, frozenset(progress_map.get(wid, ())))
        except (ValueError, RouteError):
            continue
    return out


def _maybe_backup_for_route(lib, work_id: int) -> None:
    if not getattr(lib, "path", None) or not os.path.isfile(lib.path):
        return
    from .tidy import backup_library
    with lib.connection() as c:
        has_routes, _ = _tables_present(c)
        if not has_routes:
            return
        exists = c.execute("SELECT 1 FROM work_routes WHERE work_id=?", (work_id,)).fetchone()
    if exists is not None:
        backup_library(lib, "route")


def save_route(
    lib,
    work_id: int,
    graph: RouteGraph | dict,
    *,
    source_kind: str,
    source_label: str = "",
    source_url: str | None = None,
    raw_text: str | None = None,
    spoiler_mode: str | None = None,
    backup_on_overwrite: bool = True,
) -> WorkRoute:
    """Validate and save a route graph atomically, preserving matching progress."""
    if lib.readonly:
        raise ValueError("Library is read-only")
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"invalid source_kind: {source_kind!r}")
    if spoiler_mode is not None and spoiler_mode not in SPOILER_MODES:
        raise ValueError(f"invalid spoiler_mode: {spoiler_mode!r}")

    validated = validate_route_graph(graph)
    graph_json = json.dumps(graph_to_dict(validated), ensure_ascii=False, separators=(",", ":"))
    label = _clean_text(source_label, max_len=200)
    url_clean = _opt_text(source_url, max_len=1000) if source_url is not None else None
    raw_clean = raw_text if raw_text is None else str(raw_text)[:200_000]
    now = utc_now()

    if backup_on_overwrite:
        _maybe_backup_for_route(lib, work_id)

    valid_ids = {n.id for n in validated.nodes}
    new_by_sig: dict[tuple[str, str], list[str]] = {}
    for n in validated.nodes:
        sig = (n.kind, n.title.strip().casefold())
        new_by_sig.setdefault(sig, []).append(n.id)

    with lib.transaction() as c:
        if c.execute("SELECT 1 FROM works WHERE id=?", (work_id,)).fetchone() is None:
            raise KeyError(work_id)
        c.execute(_CREATE_ROUTES_SQL)
        c.execute(_CREATE_PROGRESS_SQL)

        existing = c.execute(
            "SELECT spoiler_mode, graph_json FROM work_routes WHERE work_id=?",
            (work_id,),
        ).fetchone()
        effective_spoiler = spoiler_mode or (existing[0] if existing else DEFAULT_SPOILER_MODE)
        if effective_spoiler not in SPOILER_MODES:
            effective_spoiler = DEFAULT_SPOILER_MODE

        old_nodes_by_id: dict[str, tuple[str, str]] = {}
        if existing is not None and existing[1]:
            try:
                old_raw = json.loads(existing[1])
                for node_obj in old_raw.get("nodes") or ():
                    if isinstance(node_obj, dict) and isinstance(node_obj.get("id"), str):
                        okind = str(node_obj.get("kind") or "")
                        otitle = str(node_obj.get("title") or "").strip().casefold()
                        old_nodes_by_id[node_obj["id"]] = (okind, otitle)
            except (ValueError, TypeError, AttributeError):
                old_nodes_by_id = {}

        c.execute(
            "INSERT INTO work_routes("
            "work_id, schema_version, graph_json, source_kind, source_label, "
            "source_url, raw_text, spoiler_mode, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(work_id) DO UPDATE SET "
            "schema_version=excluded.schema_version, "
            "graph_json=excluded.graph_json, "
            "source_kind=excluded.source_kind, "
            "source_label=excluded.source_label, "
            "source_url=excluded.source_url, "
            "raw_text=excluded.raw_text, "
            "spoiler_mode=excluded.spoiler_mode, "
            "updated_at=excluded.updated_at",
            (
                work_id,
                ROUTE_SCHEMA_VERSION,
                graph_json,
                source_kind,
                label,
                url_clean,
                raw_clean,
                effective_spoiler,
                now,
            ),
        )

        # Preserve matching IDs; migrate missing IDs when uniquely matched by (kind, title).
        old_rows = c.execute(
            "SELECT node_id, checked_at FROM work_route_progress WHERE work_id=?",
            (work_id,),
        ).fetchall()
        kept_ids: set[str] = set()
        dropped_progress = 0
        for nid, checked_at in old_rows:
            if nid in valid_ids:
                kept_ids.add(nid)
                continue
            sig = old_nodes_by_id.get(nid)
            cands = new_by_sig.get(sig, []) if sig else []
            c.execute(
                "DELETE FROM work_route_progress WHERE work_id=? AND node_id=?",
                (work_id, nid),
            )
            if len(cands) == 1:
                new_nid = cands[0]
                c.execute(
                    "INSERT INTO work_route_progress(work_id, node_id, checked_at) VALUES(?,?,?) "
                    "ON CONFLICT(work_id, node_id) DO NOTHING",
                    (work_id, new_nid, checked_at),
                )
                kept_ids.add(new_nid)
            else:
                dropped_progress += 1
        kept_progress = frozenset(kept_ids)

    return WorkRoute(
        work_id=work_id,
        graph=validated,
        source=RouteSource(kind=source_kind, label=label, url=url_clean, fetched_at=now),
        raw_text=raw_clean,
        spoiler_mode=effective_spoiler,
        updated_at=now,
        progress=kept_progress,
        dropped_progress=dropped_progress,
    )


def delete_route(lib, work_id: int, *, backup: bool = True) -> bool:
    """Delete a work's route graph and progress atomically; return whether one existed."""
    if lib.readonly:
        raise ValueError("Library is read-only")
    if backup:
        _maybe_backup_for_route(lib, work_id)
    with lib.transaction() as c:
        has_routes, has_progress = _tables_present(c)
        if not has_routes:
            return False
        cur = c.execute("DELETE FROM work_routes WHERE work_id=?", (work_id,))
        if has_progress:
            c.execute("DELETE FROM work_route_progress WHERE work_id=?", (work_id,))
        return cur.rowcount > 0


def set_node_progress(lib, work_id: int, node_id: str, done: bool) -> frozenset[str]:
    """Toggle one node's completion state and return the updated set of node IDs."""
    if lib.readonly:
        raise ValueError("Library is read-only")
    route = get_route(lib, work_id)
    if route is None:
        raise KeyError(f"work {work_id} has no saved route")
    valid_ids = {n.id for n in route.graph.nodes}
    if node_id not in valid_ids:
        raise KeyError(f"node {node_id!r} not in route for work {work_id}")

    now = utc_now()
    with lib.transaction() as c:
        c.execute(_CREATE_PROGRESS_SQL)
        if done:
            c.execute(
                "INSERT INTO work_route_progress(work_id, node_id, checked_at) VALUES(?,?,?) "
                "ON CONFLICT(work_id, node_id) DO UPDATE SET checked_at=excluded.checked_at",
                (work_id, node_id, now),
            )
        else:
            c.execute(
                "DELETE FROM work_route_progress WHERE work_id=? AND node_id=?",
                (work_id, node_id),
            )
        rows = c.execute(
            "SELECT node_id FROM work_route_progress WHERE work_id=?",
            (work_id,),
        ).fetchall()
    return frozenset(r[0] for r in rows if r[0] in valid_ids)


def set_spoiler_mode(lib, work_id: int, mode: str) -> str:
    """Update and persist the per-work spoiler protection mode ('hide' | 'show')."""
    if lib.readonly:
        raise ValueError("Library is read-only")
    if mode not in SPOILER_MODES:
        raise ValueError(f"invalid spoiler_mode: {mode!r}")
    with lib.transaction() as c:
        has_routes, _ = _tables_present(c)
        if not has_routes:
            raise KeyError(f"work {work_id} has no saved route")
        cur = c.execute(
            "UPDATE work_routes SET spoiler_mode=?, updated_at=? WHERE work_id=?",
            (mode, utc_now(), work_id),
        )
        if cur.rowcount == 0:
            raise KeyError(f"work {work_id} has no saved route")
    return mode


def route_to_dict(route: WorkRoute) -> dict:
    """Convert a ``WorkRoute`` into a JSON-serializable dictionary."""
    return {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "work_id": route.work_id,
        "source": {
            "kind": route.source.kind,
            "label": route.source.label,
            "url": route.source.url,
            "fetched_at": route.source.fetched_at,
        },
        "spoiler_mode": route.spoiler_mode,
        "updated_at": route.updated_at,
        "progress": sorted(route.progress),
        "graph": graph_to_dict(route.graph),
    }


def export_route_json(route: WorkRoute) -> str:
    """Serialize a ``WorkRoute`` into portable formatted JSON."""
    return json.dumps(route_to_dict(route), ensure_ascii=False, indent=2)


def estimate_dropped_progress(existing: WorkRoute | None, new_graph: RouteGraph | dict) -> int:
    """Estimate how many checked progress nodes would be dropped if ``new_graph`` replaces ``existing``."""
    if existing is None or not existing.progress:
        return 0
    validated = validate_route_graph(new_graph)
    valid_ids = {n.id for n in validated.nodes}
    new_by_sig: dict[tuple[str, str], list[str]] = {}
    for n in validated.nodes:
        sig = (n.kind, n.title.strip().casefold())
        new_by_sig.setdefault(sig, []).append(n.id)
    old_by_id = {n.id: (n.kind, n.title.strip().casefold()) for n in existing.graph.nodes}
    dropped = 0
    for nid in existing.progress:
        if nid in valid_ids:
            continue
        sig = old_by_id.get(nid)
        cands = new_by_sig.get(sig, []) if sig else []
        if len(cands) != 1:
            dropped += 1
    return dropped
