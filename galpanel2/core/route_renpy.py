"""Static Ren'Py (.rpy) script parser producing deterministic RouteGraph DAGs (stdlib only)."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re

from . import routes

_LABEL_RE = re.compile(r"^\s*label\s+([^\s:()]+)\s*(?:\([^)]*\))?\s*:")
_MENU_RE = re.compile(r"^\s*menu(?:\s+[A-Za-z0-9_]+)?\s*:")
_JUMP_EXPR_RE = re.compile(r"^\s*(jump|call)\s+expression(?:\s+|$)")
_JUMP_STATIC_RE = re.compile(r"^\s*(jump|call)\s+([^\s:#()]+)")
_RETURN_RE = re.compile(r"^\s*return(?:\s|$|#)")
_NON_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


@dataclass
class _MenuOption:
    text: str
    condition: str
    target: str | None
    line_index: int


@dataclass
class _MenuInfo:
    seq: int
    start_line: int
    end_line: int
    options: list[_MenuOption]


@dataclass
class _LabelBlock:
    name: str
    file_path: str
    global_name: str
    next_label_in_file: str | None
    lines: list[tuple[int, str]]  # (indent, stripped_comment_line)


def _strip_comment(line: str) -> str:
    """Remove Ren'Py `#` comments outside quoted strings."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#":
            return line[:idx]
    return line


def _measure_indent(line: str) -> tuple[int, str]:
    expanded = line.expandtabs(4)
    stripped = expanded.lstrip(" ")
    return len(expanded) - len(stripped), expanded


def _parse_menu_option_header(stripped_line: str) -> tuple[str, str] | None:
    """Parse `"text":` or `"text" if cond:` (supports single/double quotes and escapes)."""
    s = stripped_line.strip()
    if not s or s[0] not in ('"', "'"):
        return None
    quote = s[0]
    chars: list[str] = []
    escaped = False
    end_idx = -1
    for idx in range(1, len(s)):
        ch = s[idx]
        if escaped:
            chars.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == quote:
            end_idx = idx
            break
        chars.append(ch)
    if end_idx < 0:
        return None
    text = "".join(chars).strip()
    rest = s[end_idx + 1:].strip()
    if not rest.endswith(":"):
        return None
    before_colon = rest[:-1].strip()
    if not before_colon:
        return text, ""
    if before_colon == "if" or before_colon.startswith("if "):
        cond = before_colon[2:].strip()
        return text, cond
    return None


def _resolve_target(raw_target: str, current_global: str) -> str:
    target = raw_target.strip()
    if target.startswith(".") and current_global:
        return f"{current_global}{target}"
    return target


def _ending_type_from_label(name: str) -> str:
    low = name.casefold()
    for key in ("true", "good", "bad", "normal", "harem"):
        if key in low:
            return key
    return "other"


def _make_label_ids(label_names: list[str]) -> dict[str, str]:
    raw_bases: dict[str, str] = {}
    counts: dict[str, int] = {}
    for name in label_names:
        base = "lbl_" + _NON_ID_RE.sub("_", name.replace(".", "_"))
        raw_bases[name] = base
        counts[base] = counts.get(base, 0) + 1

    used: set[str] = set()
    result: dict[str, str] = {}
    for name in label_names:
        base = raw_bases[name]
        if len(base) <= 64 and counts[base] == 1 and base not in used:
            nid = base
        else:
            digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
            nid = f"{base[:55]}_{digest}"
            if nid in used:
                salt = 1
                while f"{base[:51]}_{digest}_{salt}" in used:
                    salt += 1
                nid = f"{base[:51]}_{digest}_{salt}"
        used.add(nid)
        result[name] = nid
    return result


