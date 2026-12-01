"""T2/T3 编号提取、库内编号索引、流水线 same_as / merge_hint、提示词与报告单元测试。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from galpanel2.identify import ai, hints, pipeline, prompts, report

ROOT = Path(__file__).resolve().parents[1]


def _write(path: Path, data, enc: str = "utf-8") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_bytes(data.encode(enc))
    return path


@pytest.mark.parametrize(
    "text,want",
    [
        ("[240830][1200001][サンプルソフト] x DL版 (files).rar", ["num:1200001"]),
        ("1200001", ["num:1200001"]),
        ("1200001_chs", ["num:1200001"]),
        ("12000011 v1200001 D1200001", []),
        ("RJ01000001 rj01000001 VJ01000002 RE123456 bj000001", [
            "dlsite:RJ01000001", "dlsite:VJ01000002", "dlsite:RE123456", "dlsite:BJ000001",
        ]),
        ("xRJ123456", []),
        ("d_123456 and D_654321", ["fanza:d_123456", "fanza:d_654321"]),
        ("NEXT_0343 next_0343", ["id:next_0343"]),
        ("ver_1012 data_001 Part_002 cg_0123 sound_999 log_100", []),
        ("[240531] B1000 D755-1", []),
        ("abc_12 ab_123", ["id:ab_123"]),
        ("d_123456 NEXT_0343 RJ123456 1200001", [
            "fanza:d_123456", "id:next_0343", "dlsite:RJ123456", "num:1200001",
        ]),
        ("", []),
        (None, []),
    ],
)
def test_extract_numbers_table(text, want):
    assert hints.extract_numbers(text) == want


def test_numbers_for_path_and_collect_folder(tmp_path):
    root = tmp_path / "9999999" / "GameD" / "paradox" / "1200001"
    _write(root / "DA1" / "DA1.exe", b"MZ")
    _write(root / "DA1" / "d_555555.txt", "x")        # 深度 1：应看到
    _write(root / "DA1" / "sub" / "RJ01111111.txt", "x")  # 深度 2：不看
    _write(root / "next_0343.txt", "x")

    got = hints.numbers_for_path(str(root))
    assert got == ["num:1200001", "id:next_0343", "fanza:d_555555"]
    assert "num:9999999" not in got  # 第 3 级父目录不看
    assert "dlsite:RJ01111111" not in got  # 深度 2 不看

    f = _write(tmp_path / "[1200002]" / "d_777777.rar", b"x")
    assert hints.numbers_for_path(str(f)) == ["fanza:d_777777", "num:1200002"]

    cf = hints.collect_folder("k", str(root))
    assert cf["numbers"] == got
    assert cf["same_numbers"] == []


def _make_library(base: Path):
    db = base / "lib.galdb"
    games = base / "games"
    rar = _write(games / "日系" / "虚构甲" / "[240830][1200001][サンプルソフト] x.rar", b"r")
    d87 = _write(games / "日系" / "虚构甲D" / "DA1.exe", b"MZ").parent
    g498 = games / "H" / "1200001"
    _write(g498 / "DA1" / "DA1_Data" / "app.info", "SAMPLE SOFTWARE\nDA1\n")
    g20 = _write(games / "x" / "next_0343" / "a.exe", b"MZ").parent
    g21 = _write(games / "y" / "next_0343 (1)" / "a.exe", b"MZ").parent
    g30 = _write(games / "z" / "Other" / "a.exe", b"MZ").parent
    # 3 部共享（合法保留）
    trio = [_write(games / "t" / f"t{i}" / "d_222222.zip", b"z").parent for i in range(3)]
    # 4 部共享（噪声删除）
    noise = [_write(games / "n" / f"n{i}" / "RJ099999.zip", b"z").parent for i in range(4)]

    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE works(id INTEGER PRIMARY KEY, title TEXT);
        CREATE TABLE copies(id INTEGER PRIMARY KEY, work_id INTEGER, path TEXT, kind TEXT);
        CREATE TABLE external_links(work_id INTEGER, site TEXT, site_id TEXT, bound_at TEXT);
    """)
    con.executemany(
        "INSERT INTO works VALUES(?,?)",
        [(87, "虚构作品甲"), (498, "1200001"), (20, "A"), (21, "B"), (30, "Other")]
        + [(50 + i, f"t{i}") for i in range(3)]
        + [(60 + i, f"n{i}") for i in range(4)],
    )
    rows = [
        (87, str(d87)), (87, str(rar)),
        (498, str(g498)),
        (20, str(g20)), (21, str(g21)), (30, str(g30)),
    ] + [(50 + i, str(p)) for i, p in enumerate(trio)] + [(60 + i, str(p)) for i, p in enumerate(noise)]
    con.executemany("INSERT INTO copies(work_id,path,kind) VALUES(?,?,'dir')", rows)
    con.execute("INSERT INTO external_links VALUES(87,'vndb','v90001','2026-11-11')")
    con.commit()
    con.close()
    return db, games


