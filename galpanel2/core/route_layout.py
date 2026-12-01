"""Pure-stdlib deterministic Sugiyama-style DAG layout for story route graphs."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass

from .routes import RouteGraph, RouteNode

NODE_SIZES: dict[str, tuple[float, float]] = {
    "save": (188.0, 58.0),
    "choice": (212.0, 66.0),
    "ending": (216.0, 68.0),
    "start": (196.0, 60.0),
    "chapter": (198.0, 60.0),
    "route": (200.0, 62.0),
}

PADDING = 44.0
LAYER_GAP_LR = 98.0
LAYER_GAP_TB = 78.0
SIBLING_GAP_LR = 28.0
SIBLING_GAP_TB = 28.0
VIRTUAL_THICKNESS = 18.0


@dataclass(frozen=True)
class LayoutNode:
    id: str
    x: float
    y: float
    width: float
    height: float
    layer: int
    order: int


@dataclass(frozen=True)
class LayoutEdge:
    id: str
    source: str
    target: str
    points: tuple[tuple[float, float], ...]
    label_pos: tuple[float, float]


@dataclass(frozen=True)
class RouteLayout:
    direction: str
    width: float
    height: float
    nodes: dict[str, LayoutNode]
    edges: tuple[LayoutEdge, ...]


@dataclass
class _Item:
    key: str
    is_virtual: bool
    w: float
    h: float
    layer: int
    edge_id: str | None = None


def _node_size(node: RouteNode) -> tuple[float, float]:
    return NODE_SIZES.get(node.kind, (198.0, 60.0))


def _topo_order(graph: RouteGraph, route_rank: dict[str, int]) -> list[str]:
    node_idx = {n.id: i for i, n in enumerate(graph.nodes)}
    nodes_by_id = {n.id: n for n in graph.nodes}
    indeg: dict[str, int] = {n.id: 0 for n in graph.nodes}
    adj: dict[str, list[str]] = {n.id: [] for n in graph.nodes}
    for e in graph.edges:
        adj[e.source].append(e.target)
        indeg[e.target] += 1

    def sort_key(nid: str) -> tuple[int, int, int]:
        n = nodes_by_id[nid]
        hint = n.order_hint if n.order_hint is not None else 10**9
        rr = route_rank.get(n.route_id or "", 10**6)
        return (hint, rr, node_idx[nid])

    ready = sorted((nid for nid, d in indeg.items() if d == 0), key=sort_key)
    queue = deque(ready)
    order: list[str] = []
    while queue:
        cur = queue.popleft()
        order.append(cur)
        newly_ready: list[str] = []
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                newly_ready.append(nxt)
        if newly_ready:
            merged = sorted(list(queue) + newly_ready, key=sort_key)
            queue = deque(merged)
    if len(order) != len(graph.nodes):
        raise ValueError("Graph contains a cycle and cannot be laid out as a DAG")
    return order


def _cubic_midpoint(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
) -> tuple[float, float]:
    return (
        0.125 * p0[0] + 0.375 * p1[0] + 0.375 * p2[0] + 0.125 * p3[0],
        0.125 * p0[1] + 0.375 * p1[1] + 0.375 * p2[1] + 0.125 * p3[1],
    )


def compute_layout(graph: RouteGraph, *, direction: str = "LR") -> RouteLayout:
    """Compute deterministic non-overlapping DAG coordinates in ``LR`` or ``TB``."""
    if direction not in ("LR", "TB"):
        raise ValueError(f"Unsupported layout direction: {direction!r}")
    if not graph.nodes:
        return RouteLayout(direction=direction, width=320.0, height=180.0, nodes={}, edges=())

    route_rank: dict[str, int] = {}
    for i, rid in enumerate(graph.recommended_order):
        route_rank.setdefault(rid, i)
    offset = len(route_rank)
    for i, r in enumerate(graph.routes):
        route_rank.setdefault(r.id, offset + i)

    nodes_by_id = {n.id: n for n in graph.nodes}
    node_index = {n.id: i for i, n in enumerate(graph.nodes)}
    parents: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        parents[e.target].append(e.source)

    topo = _topo_order(graph, route_rank)
    layer_of: dict[str, int] = {}
    for nid in topo:
        ps = parents.get(nid, ())
        layer_of[nid] = max((layer_of[p] + 1 for p in ps), default=0)

    max_layer = max(layer_of.values(), default=0)
    layers: list[list[_Item]] = [[] for _ in range(max_layer + 1)]
    items_by_key: dict[str, _Item] = {}

    for nid in topo:
        n = nodes_by_id[nid]
        w, h = _node_size(n)
        item = _Item(key=nid, is_virtual=False, w=w, h=h, layer=layer_of[nid])
        items_by_key[nid] = item
        layers[layer_of[nid]].append(item)

    # Insert virtual dummy items so long edges do not cut through intermediate cards.
    edge_chains: dict[str, list[str]] = {}
    v_preds: dict[str, list[str]] = defaultdict(list)
    v_succs: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        l_src = layer_of[e.source]
        l_dst = layer_of[e.target]
        chain = [e.source]
        for mid_layer in range(l_src + 1, l_dst):
            v_key = f"__v:{e.id}:{mid_layer}"
            vw = VIRTUAL_THICKNESS if direction == "TB" else VIRTUAL_THICKNESS
            vh = VIRTUAL_THICKNESS
            v_item = _Item(key=v_key, is_virtual=True, w=vw, h=vh, layer=mid_layer, edge_id=e.id)
            items_by_key[v_key] = v_item
            layers[mid_layer].append(v_item)
            chain.append(v_key)
        chain.append(e.target)
        edge_chains[e.id] = chain
        for a, b in zip(chain, chain[1:]):
            v_succs[a].append(b)
            v_preds[b].append(a)

    def initial_key(item: _Item) -> tuple[int, int, int, str]:
        if item.is_virtual:
            return (1, 10**8, 10**8, item.key)
        n = nodes_by_id[item.key]
        rr = route_rank.get(n.route_id or "", 10**6)
        hint = n.order_hint if n.order_hint is not None else 10**8
        return (0, rr, hint, f"{node_index[item.key]:06d}")

    for idx_layer, layer_items in enumerate(layers):
        layer_items.sort(key=initial_key)

    # Barycenter crossing-reduction sweeps (forward and backward).
    pos_in_layer: dict[str, int] = {}
    for layer_items in layers:
        for i, item in enumerate(layer_items):
            pos_in_layer[item.key] = i

    for _ in range(4):
        for l_idx in range(1, max_layer + 1):
            def fwd_key(item: _Item) -> tuple[float, int]:
                preds = v_preds.get(item.key, ())
                if preds:
                    avg = sum(pos_in_layer[p] for p in preds) / len(preds)
                else:
                    avg = float(pos_in_layer[item.key])
                return (avg, pos_in_layer[item.key])

            layers[l_idx].sort(key=fwd_key)
            for i, item in enumerate(layers[l_idx]):
                pos_in_layer[item.key] = i

        for l_idx in range(max_layer - 1, -1, -1):
            def bwd_key(item: _Item) -> tuple[float, int]:
                succs = v_succs.get(item.key, ())
                if succs:
                    avg = sum(pos_in_layer[s] for s in succs) / len(succs)
                else:
                    avg = float(pos_in_layer[item.key])
                return (avg, pos_in_layer[item.key])

            layers[l_idx].sort(key=bwd_key)
            for i, item in enumerate(layers[l_idx]):
                pos_in_layer[item.key] = i

    gap_sibling = SIBLING_GAP_LR if direction == "LR" else SIBLING_GAP_TB
    gap_layer = LAYER_GAP_LR if direction == "LR" else LAYER_GAP_TB

    # Compute primary-axis offsets for each layer and secondary-axis spans.
    layer_thickness: list[float] = []
    layer_spans: list[float] = []
    for layer_items in layers:
        if not layer_items:
            layer_thickness.append(0.0)
            layer_spans.append(0.0)
            continue
        if direction == "LR":
            thick = max(it.w for it in layer_items)
            span = sum(it.h for it in layer_items) + gap_sibling * max(0, len(layer_items) - 1)
        else:
            thick = max(it.h for it in layer_items)
            span = sum(it.w for it in layer_items) + gap_sibling * max(0, len(layer_items) - 1)
        layer_thickness.append(thick)
        layer_spans.append(span)

    max_span = max(layer_spans, default=0.0)
    layer_primary: list[float] = []
    cursor = PADDING
    for thick in layer_thickness:
        layer_primary.append(cursor)
        cursor += thick + gap_layer

    item_boxes: dict[str, tuple[float, float, float, float]] = {}
    layout_nodes: dict[str, LayoutNode] = {}

    for l_idx, layer_items in enumerate(layers):
        primary = layer_primary[l_idx]
        thick = layer_thickness[l_idx]
        sec_cursor = PADDING + (max_span - layer_spans[l_idx]) / 2.0
        real_order = 0
        for item in layer_items:
            if direction == "LR":
                x = primary + (thick - item.w) / 2.0
                y = sec_cursor
                sec_cursor += item.h + gap_sibling
            else:
                x = sec_cursor
                y = primary + (thick - item.h) / 2.0
                sec_cursor += item.w + gap_sibling
            item_boxes[item.key] = (x, y, item.w, item.h)
            if not item.is_virtual:
                layout_nodes[item.key] = LayoutNode(
                    id=item.key,
                    x=round(x, 2),
                    y=round(y, 2),
                    width=item.w,
                    height=item.h,
                    layer=l_idx,
                    order=real_order,
                )
                real_order += 1

    # Anchor distribution when multiple edges enter/leave the same node side.
    out_edges: dict[str, list[str]] = defaultdict(list)
    in_edges: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        out_edges[e.source].append(e.id)
        in_edges[e.target].append(e.id)

    edge_by_id = {e.id: e for e in graph.edges}
    for nid, eids in out_edges.items():
        eids.sort(key=lambda eid: pos_in_layer.get(edge_chains[eid][1], 0))
    for nid, eids in in_edges.items():
        eids.sort(key=lambda eid: pos_in_layer.get(edge_chains[eid][-2], 0))

    def _port(box: tuple[float, float, float, float], side: str, idx: int, count: int) -> tuple[float, float]:
        x, y, w, h = box
        frac = (idx + 1) / (count + 1)
        if side == "right":
            return (x + w, y + h * frac)
        if side == "left":
            return (x, y + h * frac)
        if side == "bottom":
            return (x + w * frac, y + h)
        return (x + w * frac, y)

    layout_edges: list[LayoutEdge] = []
    for edge in graph.edges:
        chain = edge_chains[edge.id]
        src_box = item_boxes[edge.source]
        dst_box = item_boxes[edge.target]
        o_list = out_edges[edge.source]
        i_list = in_edges[edge.target]
        o_idx = o_list.index(edge.id)
        i_idx = i_list.index(edge.id)

        if direction == "LR":
            p_start = _port(src_box, "right", o_idx, len(o_list))
            p_end = _port(dst_box, "left", i_idx, len(i_list))
        else:
            p_start = _port(src_box, "bottom", o_idx, len(o_list))
            p_end = _port(dst_box, "top", i_idx, len(i_list))

        if len(chain) == 2:
            if direction == "LR":
                dx = max(28.0, (p_end[0] - p_start[0]) * 0.48)
                c1 = (p_start[0] + dx, p_start[1])
                c2 = (p_end[0] - dx, p_end[1])
            else:
                dy = max(24.0, (p_end[1] - p_start[1]) * 0.48)
                c1 = (p_start[0], p_start[1] + dy)
                c2 = (p_end[0], p_end[1] - dy)
            pts = (
                (round(p_start[0], 2), round(p_start[1], 2)),
                (round(c1[0], 2), round(c1[1], 2)),
                (round(c2[0], 2), round(c2[1], 2)),
                (round(p_end[0], 2), round(p_end[1], 2)),
            )
            mid = _cubic_midpoint(p_start, c1, c2, p_end)
        else:
            mids: list[tuple[float, float]] = [p_start]
            for v_key in chain[1:-1]:
                vx, vy, vw, vh = item_boxes[v_key]
                mids.append((round(vx + vw / 2.0, 2), round(vy + vh / 2.0, 2)))
            mids.append(p_end)
            pts = tuple((round(px, 2), round(py, 2)) for px, py in mids)
            mid = mids[len(mids) // 2]

        # Slight deterministic offset for parallel edges sharing identical endpoints.
        sib_offset = (o_idx - (len(o_list) - 1) / 2.0) * 10.0 if len(o_list) > 1 and len(chain) > 2 else 0.0
        lpos = (
            round(mid[0], 2),
            round(mid[1] + sib_offset, 2) if direction == "LR" else round(mid[1], 2),
        )
        layout_edges.append(
            LayoutEdge(
                id=edge.id,
                source=edge.source,
                target=edge.target,
                points=pts,
                label_pos=lpos,
            )
        )

    max_x = max((n.x + n.width for n in layout_nodes.values()), default=240.0)
    max_y = max((n.y + n.height for n in layout_nodes.values()), default=120.0)
    for le in layout_edges:
        for px, py in le.points:
            if px > max_x:
                max_x = px
            if py > max_y:
                max_y = py

    total_w = round(max(320.0, max_x + PADDING), 2)
    total_h = round(max(180.0, max_y + PADDING), 2)

    return RouteLayout(
        direction=direction,
        width=total_w,
        height=total_h,
        nodes=layout_nodes,
        edges=tuple(layout_edges),
    )