def _make_menu_id(label_nid: str, menu_seq: int, used_ids: set[str]) -> str:
    stem = label_nid[4:] if label_nid.startswith("lbl_") else label_nid
    raw = f"menu_{stem}_{menu_seq}"
    if len(raw) <= 64 and raw not in used_ids:
        used_ids.add(raw)
        return raw
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    cand = f"{raw[:55]}_{digest}"
    if cand in used_ids:
        salt = 1
        while f"{raw[:51]}_{digest}_{salt}" in used_ids:
            salt += 1
        cand = f"{raw[:51]}_{digest}_{salt}"
    used_ids.add(cand)
    return cand


def parse_renpy_sources(files: dict[str, str]) -> tuple[routes.RouteGraph, list[str]]:
    """Parse Ren'Py `.rpy` source contents (path -> text) into a validated DAG."""
    if not isinstance(files, dict):
        raise routes.RouteError("files 必须是路径到文本内容的映射")

    notes: list[str] = []
    blocks: list[_LabelBlock] = []
    defined_labels: list[str] = []
    seen_labels: set[str] = set()

    for rel_path in sorted(files.keys()):
        text = files[rel_path] or ""
        norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
        current_global = ""
        file_blocks: list[_LabelBlock] = []
        current_block: _LabelBlock | None = None

        for raw_line in norm_text.splitlines():
            clean = _strip_comment(raw_line)
            if not clean.strip():
                continue
            indent, expanded = _measure_indent(clean)
            m = _LABEL_RE.match(expanded)
            if m:
                raw_name = m.group(1).strip()
                if raw_name.startswith("."):
                    resolved_name = f"{current_global}{raw_name}" if current_global else raw_name
                    block_global = current_global
                else:
                    resolved_name = raw_name
                    current_global = raw_name
                    block_global = raw_name
                current_block = _LabelBlock(
                    name=resolved_name,
                    file_path=rel_path,
                    global_name=block_global,
                    next_label_in_file=None,
                    lines=[],
                )
                file_blocks.append(current_block)
                if resolved_name not in seen_labels:
                    seen_labels.add(resolved_name)
                    defined_labels.append(resolved_name)
                continue
            if current_block is not None:
                current_block.lines.append((indent, expanded))

        for i in range(len(file_blocks) - 1):
            file_blocks[i].next_label_in_file = file_blocks[i + 1].name
        blocks.extend(file_blocks)

    if "start" not in seen_labels:
        raise routes.RouteError("没有找到 label start")

    label_ids = _make_label_ids(defined_labels)
    used_node_ids: set[str] = set(label_ids.values())

    menu_nodes: list[routes.RouteNode] = []
    raw_edges: list[tuple[str, str, str, str, str]] = []  # (src, dst, kind, label, cond)
    seen_auto_edges: set[tuple[str, str]] = set()
    dynamic_jumps = 0
    missing_targets: list[str] = []
    missing_seen: set[str] = set()
    dropped_options = 0

    def _add_auto(src: str, dst: str) -> None:
        key = (src, dst)
        if key not in seen_auto_edges:
            seen_auto_edges.add(key)
            raw_edges.append((src, dst, "auto", "", ""))

    def _record_missing(target: str) -> None:
        if target not in missing_seen:
            missing_seen.add(target)
            missing_targets.append(target)

    for block in blocks:
        src_nid = label_ids[block.name]
        lines = block.lines
        n_lines = len(lines)
        menus_in_block: list[_MenuInfo] = []
        line_in_menu = [False] * n_lines

        # First locate menus and parse their options.
        idx = 0
        menu_seq = 0
        while idx < n_lines:
            indent, text_line = lines[idx]
            if _MENU_RE.match(text_line):
                menu_indent = indent
                j = idx + 1
                while j < n_lines and lines[j][0] > menu_indent:
                    line_in_menu[j] = True
                    j += 1
                line_in_menu[idx] = True

                options: list[_MenuOption] = []
                k = idx + 1
                opt_indent: int | None = None
                while k < j:
                    l_indent, l_text = lines[k]
                    parsed_opt = _parse_menu_option_header(l_text)
                    if parsed_opt is not None and (opt_indent is None or l_indent <= opt_indent):
                        opt_indent = l_indent
                        opt_text, opt_cond = parsed_opt
                        opt_target: str | None = None
                        m_idx = k + 1
                        while m_idx < j and lines[m_idx][0] > opt_indent:
                            _, o_line = lines[m_idx]
                            if _JUMP_EXPR_RE.match(o_line):
                                dynamic_jumps += 1
                            else:
                                jm = _JUMP_STATIC_RE.match(o_line)
                                if jm and opt_target is None:
                                    opt_target = _resolve_target(jm.group(2), block.global_name)
                            m_idx += 1
                        options.append(_MenuOption(opt_text, opt_cond, opt_target, k))
                        k = m_idx
                        continue
                    k += 1

                menu_seq += 1
                menus_in_block.append(_MenuInfo(menu_seq, idx, j, options))
                idx = j
                continue
            idx += 1

        # Scan top-level (non-menu) lines in the block for jumps, calls, and returns.
        has_jump = False
        has_return = False
        static_jumps_with_pos: list[tuple[int, str]] = []  # (line_idx, resolved_target)
        first_menu_line = menus_in_block[0].start_line if menus_in_block else n_lines

        for l_idx, (_, l_text) in enumerate(lines):
            if line_in_menu[l_idx]:
                continue
            if _JUMP_EXPR_RE.match(l_text):
                dynamic_jumps += 1
                if l_text.lstrip().startswith("jump"):
                    has_jump = True
                continue
            jm = _JUMP_STATIC_RE.match(l_text)
            if jm:
                stmt, raw_tgt = jm.group(1), jm.group(2)
                resolved = _resolve_target(raw_tgt, block.global_name)
                if stmt == "jump":
                    has_jump = True
                    static_jumps_with_pos.append((l_idx, resolved))
                # Emit direct auto edges for calls, and for jumps occurring before a menu.
                if stmt == "call" or l_idx < first_menu_line:
                    if resolved in label_ids:
                        _add_auto(src_nid, label_ids[resolved])
                    else:
                        _record_missing(resolved)
                continue
            if _RETURN_RE.match(l_text):
                has_return = True

        # Emit menu nodes and their choice edges.
        has_active_menu = False
        for minfo in menus_in_block:
            if not minfo.options:
                continue
            has_active_menu = True
            menu_nid = _make_menu_id(src_nid, minfo.seq, used_node_ids)
            title = "选择：" + " / ".join(opt.text for opt in minfo.options[:3])
            if len(title) > 60:
                title = title[:60]
            menu_nodes.append(routes.RouteNode(id=menu_nid, kind="choice", title=title))
            _add_auto(src_nid, menu_nid)

            post_menu_jump = next(
                (tgt for pos, tgt in static_jumps_with_pos if pos >= minfo.end_line),
                None,
            )
            for opt in minfo.options:
                tgt = opt.target
                if tgt is None:
                    tgt = post_menu_jump if post_menu_jump is not None else block.next_label_in_file
                    if tgt is None:
                        dropped_options += 1
                        continue
                if tgt not in label_ids:
                    _record_missing(tgt)
                    continue
                raw_edges.append((menu_nid, label_ids[tgt], "choice", opt.text, opt.condition))

        # Rule 4: sequential fallthrough when the block has neither jump nor return
        # (labels that transfer control into a menu delegate fallthrough to non-jumping options).
        if not has_jump and not has_return and not has_active_menu and block.next_label_in_file:
            _add_auto(src_nid, label_ids[block.next_label_in_file])

    # Build initial node map (start + labels + menus) in deterministic order.
    all_node_ids_order: list[str] = [label_ids[name] for name in defined_labels] + [n.id for n in menu_nodes]
    node_title_map: dict[str, str] = {label_ids[name]: name for name in defined_labels}
    for mn in menu_nodes:
        node_title_map[mn.id] = mn.title
    menu_id_set = {mn.id for mn in menu_nodes}
    label_orig_by_id = {label_ids[name]: name for name in defined_labels}

    # Build adjacency in edge creation order and run iterative DFS from lbl_start.
    adj: dict[str, list[tuple[int, str]]] = {}
    for e_idx, (src, dst, _kind, _lbl, _cond) in enumerate(raw_edges):
        adj.setdefault(src, []).append((e_idx, dst))

    start_nid = label_ids["start"]
    state: dict[str, int] = {start_nid: 1}
    stack: list[tuple[str, int]] = [(start_nid, 0)]
    kept_edge_indices: set[int] = set()
    back_edges_removed = 0

    while stack:
        u, pos = stack[-1]
        out_list = adj.get(u, ())
        if pos < len(out_list):
            stack[-1] = (u, pos + 1)
            e_idx, v = out_list[pos]
            v_state = state.get(v, 0)
            if v_state == 1:
                back_edges_removed += 1
                continue
            kept_edge_indices.add(e_idx)
            if v_state == 0:
                state[v] = 1
                stack.append((v, 0))
        else:
            state[u] = 2
            stack.pop()

    reachable_ids = {nid for nid, st in state.items() if st == 2}
    kept_edges: list[tuple[str, str, str, str, str]] = [
        raw_edges[i] for i in sorted(kept_edge_indices)
        if raw_edges[i][0] in reachable_ids and raw_edges[i][1] in reachable_ids
    ]

    # Classify node kinds (Rule 7).
    has_out: set[str] = {src for src, *_ in kept_edges}
    node_kind: dict[str, str] = {}
    node_ending_type: dict[str, str | None] = {}
    alive_nodes_order: list[str] = [nid for nid in all_node_ids_order if nid in reachable_ids]
    for nid in alive_nodes_order:
        if nid in menu_id_set:
            node_kind[nid] = "choice"
            node_ending_type[nid] = None
        elif nid == start_nid:
            node_kind[nid] = "start"
            node_ending_type[nid] = None
        elif nid not in has_out:
            node_kind[nid] = "ending"
            node_ending_type[nid] = _ending_type_from_label(label_orig_by_id[nid])
        else:
            node_kind[nid] = "chapter"
            node_ending_type[nid] = None

    # Rule 8: Repeatedly collapse linear `chapter` nodes with 1 incoming `auto` and 1 outgoing `auto`.
    alive_set = set(alive_nodes_order)
    changed = True
    while changed:
        changed = False
        in_edges_map: dict[str, list[int]] = {}
        out_edges_map: dict[str, list[int]] = {}
        for idx_e, edge_tup in enumerate(kept_edges):
            in_edges_map.setdefault(edge_tup[1], []).append(idx_e)
            out_edges_map.setdefault(edge_tup[0], []).append(idx_e)

        for nid in alive_nodes_order:
            if nid not in alive_set or node_kind[nid] != "chapter":
                continue
            ins = in_edges_map.get(nid, ())
            outs = out_edges_map.get(nid, ())
            if len(ins) == 1 and len(outs) == 1:
                in_idx = ins[0]
                out_idx = outs[0]
                in_edge = kept_edges[in_idx]
                out_edge = kept_edges[out_idx]
                if in_edge[2] == "auto" and out_edge[2] == "auto":
                    new_src = in_edge[0]
                    new_dst = out_edge[1]
                    alive_set.remove(nid)
                    new_edges: list[tuple[str, str, str, str, str]] = []
                    already_auto = any(
                        i not in (in_idx, out_idx)
                        and e[0] == new_src
                        and e[1] == new_dst
                        and e[2] == "auto"
                        for i, e in enumerate(kept_edges)
                    )
                    for i, e in enumerate(kept_edges):
                        if i == in_idx:
                            if new_src != new_dst and not already_auto:
                                new_edges.append((new_src, new_dst, "auto", "", ""))
                        elif i == out_idx:
                            continue
                        else:
                            new_edges.append(e)
                    kept_edges = new_edges
                    changed = True
                    break

    final_node_ids = [nid for nid in alive_nodes_order if nid in alive_set]
    if len(final_node_ids) > routes.MAX_NODES:
        raise routes.RouteError(
            f"脚本分支太多（{len(final_node_ids)} 个节点），超过 {routes.MAX_NODES}，无法生成路线图"
        )
    if len(kept_edges) > routes.MAX_EDGES:
        raise routes.RouteError(
            f"脚本连线太多（{len(kept_edges)} 条），超过 {routes.MAX_EDGES}，无法生成路线图"
        )

    final_nodes = tuple(
        routes.RouteNode(
            id=nid,
            kind=node_kind[nid],
            title=node_title_map[nid],
            ending_type=node_ending_type[nid],
        )
        for nid in final_node_ids
    )
    final_edges = tuple(
        routes.RouteEdge(
            id=f"e{i}",
            source=src,
            target=dst,
            label=lbl,
            condition=cond,
            kind=kind,
        )
        for i, (src, dst, kind, lbl, cond) in enumerate(kept_edges, 1)
    )

    if dynamic_jumps > 0:
        notes.append(f"有 {dynamic_jumps} 处动态跳转没法解析")
    if back_edges_removed > 0:
        notes.append(f"去掉了 {back_edges_removed} 条回跳边")
    if missing_targets:
        shown = "、".join(missing_targets[:5])
        extra = f" 等 {len(missing_targets)} 个" if len(missing_targets) > 5 else ""
        notes.append(f"丢弃了不存在的跳转目标：{shown}{extra}")
    if dropped_options > 0:
        notes.append(f"丢弃了 {dropped_options} 个没有跳转目标的菜单选项")

    graph = routes.RouteGraph(
        schema_version=routes.ROUTE_SCHEMA_VERSION,
        recommended_order=(),
        recommended_order_note="",
        routes=(),
        nodes=final_nodes,
        edges=final_edges,
        warnings=tuple(notes),
    )
    validated = routes.validate_route_graph(graph)
    return validated, notes