def test_build_number_index_and_same_numbers(tmp_path):
    db, _ = _make_library(tmp_path)
    idx = hints.build_number_index(str(db))
    assert idx["tokens"]["num:1200001"] == [87, 498]
    assert idx["tokens"]["id:next_0343"] == [20, 21]
    assert idx["tokens"]["fanza:d_222222"] == [50, 51, 52]
    assert "dlsite:RJ099999" not in idx["tokens"]
    assert idx["works"][87] == {"title": "虚构作品甲", "bound": True}
    assert idx["works"][498] == {"title": "1200001", "bound": False}

    sn = hints.same_numbers(["num:1200001", "id:next_0343", "num:1200001"], idx, 498)
    assert sn == [
        {"number": "id:next_0343", "work_id": 20, "title": "A", "bound": False},
        {"number": "id:next_0343", "work_id": 21, "title": "B", "bound": False},
        {"number": "num:1200001", "work_id": 87, "title": "虚构作品甲", "bound": True},
    ]


def test_collect_library_readonly_and_cli_index_library(tmp_path):
    db, games = _make_library(tmp_path)
    before_sha = hashlib.sha256(db.read_bytes()).hexdigest()

    items = {it["key"]: it for it in hints.collect_library(str(db))}
    assert "87" not in items
    assert items["498"]["same_numbers"] == [
        {"number": "num:1200001", "work_id": 87, "title": "虚构作品甲", "bound": True},
    ]
    assert items["498"]["meta"]["unity"][0]["company"] == "SAMPLE SOFTWARE"
    assert [s["work_id"] for s in items["20"]["same_numbers"]] == [21]
    assert items["30"]["same_numbers"] == []

    # 87 包含全部副本（only_unbound=False）时合并两份拷贝的编号
    all_items = {it["key"]: it for it in hints.collect_library(str(db), only_unbound=False)}
    assert "num:1200001" in all_items["87"]["numbers"]
    assert [s["work_id"] for s in all_items["87"]["same_numbers"]] == [498]
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_sha

    # CLI --folders + --index-library（库内已有路径排除自身；库外新路径传 self_work_id=None 返回全部匹配）
    ext_folder = _write(tmp_path / "external" / "1200001" / "a.exe", b"MZ").parent
    lst = _write(tmp_path / "list.txt", f"{games / 'H' / '1200001'}\n{ext_folder}\n")
    out_with = tmp_path / "with_idx.jsonl"
    out_without = tmp_path / "without_idx.jsonl"
    env = dict(os.environ, PYTHONPATH=str(ROOT))

    r1 = subprocess.run(
        [sys.executable, "-m", "galpanel2.identify", "hints", "--folders", str(lst),
         "--index-library", str(db), "--out", str(out_with)],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert r1.returncode == 0, r1.stderr
    rows1 = [json.loads(line) for line in out_with.read_text(encoding="utf-8").splitlines()]
    assert [s["work_id"] for s in rows1[0]["same_numbers"]] == [87]
    assert [s["work_id"] for s in rows1[1]["same_numbers"]] == [87, 498]

    r2 = subprocess.run(
        [sys.executable, "-m", "galpanel2.identify", "hints", "--folders", str(lst), "--out", str(out_without)],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert r2.returncode == 0, r2.stderr
    rows2 = [json.loads(line) for line in out_without.read_text(encoding="utf-8").splitlines()]
    assert rows2[0]["same_numbers"] == [] and rows2[1]["same_numbers"] == []


class _FakeSearcher:
    def __init__(self):
        self.calls = 0

    def candidates(self, hints_item, extract):
        self.calls += 1
        return [{"ref": "vndb:v1", "title": "X"}]


def _make_item(key: str, name: str, same=None):
    return {
        "key": key, "path": f"/games/{name}", "name": name, "parents": [],
        "codes": [], "numbers": [], "meta": {}, "same_numbers": same or [],
    }


def test_pipeline_same_as_skips_ai_and_resumes(tmp_path, monkeypatch):
    calls: list[str] = []

    def fake_ask(config, prompt, *, log_path=None):
        calls.append(prompt[:20])
        raise AssertionError("same_as 不应调用 AI")

    monkeypatch.setattr(pipeline, "ask", fake_ask)
    searcher = _FakeSearcher()
    work = tmp_path / "work"
    same = [{"number": "num:1200001", "work_id": 87, "title": "虚构作品甲", "bound": True}]
    items = [_make_item("498", "1200001", same)]

    res = pipeline.run(items, str(work), ai.AiConfig(argv=["true"]), searcher=searcher)
    assert calls == [] and searcher.calls == 0
    r = res[0]
    assert r["status"] == "same_as"
    assert r["merge_into"] == 87
    assert r["merge_hint"] is None
    assert r["merge_numbers"] == ["num:1200001"]
    assert r["title"] == "虚构作品甲"
    assert r["ref"] is None and r["category"] is None and r["brand"] == ""
    assert abs(r["confidence"] - 0.95) < 1e-9
    assert r["candidates"] == 0 and r["flags"] == []
    assert "num:1200001" in r["reason"] and "87" in r["reason"] and "虚构作品甲" in r["reason"]

    # 断点续跑不重跑
    res2 = pipeline.run(items, str(work), ai.AiConfig(argv=["true"]), searcher=searcher)
    assert len((work / "results.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    assert res2[0]["status"] == "same_as"


def test_pipeline_merge_hint_and_multi_targets(tmp_path, monkeypatch):
    calls: list[str] = []

    def fake_ask(config, prompt, *, log_path=None):
        calls.append(prompt[:20])
        if "【任务:提取】" in prompt:
            if "NOTGAL" in prompt:
                return {"is_gal": False, "title_guess": "Tool", "brand_guess": "",
                        "category_guess": "其他", "codes": [], "queries": []}
            return {"is_gal": True, "title_guess": "T", "brand_guess": "B",
                    "category_guess": "同人", "codes": [], "queries": ["T"]}
        return {"decision": "no_match", "ref": None, "category": "同人", "brand": "B",
                "title": "T", "title_original": "T", "release": None, "confidence": 0.3, "reason": "r"}

    monkeypatch.setattr(pipeline, "ask", fake_ask)
    searcher = _FakeSearcher()
    sn21 = [{"number": "id:next_0343", "work_id": 21, "title": "B", "bound": False}]
    sn22 = [{"number": "id:next_0343", "work_id": 22, "title": "C", "bound": False}]
    multi = [
        {"number": "num:1111111", "work_id": 5, "title": "x", "bound": True},
        {"number": "num:1111111", "work_id": 6, "title": "y", "bound": True},
    ]
    items = [
        _make_item("20", "a", sn21),
        _make_item("23", "NOTGAL", sn22),
        _make_item("9", "multi", multi),
        _make_item("10", "plain"),
    ]
    res = pipeline.run(items, str(tmp_path / "work"), ai.AiConfig(argv=["true"]), searcher=searcher)
    by = {r["key"]: r for r in res}

    assert by["20"]["status"] == "no_match" and by["20"]["merge_hint"] == 21
    assert by["20"]["merge_into"] is None and by["20"]["merge_numbers"] == ["id:next_0343"]
    assert by["23"]["status"] == "not_gal" and by["23"]["merge_hint"] == 22
    assert by["23"]["merge_numbers"] == ["id:next_0343"]
    assert by["9"]["merge_hint"] is None and by["9"]["merge_into"] is None and by["9"]["merge_numbers"] == []
    assert by["10"]["merge_hint"] is None and by["10"]["merge_into"] is None
    assert len(calls) == 7  # 20(2) + 23(1, not_gal) + 9(2) + 10(2)


def test_prompts_preserve_meta_and_same_numbers():
    h = _make_item(
        "498", "1200001",
        [{"number": "num:1200001", "work_id": 87, "title": "虚构作品甲", "bound": True}],
    )
    h["meta"] = {"unity": [{"company": "SAMPLE SOFTWARE", "product": "DA1", "file": "DA1/DA1_Data/app.info"}]}
    h["readmes"] = [{"name": "r.txt", "text": "长" * 1500} for _ in range(4)]
    h["files_top"] = ["f" * 200 for _ in range(15)]
    h["numbers"] = [f"num:{1000000 + i}" for i in range(500)]

    p = prompts.extract_prompt(h)
    assert len(p) <= 6000
    assert "SAMPLE SOFTWARE" in p and "虚构作品甲" in p
    assert "meta" in p and "same_numbers" in p

    # 极端超长：连非核心字段删完仍超长时，最后才删 meta，保留 same_numbers
    h2 = _make_item(
        "1", "x",
        [{"number": "num:1200001", "work_id": 87, "title": "保留标题", "bound": True}],
    )
    h2["meta"] = {"unity": [{"company": "M" * 200, "product": "P" * 200, "file": f"f{i}"} for i in range(25)]}
    p2 = prompts.extract_prompt(h2)
    assert len(p2) <= 6000
    assert "保留标题" in p2


def test_report_merges_dedup_priority_and_review(tmp_path):
    base = {
        "category": None, "brand": "", "title_original": "", "release": None,
        "flags": [], "candidates": 0, "error": None, "ref": None,
        "merge_into": None, "merge_hint": None, "merge_numbers": [], "path": "p",
    }
    rs = [
        # 同一对 (87, 498)：一条 merge_hint，一条 same_as -> 必须保留 same_as
        dict(base, key="87", name="orig", status="no_match", title="虚构作品甲",
             confidence=0.4, reason="r", merge_hint=498, merge_numbers=["num:1200001"]),
        dict(base, key="498", name="1200001", status="same_as", merge_into=87,
             title="虚构作品甲", confidence=0.95,
             reason="编号 num:1200001 与作品 87《虚构作品甲》相同",
             merge_numbers=["num:1200001"]),
        # 未绑定互指 (20, 21) -> 去重成一条，from=21, into=20
        dict(base, key="20", name="a", status="no_match", title="A", confidence=0.2,
             reason="r", merge_hint=21, merge_numbers=["id:next_0343"]),
        dict(base, key="21", name="b", status="no_match", title="B", confidence=0.2,
             reason="r", merge_hint=20, merge_numbers=["id:next_0343"]),
        dict(base, key="30", name="c", status="match", ref="vndb:v9", title="C",
             category="日系", brand="Z", confidence=0.9, reason="r"),
    ]
    data = report.write_report(rs, str(tmp_path / "r1"))
    assert [(m["from"], m["into"]) for m in data["merges"]] == [(21, 20), (498, 87)]
    assert data["merges"][0]["numbers"] == ["id:next_0343"]
    assert data["merges"][1]["numbers"] == ["num:1200001"]
    assert "498" not in data["identified"] and "498" not in data["todo"] and "498" not in data["not_gal"]

    md = (tmp_path / "r1" / "review.md").read_text(encoding="utf-8")
    assert "同一部 1" in md
    assert "## 建议合并（编号相同）" in md
    assert "| 并入 | 被并入 | 编号 | 理由 |" in md
    assert md.index("## 建议合并（编号相同）") < md.index("| key |")
    assert "同一部（并入 87）" in md
    sec = md.split("## 建议合并（编号相同）")[1].split("| key |")[0]
    assert "87《虚构作品甲》" in sec and "20《A》" in sec

    # 无 merge 时写「无」
    report.write_report([rs[-1]], str(tmp_path / "r2"))
    md2 = (tmp_path / "r2" / "review.md").read_text(encoding="utf-8")
    sec2 = md2.split("## 建议合并（编号相同）")[1].split("| key |")[0]
    assert "无" in sec2 and "| 并入 |" not in sec2


def test_engine_runtime_files_are_not_work_numbers():
    # Electron / NW.js 自带 chrome_100_percent.pak，不能当成作品编号（真实库 466 被误配到 507）
    assert hints.extract_numbers("chrome_100_percent.pak chrome_200_percent.pak") == []
