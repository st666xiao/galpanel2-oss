"""Self-contained offline HTML/SVG renderer for interactive story route graphs."""
from __future__ import annotations

from dataclasses import asdict
import json

from .route_layout import compute_layout
from .routes import WorkRoute, graph_to_dict

HTML_INLINE_MAX_BYTES = 1_500_000


def html_load_mode(html: str) -> str:
    """Return 'inline' when UTF-8 size <= 1,500,000 bytes, otherwise 'file'."""
    return "inline" if len((html or "").encode("utf-8")) <= HTML_INLINE_MAX_BYTES else "file"

_ALLOWED_ROLES = (
    "paper",
    "card",
    "wall",
    "ink",
    "sub",
    "faint",
    "line",
    "beni",
    "sakura",
    "usube",
    "kin",
    "wakaba",
    "yamabuki",
    "status_want",
    "ai",
    "on_accent",
)


def _safe_json(obj: object) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return raw.replace("</", "<\\/").replace("<!--", "<\\u0021--")


def build_route_html(
    route: WorkRoute,
    theme_roles: dict[str, str],
    *,
    direction: str = "LR",
    interactive_wheel: bool = False,
) -> str:
    """Build an offline self-contained HTML page rendering the route DAG as SVG."""
    layout = compute_layout(route.graph, direction=direction)
    roles = {k: str(theme_roles[k]) for k in _ALLOWED_ROLES if k in theme_roles and isinstance(theme_roles[k], str)}

    payload = {
        "graph": graph_to_dict(route.graph),
        "layout": {
            "direction": layout.direction,
            "width": layout.width,
            "height": layout.height,
            "nodes": {nid: asdict(ln) for nid, ln in layout.nodes.items()},
            "edges": [asdict(le) for le in layout.edges],
        },
        "progress": sorted(route.progress),
        "spoilerMode": route.spoiler_mode,
        "themeRoles": roles,
        "interactiveWheel": bool(interactive_wheel),
    }

    data_json = _safe_json(payload)
    return _HTML_TEMPLATE.replace("__GP2_DATA_JSON__", data_json)


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';">
<title>Route Graph</title>
<style>
:root {
  --paper: #131214;
  --card: #1D1C20;
  --wall: #0E0D0F;
  --ink: #F2EFEA;
  --sub: #A8A39D;
  --faint: #7A7570;
  --line: #302E35;
  --beni: #F2B35E;
  --sakura: #B98440;
  --usube: #33291A;
  --kin: #C9B27A;
  --wakaba: #6AA37A;
  --yamabuki: #E6A93A;
  --status_want: #7EB6FF;
  --ai: #2C3E66;
  --on_accent: #14110B;
}
* { box-sizing: border-box; user-select: none; }
html, body {
  margin: 0;
  padding: 0;
  width: 100%;
  height: 100%;
  overflow: hidden;
  background: var(--wall);
  color: var(--ink);
  font-family: "Resource Han Rounded CN", "Microsoft YaHei UI", "PingFang SC", sans-serif;
}
#viewport {
  position: relative;
  width: 100%;
  height: 100%;
  overflow: hidden;
  cursor: grab;
  background: radial-gradient(circle at 20% 15%, var(--paper) 0%, var(--wall) 85%);
}
#viewport.dragging { cursor: grabbing; }
svg#canvas {
  width: 100%;
  height: 100%;
  display: block;
}
.hud {
  position: absolute;
  top: 10px;
  right: 10px;
  display: flex;
  gap: 6px;
  z-index: 10;
}
.hud button {
  appearance: none;
  border: 1px solid var(--line);
  background: var(--card);
  color: var(--ink);
  border-radius: 7px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  opacity: 0.92;
}
.hud button:hover {
  border-color: var(--beni);
  color: var(--beni);
}
.legend {
  position: absolute;
  left: 10px;
  bottom: 10px;
  display: flex;
  gap: 10px;
  font-size: 11px;
  color: var(--sub);
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 4px 10px;
  opacity: 0.9;
  pointer-events: none;
}
.legend-item { display: inline-flex; align-items: center; gap: 4px; }
.legend-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
.edge-group { transition: opacity 150ms ease; }
.node-group { cursor: pointer; transition: opacity 150ms ease; }
.dimmed { opacity: 0.2; }
.node-check { cursor: pointer; }
.node-lock { cursor: pointer; }
</style>
</head>
<body>
<div id="viewport">
  <svg id="canvas" xmlns="http://www.w3.org/2000/svg">
    <defs>
      <marker id="arrow-normal" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
        <path d="M 1 1.5 L 9 5 L 1 8.5 z" fill="var(--faint)"/>
      </marker>
      <marker id="arrow-active" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
        <path d="M 1 1.5 L 9 5 L 1 8.5 z" fill="var(--beni)"/>
      </marker>
      <marker id="arrow-save" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
        <path d="M 1 1.5 L 9 5 L 1 8.5 z" fill="var(--yamabuki)"/>
      </marker>
    </defs>
    <g id="stage"></g>
  </svg>
  <div class="hud">
    <button type="button" id="btn-fit" title="适应画布">适应</button>
    <button type="button" id="btn-zoom-in" title="放大">+</button>
    <button type="button" id="btn-zoom-out" title="缩小">−</button>
    <button type="button" id="btn-clear" title="清除高亮">重置</button>
  </div>
  <div class="legend" id="legend"></div>
