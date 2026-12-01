"""T1 游戏自带元数据收集（hints.collect_meta）单元测试。"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from galpanel2.identify import hints


def _write(path: Path, data, enc: str = "utf-8") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_bytes(data.encode(enc))
    return path


def test_unity_app_info(tmp_path):
    root = tmp_path / "1200001"
    _write(root / "DA1" / "DA1_Data" / "app.info", "SAMPLE SOFTWARE\nDA1\n")
    _write(root / "DA1" / "DA1.exe", b"MZ")
    meta = hints.collect_meta(str(root))
    assert meta == {
        "unity": [{"company": "SAMPLE SOFTWARE", "product": "DA1", "file": "DA1/DA1_Data/app.info"}],
    }
    cf = hints.collect_folder("498", str(root))
    assert cf["meta"] == meta

    # BOM + CRLF
    bom = tmp_path / "bom"
    _write(bom / "Game_Data" / "app.info", b"\xef\xbb\xbfStudio Z\r\nMy Game\r\n")
    assert hints.collect_meta(str(bom))["unity"] == [
        {"company": "Studio Z", "product": "My Game", "file": "Game_Data/app.info"},
    ]

    # 深度 4 不读
    deep = tmp_path / "deep"
    _write(deep / "a" / "b" / "c" / "X_Data" / "app.info", "Co\nProd\n")
    assert "unity" not in hints.collect_meta(str(deep))

    # 仅空白行丢弃
    blank = tmp_path / "blank"
    _write(blank / "X_Data" / "app.info", "   \n  \n")
    assert hints.collect_meta(str(blank)) == {}


def test_rpgmaker_system_json_and_game_ini(tmp_path):
    root = tmp_path / "rpg"
    _write(
        root / "www" / "data" / "System.json",
        json.dumps({"gameTitle": " 魔法少女サンプル・リリィ ", "extra": [1, 2]}, ensure_ascii=False),
    )
    _write(
        root / "Game.ini",
        "[Other]\r\nTitle=IgnoreMe\r\n[Game]\r\nLibrary=RGSS301.dll\r\ntitle=夏休み、見本\r\n",
        enc="cp932",
    )
    meta = hints.collect_meta(str(root))
    got = sorted((e["title"], e["file"]) for e in meta.get("rpgmaker", []))
    assert got == [
        ("夏休み、見本", "Game.ini"),
        ("魔法少女サンプル・リリィ", "www/data/System.json"),
    ]

    mz = tmp_path / "mz"
    _write(mz / "data" / "System.json", b"\xef\xbb\xbf" + json.dumps({"gameTitle": "MZ Title"}).encode("utf-8"))
    assert hints.collect_meta(str(mz))["rpgmaker"] == [
        {"title": "MZ Title", "file": "data/System.json"},
    ]


def test_nwjs_package_json(tmp_path):
    root = tmp_path / "nw"
    _write(root / "package.json", json.dumps({"name": "samplekazoku", "window": {"title": "サンプル家族"}}, ensure_ascii=False))
    _write(root / "node_modules" / "pkg" / "package.json", json.dumps({"name": "lodash"}))
    _write(root / ".git" / "package.json", json.dumps({"name": "git_ignored"}))
    assert hints.collect_meta(str(root)) == {
        "nwjs": [{"name": "samplekazoku", "title": "サンプル家族", "file": "package.json"}],
    }

    partial = tmp_path / "nw_partial"
    _write(partial / "package.json", json.dumps({"name": "only_name", "window": "not_a_dict"}))
    assert hints.collect_meta(str(partial)) == {
        "nwjs": [{"name": "only_name", "title": "", "file": "package.json"}],
    }

    empty = tmp_path / "nw_empty"
    _write(empty / "package.json", json.dumps({"version": "1.0.0"}))
    assert hints.collect_meta(str(empty)) == {}


def test_renpy_options_rpy(tmp_path):
    root = tmp_path / "renpy"
    _write(
        root / "Stuck" / "game" / "options.rpy",
        '# define config.name = _("Commented Out")\n'
        'init python:\n    pass\n'
        'define config.name = _("Stuck in Sample")\n',
    )
    _write(root / "other" / "options.rpy", 'define config.name = _("Wrong Dir")\n')
    assert hints.collect_meta(str(root)) == {
        "renpy": [{"name": "Stuck in Sample", "file": "Stuck/game/options.rpy"}],
    }

    old = tmp_path / "renpy_old"
    _write(old / "game" / "options.rpy", "    config.name = 'Old Style'\n")
    assert hints.collect_meta(str(old)) == {
        "renpy": [{"name": "Old Style", "file": "game/options.rpy"}],
    }


def test_empty_limits_and_truncation(tmp_path):
    plain = tmp_path / "plain"
    _write(plain / "Game.exe", b"MZ")
    meta = hints.collect_meta(str(plain))
    meta.pop("exe_version", None)
    assert meta == {}

    many = tmp_path / "many"
    for i in range(5):
        _write(many / f"g{i}" / f"G{i}_Data" / "app.info", f"Co{i}\nP{i}\n")
    u = hints.collect_meta(str(many))["unity"]
    assert len(u) == 3 and [e["product"] for e in u] == ["P0", "P1", "P2"]

    long_dir = tmp_path / "long"
    _write(long_dir / "L_Data" / "app.info", "C" * 350 + "\n" + "P" * 260 + "\n")
    entry = hints.collect_meta(str(long_dir))["unity"][0]
    assert len(entry["company"]) == 200 and len(entry["product"]) == 200


def test_corrupted_files_and_invalid_paths_never_raise(tmp_path):
    root = tmp_path / "bad"
    _write(root / "A_Data" / "app.info", b"")
    _write(root / "B_Data" / "app.info", os.urandom(3000))
    _write(root / "data" / "System.json", b"{broken json")
    _write(root / "package.json", b"\xff\xfe\x00garbage")
    _write(root / "Game.ini", b"\x00\x01\x02")
    _write(root / "game" / "options.rpy", b"\xff" * 200)
    _write(root / "x.exe", b"MZ")

    meta = hints.collect_meta(str(root))
    assert isinstance(meta, dict)
    assert "rpgmaker" not in meta
    for k, items in meta.items():
        assert k in ("unity", "rpgmaker", "nwjs", "renpy", "exe_version")
        for item in items:
            for val in item.values():
                assert isinstance(val, str) and len(val) <= 200

    assert hints.collect_meta(str(tmp_path / "does_not_exist")) == {}
    f = _write(tmp_path / "single.zip", b"PK")
    assert hints.collect_meta(str(f)) == {}
    assert hints.collect_meta(None) == {}  # type: ignore[arg-type]


def test_exe_version_windows_or_skip(tmp_path):
    if os.name != "nt":
        root = tmp_path / "mac_exe"
        _write(root / "Game.exe", b"MZ")
        assert "exe_version" not in hints.collect_meta(str(root))
        pytest.skip("exe_version 仅在 Windows 上检查")

    src = Path(getattr(sys, "_base_executable", None) or sys.executable)
    root = tmp_path / "win_exe"
    root.mkdir()
    shutil.copy2(src, root / "Game.exe")
    _write(root / "unins000.exe", b"MZ")
    _write(root / "fake.exe", b"MZ not valid")

    meta = hints.collect_meta(str(root))
    ev = meta.get("exe_version") or []
    assert len(ev) == 1
    assert ev[0]["exe"] == "Game.exe"
    assert "Python" in ev[0]["company"]
    assert ev[0]["product"]