def list_renpy_files(game_dir: str) -> tuple[list[Path], bool]:
    """Return sorted `.rpy` paths under `game_dir` (skipping `tl`/`renpy`) and whether `.rpyc`/`.rpa` exist."""
    root = Path(game_dir)
    if not root.is_dir():
        raise routes.RouteError(f"找不到 Ren'Py 脚本目录：{game_dir}")

    rpy_paths: list[Path] = []
    has_compiled = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in ("tl", "renpy"))
        for fname in sorted(filenames):
            low = fname.lower()
            if low.endswith(".rpy"):
                rpy_paths.append(Path(dirpath) / fname)
            elif low.endswith((".rpyc", ".rpa")):
                has_compiled = True
    rpy_paths.sort(key=lambda p: p.relative_to(root).as_posix())
    return rpy_paths, has_compiled


def parse_renpy_dir(
    game_dir: str,
    *,
    max_files: int = 400,
    max_bytes: int = 20_000_000,
) -> tuple[routes.RouteGraph, list[str]]:
    """Read `.rpy` scripts recursively under `game_dir` and parse them into a RouteGraph."""
    root = Path(game_dir)
    rpy_paths, has_compiled = list_renpy_files(game_dir)
    if not rpy_paths:
        if has_compiled:
            raise routes.RouteError("只找到编译后的 .rpyc/.rpa，无法静态解析")
        raise routes.RouteError("没有找到 .rpy 脚本")

    if len(rpy_paths) > max_files:
        raise routes.RouteError(f".rpy 脚本文件数（{len(rpy_paths)}）超过上限 {max_files}")

    total_bytes = 0
    files: dict[str, str] = {}
    for path in rpy_paths:
        raw = path.read_bytes()
        total_bytes += len(raw)
        if total_bytes > max_bytes:
            raise routes.RouteError(f".rpy 脚本总大小超过上限 {max_bytes} 字节")
        rel = path.relative_to(root).as_posix()
        files[rel] = raw.decode("utf-8-sig", errors="replace")

    return parse_renpy_sources(files)