</div>
<script type="application/json" id="gp2-data">__GP2_DATA_JSON__</script>
<script>
(function () {
  "use strict";
  const SVG_NS = "http://www.w3.org/2000/svg";
  const RAW = JSON.parse(document.getElementById("gp2-data").textContent);

  const STATE = {
    graph: RAW.graph,
    layout: RAW.layout,
    progress: new Set(RAW.progress || []),
    spoilerMode: RAW.spoilerMode || "hide",
    themeRoles: RAW.themeRoles || {},
    interactiveWheel: Boolean(RAW.interactiveWheel),
    selectedId: null,
    highlightAncestors: false,
    highlightRouteId: null,
    revealed: new Set(),
    tx: 0,
    ty: 0,
    scale: 1
  };

  const KIND_LABELS = {
    start: "开端",
    chapter: "章节",
    choice: "选项",
    save: "存档",
    route: "路线",
    ending: "结局"
  };

  const ENDING_LABELS = {
    true: "TRUE END",
    good: "GOOD END",
    normal: "NORMAL",
    bad: "BAD END",
    harem: "HAREM",
    other: "END"
  };

  const viewport = document.getElementById("viewport");
  const svg = document.getElementById("canvas");
  const stage = document.getElementById("stage");
  const legend = document.getElementById("legend");

  function emit(type, payload) {
    try {
      console.log("__GP2_ROUTE__" + JSON.stringify(Object.assign({ type: type }, payload || {})));
    } catch (_err) {}
  }

  function role(name, fallback) {
    return STATE.themeRoles[name] || fallback || "#A8A39D";
  }

  function applyThemeCss() {
    const root = document.documentElement.style;
    Object.keys(STATE.themeRoles).forEach(function (k) {
      root.setProperty("--" + k, STATE.themeRoles[k]);
    });
  }

  function routeMap() {
    const map = Object.create(null);
    (STATE.graph.routes || []).forEach(function (r) { map[r.id] = r; });
    return map;
  }

  function nodeMap() {
    const map = Object.create(null);
    (STATE.graph.nodes || []).forEach(function (n) { map[n.id] = n; });
    return map;
  }

  function isNodeMasked(node, rMap) {
    if (!node || STATE.spoilerMode !== "hide") return false;
    if (STATE.revealed.has(node.id)) return false;
    const r = node.route_id ? rMap[node.route_id] : null;
    return Boolean(node.spoiler || (r && r.is_spoiler));
  }

  function isEdgeMasked(edge, nMap, rMap) {
    if (!edge || STATE.spoilerMode !== "hide") return false;
    const tgt = nMap[edge.target];
    if (tgt && STATE.revealed.has(tgt.id)) return false;
    if (edge.spoiler) return true;
    return tgt ? isNodeMasked(tgt, rMap) : false;
  }

  function truncate(text, maxChars) {
    const s = String(text || "");
    return s.length > maxChars ? s.slice(0, maxChars - 1) + "…" : s;
  }

  function computeAncestors(targetId) {
    const nodes = new Set();
    const edges = new Set();
    if (!targetId) return { nodes: nodes, edges: edges };
    const incoming = Object.create(null);
    (STATE.graph.edges || []).forEach(function (e) {
      if (!incoming[e.target]) incoming[e.target] = [];
      incoming[e.target].push(e);
    });
    nodes.add(targetId);
    const queue = [targetId];
    while (queue.length > 0) {
      const cur = queue.shift();
      const list = incoming[cur] || [];
      for (let i = 0; i < list.length; i++) {
        const edge = list[i];
        edges.add(edge.id);
        if (!nodes.has(edge.source)) {
          nodes.add(edge.source);
          queue.push(edge.source);
        }
      }
    }
    return { nodes: nodes, edges: edges };
  }

  function svgEl(tag, attrs) {
    const el = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (attrs[k] !== null && attrs[k] !== undefined) {
          el.setAttribute(k, String(attrs[k]));
        }
      });
    }
    return el;
  }

  function buildEdgePath(points) {
    if (!points || points.length < 2) return "";
    if (points.length === 4) {
      return "M " + points[0][0] + " " + points[0][1] +
        " C " + points[1][0] + " " + points[1][1] + ", " +
        points[2][0] + " " + points[2][1] + ", " +
        points[3][0] + " " + points[3][1];
    }
    let d = "M " + points[0][0] + " " + points[0][1];
    for (let i = 1; i < points.length - 1; i++) {
      const xc = (points[i][0] + points[i + 1][0]) / 2;
      const yc = (points[i][1] + points[i + 1][1]) / 2;
      d += " Q " + points[i][0] + " " + points[i][1] + ", " + xc + " " + yc;
    }
    const last = points[points.length - 1];
    d += " L " + last[0] + " " + last[1];
    return d;
  }

  function updateTransform() {
    stage.setAttribute("transform", "translate(" + STATE.tx + "," + STATE.ty + ") scale(" + STATE.scale + ")");
  }

  function fitView() {
    const rect = viewport.getBoundingClientRect();
    const vw = Math.max(200, rect.width || 600);
    const vh = Math.max(150, rect.height || 380);
    const gw = Math.max(100, STATE.layout.width || 600);
    const gh = Math.max(100, STATE.layout.height || 300);
    const pad = 16;
    const scale = Math.min((vw - pad * 2) / gw, (vh - pad * 2) / gh, 1.2);
    STATE.scale = Math.max(0.25, scale);
    STATE.tx = (vw - gw * STATE.scale) / 2;
    STATE.ty = (vh - gh * STATE.scale) / 2;
    updateTransform();
  }

  function renderLegend() {
    while (legend.firstChild) legend.removeChild(legend.firstChild);
    const items = [
      ["存档点", role("yamabuki", "#E6A93A")],
      ["真结局", role("kin", "#C9B27A")],
      ["好结局", role("wakaba", "#6AA37A")],
      ["坏结局", role("faint", "#7A7570")]
    ];
    items.forEach(function (pair) {
      const span = document.createElement("span");
      span.className = "legend-item";
      const dot = document.createElement("span");
      dot.className = "legend-dot";
      dot.style.background = pair[1];
      const lbl = document.createElement("span");
      lbl.textContent = pair[0];
      span.appendChild(dot);
      span.appendChild(lbl);
      legend.appendChild(span);
    });
  }

  function render() {
    applyThemeCss();
    renderLegend();
    while (stage.firstChild) stage.removeChild(stage.firstChild);

    const rMap = routeMap();
    const nMap = nodeMap();
    const edgeDataMap = Object.create(null);
    (STATE.graph.edges || []).forEach(function (e) { edgeDataMap[e.id] = e; });

    let active = null;
    if (STATE.highlightAncestors && STATE.selectedId) {
      active = computeAncestors(STATE.selectedId);
    }

    let routeHighlightNodes = null;
    if (STATE.highlightRouteId) {
      routeHighlightNodes = new Set();
      (STATE.graph.nodes || []).forEach(function (n) {
        if (n.route_id === STATE.highlightRouteId) routeHighlightNodes.add(n.id);
      });
    }

    const edgesLayer = svgEl("g", { id: "edges-layer" });
    const nodesLayer = svgEl("g", { id: "nodes-layer" });

    (STATE.layout.edges || []).forEach(function (le) {
      const e = edgeDataMap[le.id];
      if (!e) return;
      const g = svgEl("g", { class: "edge-group", "data-edge-id": e.id });
      const isHighlighted = active ? active.edges.has(e.id) :
        (routeHighlightNodes ? (routeHighlightNodes.has(e.source) && routeHighlightNodes.has(e.target)) : false);
      const isDimmed = (active && !active.edges.has(e.id)) ||
        (!active && routeHighlightNodes && !(routeHighlightNodes.has(e.source) && routeHighlightNodes.has(e.target)));
      if (isDimmed) g.classList.add("dimmed");

      let stroke = role("faint", "#7A7570");
      let marker = "url(#arrow-normal)";
      let dash = null;
      if (e.kind === "load_save") {
        stroke = role("yamabuki", "#E6A93A");
        marker = "url(#arrow-save)";
        dash = "6 4";
      } else if (e.kind === "unlock") {
        stroke = role("sakura", "#B98440");
        dash = "3 3";
      }
      if (isHighlighted) {
        stroke = role("beni", "#F2B35E");
        marker = "url(#arrow-active)";
      }

      const path = svgEl("path", {
        d: buildEdgePath(le.points),
        fill: "none",
        stroke: stroke,
        "stroke-width": isHighlighted ? 2.4 : 1.6,
        "stroke-dasharray": dash,
        "marker-end": marker
      });
      g.appendChild(path);

      const masked = isEdgeMasked(e, nMap, rMap);
      const rawLabel = masked ? "剧透分支" : (e.label || (e.kind === "load_save" ? "读档" : ""));
      if (rawLabel) {
        const textVal = truncate(rawLabel, 14);
        const w = Math.min(132, Math.max(36, textVal.length * 10 + 14));
        const h = 20;
        const lx = le.label_pos[0] - w / 2;
        const ly = le.label_pos[1] - h / 2;
        const pill = svgEl("rect", {
          x: lx,
          y: ly,
          width: w,
          height: h,
          rx: 6,
          fill: role("card", "#1D1C20"),
          stroke: isHighlighted ? role("beni", "#F2B35E") : role("line", "#302E35"),
          "stroke-width": 1
        });
        const txt = svgEl("text", {
          x: le.label_pos[0],
          y: le.label_pos[1] + 4,
          "text-anchor": "middle",
          "font-size": 10.5,
          fill: masked ? role("faint", "#7A7570") : (isHighlighted ? role("beni", "#F2B35E") : role("sub", "#A8A39D"))
        });
        txt.textContent = textVal;
        g.appendChild(pill);
        g.appendChild(txt);
      }
      edgesLayer.appendChild(g);
    });

    (STATE.graph.nodes || []).forEach(function (n) {
      const ln = STATE.layout.nodes[n.id];
      if (!ln) return;
      const r = n.route_id ? rMap[n.route_id] : null;
      const masked = isNodeMasked(n, rMap);
      const done = STATE.progress.has(n.id);
      const selected = STATE.selectedId === n.id;

      const isDimmed = (active && !active.nodes.has(n.id)) ||
        (!active && routeHighlightNodes && !routeHighlightNodes.has(n.id));

      const g = svgEl("g", {
        class: "node-group" + (isDimmed ? " dimmed" : ""),
        "data-node-id": n.id,
        transform: "translate(" + ln.x + "," + ln.y + ")"
      });

      let accent = r ? role(r.color_token, role("sub")) : role("sub", "#A8A39D");
      if (n.kind === "save") accent = role("yamabuki", "#E6A93A");
      if (n.kind === "ending") {
        if (n.ending_type === "true") accent = role("kin", "#C9B27A");
        else if (n.ending_type === "good") accent = role("wakaba", "#6AA37A");
        else if (n.ending_type === "normal") accent = role("status_want", "#7EB6FF");
        else if (n.ending_type === "harem") accent = role("sakura", "#B98440");
        else accent = role("faint", "#7A7570");
      }

      const border = selected ? role("beni", "#F2B35E") : (done ? role("wakaba", "#6AA37A") : role("line", "#302E35"));
      const card = svgEl("rect", {
        x: 0,
        y: 0,
        width: ln.width,
        height: ln.height,
        rx: 10,
        fill: role("card", "#1D1C20"),
        stroke: border,
        "stroke-width": selected ? 2.4 : (done ? 1.8 : 1.2),
        "stroke-dasharray": masked ? "5 3" : null
      });
      g.appendChild(card);

      // Left accent stripe
      const stripe = svgEl("rect", {
        x: 0,
        y: 8,
        width: 4,
        height: Math.max(12, ln.height - 16),
        rx: 2,
        fill: masked ? role("faint", "#7A7570") : accent
      });
      g.appendChild(stripe);

      // Kind / ending pill
      let badgeText = KIND_LABELS[n.kind] || n.kind;
      if (n.kind === "ending" && n.ending_type) {
        badgeText = masked ? "隐藏结局" : (ENDING_LABELS[n.ending_type] || "END");
      } else if (n.kind === "save" && n.save_slot) {
        badgeText = truncate(n.save_slot, 12);
      }
      const badgeW = Math.min(ln.width - 42, Math.max(38, badgeText.length * 8.5 + 14));
      const badge = svgEl("rect", {
        x: 12,
        y: 8,
        width: badgeW,
        height: 17,
        rx: 8,
        fill: masked ? role("wall", "#0E0D0F") : accent,
        opacity: masked ? 0.9 : 0.22
      });
      g.appendChild(badge);
      const badgeLbl = svgEl("text", {
        x: 12 + badgeW / 2,
        y: 20,
        "text-anchor": "middle",
        "font-size": 10,
        "font-weight": "bold",
        fill: masked ? role("sub", "#A8A39D") : accent
      });
      badgeLbl.textContent = badgeText;
      g.appendChild(badgeLbl);

      // Route name tag next to badge when visible
      if (!masked && r && r.name && n.kind !== "route") {
        const routeTxt = svgEl("text", {
          x: 18 + badgeW,
          y: 20,
          "font-size": 10,
          fill: role("faint", "#7A7570")
        });
        routeTxt.textContent = truncate(r.name, 9);
        g.appendChild(routeTxt);
      }

      // Main title
      const displayTitle = masked
        ? (n.spoiler_title || (n.kind === "ending" ? "隐藏结局（点击揭开）" : "剧透已隐藏 · 点击揭开"))
        : n.title;
      const titleEl = svgEl("text", {
        x: 12,
        y: 43,
        "font-size": 12.5,
        "font-weight": "600",
        fill: masked ? role("sub", "#A8A39D") : role("ink", "#F2EFEA")
      });
      titleEl.textContent = truncate(displayTitle, 14);
      g.appendChild(titleEl);

      // Optional subtitle / condition hint
      if (!masked && n.note && ln.height >= 64) {
        const subEl = svgEl("text", {
          x: 12,
          y: 57,
          "font-size": 10,
          fill: role("faint", "#7A7570")
        });
        subEl.textContent = truncate(n.note, 18);
        g.appendChild(subEl);
      } else if (masked) {
        const lockBtn = svgEl("g", { class: "node-lock" });
        const lockEl = svgEl("text", {
          x: ln.width - 32,
          y: 20,
          "font-size": 11,
          fill: role("beni", "#F2B35E")
        });
        lockEl.textContent = "揭开";
        lockBtn.appendChild(lockEl);
        lockBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (moved) return;
          STATE.revealed.add(n.id);
          STATE.selectedId = n.id;
          STATE.highlightAncestors = true;
          render();
          emit("reveal_node", { nodeId: n.id });
          emit("select", { nodeId: n.id });
        });
        g.appendChild(lockBtn);
      }

      // Completion checkbox on top-right
      const chkG = svgEl("g", {
        class: "node-check",
        transform: "translate(" + (ln.width - 24) + ", 8)"
      });
      const chkCircle = svgEl("circle", {
        cx: 8,
        cy: 8,
        r: 8,
        fill: done ? role("wakaba", "#6AA37A") : role("wall", "#0E0D0F"),
        stroke: done ? role("wakaba", "#6AA37A") : role("line", "#302E35"),
        "stroke-width": 1.3
      });
      chkG.appendChild(chkCircle);
      if (done) {
        const chkMark = svgEl("path", {
          d: "M 4.5 8 L 7 10.5 L 11.5 5.5",
          fill: "none",
          stroke: "#FFFFFF",
          "stroke-width": 1.8,
          "stroke-linecap": "round",
          "stroke-linejoin": "round"
        });
        chkG.appendChild(chkMark);
      }
      chkG.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (moved) return;
        if (STATE.progress.has(n.id)) STATE.progress.delete(n.id);
        else STATE.progress.add(n.id);
        render();
        emit("toggle_progress", { nodeId: n.id, done: STATE.progress.has(n.id) });
      });
      g.appendChild(chkG);

      g.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (moved) return;
        STATE.selectedId = n.id;
        STATE.highlightAncestors = true;
        render();
        emit("select", { nodeId: n.id });
      });

      nodesLayer.appendChild(g);
    });

    stage.appendChild(edgesLayer);
    stage.appendChild(nodesLayer);
    updateTransform();
  }

  // Pan & Zoom interactions
  let dragging = false;
  let moved = false;
  let startX = 0;
  let startY = 0;
  let originX = 0;
  let originY = 0;

  viewport.addEventListener("mousedown", function (ev) {
    if (ev.button !== 0) return;
    if (ev.target.closest && ev.target.closest(".hud")) return;
    dragging = true;
    moved = false;
    startX = ev.clientX;
    startY = ev.clientY;
    originX = STATE.tx;
    originY = STATE.ty;
    viewport.classList.add("dragging");
  });

  window.addEventListener("mousemove", function (ev) {
    if (!dragging) return;
    const dx = ev.clientX - startX;
    const dy = ev.clientY - startY;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) moved = true;
    STATE.tx = originX + dx;
    STATE.ty = originY + dy;
    updateTransform();
  });

  window.addEventListener("mouseup", function () {
    if (!dragging) return;
    dragging = false;
    viewport.classList.remove("dragging");
  });

  svg.addEventListener("click", function () {
    if (moved) return;
    if (STATE.selectedId !== null || STATE.highlightAncestors || STATE.highlightRouteId) {
      STATE.selectedId = null;
      STATE.highlightAncestors = false;
      STATE.highlightRouteId = null;
      render();
      emit("select", { nodeId: null });
    }
  });

  function zoomAt(factor, clientX, clientY) {
    const rect = viewport.getBoundingClientRect();
    const cx = (clientX !== undefined ? clientX - rect.left : rect.width / 2);
    const cy = (clientY !== undefined ? clientY - rect.top : rect.height / 2);
    const next = Math.min(2.4, Math.max(0.25, STATE.scale * factor));
    const ratio = next / STATE.scale;
    STATE.tx = cx - (cx - STATE.tx) * ratio;
    STATE.ty = cy - (cy - STATE.ty) * ratio;
    STATE.scale = next;
    updateTransform();
  }

  viewport.addEventListener("wheel", function (ev) {
    if (!STATE.interactiveWheel && !(ev.ctrlKey || ev.metaKey)) {
      return;
    }
    ev.preventDefault();
    const factor = ev.deltaY < 0 ? 1.12 : 0.89;
    zoomAt(factor, ev.clientX, ev.clientY);
  }, { passive: false });

  document.getElementById("btn-fit").addEventListener("click", function () { fitView(); });
  document.getElementById("btn-zoom-in").addEventListener("click", function () { zoomAt(1.2); });
  document.getElementById("btn-zoom-out").addEventListener("click", function () { zoomAt(0.83); });
  document.getElementById("btn-clear").addEventListener("click", function () {
    STATE.highlightAncestors = false;
    STATE.highlightRouteId = null;
    render();
    emit("clear_highlight", {});
  });

  window.GP2Route = {
    setState: function (patch) {
      if (!patch || typeof patch !== "object") return;
      if (Array.isArray(patch.progress)) STATE.progress = new Set(patch.progress);
      if (typeof patch.spoilerMode === "string") STATE.spoilerMode = patch.spoilerMode;
      if (patch.themeRoles && typeof patch.themeRoles === "object") STATE.themeRoles = patch.themeRoles;
      if ("selectedId" in patch) STATE.selectedId = patch.selectedId;
      if (typeof patch.highlightAncestors === "boolean") STATE.highlightAncestors = patch.highlightAncestors;
      if ("highlightRouteId" in patch) STATE.highlightRouteId = patch.highlightRouteId;
      if (typeof patch.revealNode === "string") STATE.revealed.add(patch.revealNode);
      if (Array.isArray(patch.revealed)) STATE.revealed = new Set(patch.revealed);
      render();
    },
    fit: function () { fitView(); },
    zoomBy: function (factor) { zoomAt(factor || 1.15); }
  };

  render();
  fitView();
})();
</script>
</body>
</html>
"""
