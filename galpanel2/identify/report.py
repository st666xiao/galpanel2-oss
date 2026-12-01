"""把流水线结果整理成 identify.json 和 review.md。"""
from __future__ import annotations

import json
import os

_CONCLUSION = {
    "match": "匹配",
    "no_match": "待查",
    "not_gal": "非 gal",
    "error": "出错",
}


def _confidence(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    return max(0.0, min(1.0, number))


def _link(ref) -> str:
    if not isinstance(ref, str) or ":" not in ref:
        return ""
    site, _, site_id = ref.partition(":")
    if site == "vndb":
        return f"https://vndb.org/{site_id}"
    if site == "dlsite":
        return f"https://www.dlsite.com/maniax/work/=/product_id/{site_id}.html"
    if site == "steam":
        return f"https://store.steampowered.com/app/{site_id}/"
    if site == "f95":
        return f"https://f95zone.to/threads/{site_id}/"
    return ""


def _cell(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ").replace("|", "/")
    return text.strip()


def _identified(result: dict) -> dict | None:
    status = result.get("status")
    title = result.get("title")
    if status == "match":
        return {
            "category": result.get("category") or "其他",
            "brand": result.get("brand") or "",
            "title": title or "",
            "ref": result.get("ref") or "",
        }
    if status == "no_match" and _confidence(result.get("confidence")) >= 0.5 and title:
        return {
            "category": result.get("category") or "其他",
            "brand": result.get("brand") or "",
            "title": title,
            "ref": "",
        }
    return None


def _decision_text(result: dict, identified: bool) -> str:
    status = result.get("status")
    if status == "same_as":
        into = result.get("merge_into")
        return f"同一部（并入 {into}）" if into is not None else "同一部"
    if status == "match":
        return "匹配"
    if status == "no_match":
        return "只认出名字" if identified else "待查"
    return _CONCLUSION.get(status, "待查")


def _sort_key(result: dict):
    status = result.get("status")
    if status == "error":
        group = 0
        subgroup = 0
    elif status == "not_gal":
        group = 0
        subgroup = 1
    else:
        group = 1
        subgroup = 0
    return (group, subgroup, _confidence(result.get("confidence")), str(result.get("key")))


def _build_merges(results: list[dict]) -> list[dict]:
    merge_by_pair: dict[tuple[int, int], tuple[int, dict]] = {}
    for result in results:
        status = result.get("status")
        raw_nums = result.get("merge_numbers") or ()
        nums: list[str] = []
        seen_nums: set[str] = set()
        for tok in raw_nums:
            if isinstance(tok, str) and tok and tok not in seen_nums:
                seen_nums.add(tok)
                nums.append(tok)

        if status == "same_as" and result.get("merge_into") is not None:
            try:
                from_id = int(result.get("key"))
                into_id = int(result.get("merge_into"))
            except (TypeError, ValueError):
                continue
            if from_id == into_id:
                continue
            pair = (min(from_id, into_id), max(from_id, into_id))
            entry = {
                "from": from_id,
                "into": into_id,
                "numbers": nums,
                "reason": str(result.get("reason") or ""),
            }
            prev = merge_by_pair.get(pair)
            if prev is None or prev[0] < 1:
                merge_by_pair[pair] = (1, entry)
        elif result.get("merge_hint") is not None:
            try:
                a = int(result.get("key"))
                b = int(result.get("merge_hint"))
            except (TypeError, ValueError):
                continue
            if a == b:
                continue
            into_id, from_id = (a, b) if a < b else (b, a)
            pair = (into_id, from_id)
            prev = merge_by_pair.get(pair)
            if prev is None:
                reason = f"编号 {', '.join(nums)} 相同" if nums else "编号相同"
                entry = {
                    "from": from_id,
                    "into": into_id,
                    "numbers": nums,
                    "reason": reason,
                }
                merge_by_pair[pair] = (0, entry)
            elif prev[0] == 0:
                existing_nums = prev[1]["numbers"]
                for tok in nums:
                    if tok not in existing_nums:
                        existing_nums.append(tok)
                if existing_nums:
                    prev[1]["reason"] = f"编号 {', '.join(existing_nums)} 相同"

    merges = [entry for _, entry in merge_by_pair.values()]
    merges.sort(key=lambda m: (m["into"], m["from"]))
    return merges


def _collect_titles(results: list[dict], hints: list[dict] | None) -> dict[int, str]:
    titles: dict[int, str] = {}
    if hints:
        for h in hints:
            if not isinstance(h, dict):
                continue
            try:
                kid = int(h.get("key"))
            except (TypeError, ValueError):
                kid = None
            if kid is not None and kid not in titles:
                t = h.get("work_title") or h.get("name") or ""
                if isinstance(t, str) and t.strip():
                    titles[kid] = t.strip()
            for sn in h.get("same_numbers") or ():
                if not isinstance(sn, dict):
                    continue
                try:
                    wid = int(sn.get("work_id"))
                except (TypeError, ValueError):
                    continue
                st = sn.get("title") or ""
                if isinstance(st, str) and st.strip():
                    titles[wid] = st.strip()

    for result in results:
        status = result.get("status")
        if status == "same_as" and result.get("merge_into") is not None:
            try:
                mid = int(result["merge_into"])
            except (TypeError, ValueError):
                continue
            t = result.get("title") or ""
            if isinstance(t, str) and t.strip():
                titles[mid] = t.strip()
        else:
            try:
                kid = int(result.get("key"))
            except (TypeError, ValueError):
                continue
            t = result.get("title") or ""
            if isinstance(t, str) and t.strip():
                titles[kid] = t.strip()
    return titles


def write_report(results: list[dict], work_dir: str, hints: list[dict] | None = None) -> dict:
    os.makedirs(work_dir, exist_ok=True)

    identified: dict[str, dict] = {}
    not_gal: list[str] = []
    todo: list[str] = []
    for result in results:
        key = str(result.get("key"))
        status = result.get("status")
        if status == "same_as":
            continue
        entry = _identified(result)
        if entry is not None:
            identified[key] = entry
        elif status == "not_gal":
            not_gal.append(key)
        else:
            todo.append(key)

    merges = _build_merges(results)
    titles = _collect_titles(results, hints)

    data = {
        "identified": identified,
        "not_gal": not_gal,
        "todo": todo,
        "merges": merges,
    }
    with open(os.path.join(work_dir, "identify.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)

    match_n = sum(1 for r in results if r.get("status") == "match")
    name_n = sum(1 for r in results
                 if r.get("status") == "no_match" and _identified(r) is not None)
    same_n = sum(1 for r in results if r.get("status") == "same_as")
    nongal_n = sum(1 for r in results if r.get("status") == "not_gal")
    error_n = sum(1 for r in results if r.get("status") == "error")
    todo_n = len(results) - match_n - name_n - same_n - nongal_n - error_n

    lines = [
        "# AI 识别复核",
        "",
        (f"共 {len(results)} 部：匹配 {match_n}、只认出名字 {name_n}、同一部 {same_n}、"
         f"非 gal {nongal_n}、待查 {todo_n}、出错 {error_n}"),
        "",
        "## 建议合并（编号相同）",
        "",
    ]
    if merges:
        lines.extend([
            "| 并入 | 被并入 | 编号 | 理由 |",
            "| --- | --- | --- | --- |",
        ])
        for m in merges:
            into_id = m["into"]
            into_title = titles.get(into_id) or ""
            into_cell = f"{into_id}《{into_title}》" if into_title else str(into_id)
            lines.append("| " + " | ".join([
                _cell(m["from"]),
                _cell(into_cell),
                _cell(", ".join(m["numbers"])),
                _cell(m["reason"]),
            ]) + " |")
    else:
        lines.append("无")

    lines.extend([
        "",
        "| key | 文件夹名 | 结论 | 标题 | 品牌 | 分类 | 资料页链接 | 把握 | 理由 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])

    for result in sorted(results, key=_sort_key):
        key = str(result.get("key"))
        entry = _identified(result)
        status = result.get("status")
        confidence = _confidence(result.get("confidence"))
        conclusion = _decision_text(result, entry is not None)
        link = _link(result.get("ref"))
        reason = result.get("reason") or result.get("error") or ""
        warn = confidence < 0.7 or bool(result.get("flags"))
        key_cell = f"⚠ {key}" if warn else key
        lines.append("| " + " | ".join([
            _cell(key_cell),
            _cell(result.get("name")),
            _cell(conclusion),
            _cell(result.get("title")),
            _cell(result.get("brand")),
            _cell(result.get("category")),
            _cell(link),
            _cell(f"{confidence:.2f}"),
            _cell(reason),
        ]) + " |")

    with open(os.path.join(work_dir, "review.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return data
