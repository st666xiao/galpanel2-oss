"""Register a game in LunaTranslator's own game list so Luna hooks it by itself.

LunaTranslator watches the foreground window; when that window's process path is in
its game list (``userconfig/savegamedata_5.3.1.json``) it attaches automatically.
Luna keeps the list in memory and rewrites the file on exit, so callers must only
write while Luna is not running. Stdlib only.
"""
from __future__ import annotations

import json
import ntpath
import os
import shlex
import shutil
import time
import uuid

LIST_FILE = "savegamedata_5.3.1.json"
BACKUP_SUFFIX = ".galpanel-backup"
LUNA_EXE_NAMES = ("LunaTranslator.exe", "LunaTranslator_admin.exe")


class LunaListError(Exception):
    """Luna's game list exists but cannot be understood; it is left untouched."""


def luna_root(exe_path: str) -> str:
    return ntpath.dirname(exe_path.replace("/", "\\")) or os.path.dirname(exe_path)


def luna_exe_paths(exe_path: str) -> list[str]:
    """All Luna executables sharing this install (they share one userconfig)."""
    root = luna_root(exe_path)
    paths = [exe_path]
    for name in LUNA_EXE_NAMES:
        p = ntpath.join(root, name)
        if ntpath.normcase(p) != ntpath.normcase(exe_path.replace("/", "\\")):
            paths.append(p)
    return paths


def userconfig_dir(exe_path: str, args: str = "") -> str:
    """Luna's config folder: ``--userconfig`` if given (relative to Luna's folder), else ``userconfig``."""
    root = luna_root(exe_path)
    value = "userconfig"
    try:
        parts = shlex.split(args or "", posix=False)
    except ValueError:
        parts = []
    for i, part in enumerate(parts):
        if part.startswith("--userconfig="):
            value = part.split("=", 1)[1]
        elif part == "--userconfig" and i + 1 < len(parts):
            value = parts[i + 1]
    value = value.strip('"')
    if ntpath.isabs(value):
        return value
    return ntpath.join(root, value) if "\\" in root else os.path.join(root, value)


def _key(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path.replace("/", "\\")))


def _load(cfg_dir: str) -> list | None:
    path = os.path.join(cfg_dir, LIST_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise LunaListError(f"读不懂 LunaTranslator 的游戏列表：{exc}") from exc
    if not (isinstance(data, list) and len(data) >= 2 and isinstance(data[0], list) and isinstance(data[1], dict)):
        raise LunaListError("LunaTranslator 的游戏列表格式不认识，没有改动")
    return data


def is_registered(cfg_dir: str, game_path: str) -> bool:
    """True if Luna will recognise ``game_path`` (exact path match, as Luna does)."""
    try:
        data = _load(cfg_dir)
    except LunaListError:
        return False
    if data is None:
        return False
    want = ntpath.normpath(game_path)
    return any(
        isinstance(v, dict) and ntpath.normpath(str(v.get("gamepath") or "")) == want and uid in data[0]
        for uid, v in data[1].items()
    )


def register_game(cfg_dir: str, game_path: str, title: str = "") -> str:
    """Add ``game_path`` to Luna's list (or move it to the top). Returns "added", "exists" or "fixed".

    Call only while Luna is not running. The first change keeps a one-time backup.
    """
    if not os.path.isdir(cfg_dir):
        os.makedirs(cfg_dir, exist_ok=True)
    data = _load(cfg_dir)
    path = os.path.join(cfg_dir, LIST_FILE)
    if data is None:
        data = [[], {}, [None, 1], None, {}]
    order: list = data[0]
    items: dict = data[1]
    want = ntpath.normpath(game_path)
    status = None
    uid = None
    for k, v in items.items():
        if not isinstance(v, dict):
            continue
        stored = str(v.get("gamepath") or "")
        if ntpath.normpath(stored) == want:
            uid, status = k, "exists"
            break
        if stored and _key(stored) == _key(want) and uid is None:
            uid, status = k, "fixed"
    if uid is not None and status == "fixed":
        items[uid]["gamepath"] = want
    if uid is None:
        now = time.time()
        uid = f"{now}_{uuid.uuid4()}"
        items[uid] = {
            "gamepath": want,
            "embed_setting_private": {},
            "hooksetting_private": {},
            "save_text_process_info": {"postprocessconfig": {}, "rank": []},
            "title": title or ntpath.basename(ntpath.dirname(want)) or ntpath.basename(want),
            "developers": [],
            "webtags": [],
            "createtime": now,
        }
        status = "added"
    if status == "exists" and order and order[0] == uid:
        return status
    if uid in order:
        order.remove(uid)
    order.insert(0, uid)
    backup = path + BACKUP_SUFFIX
    if os.path.exists(path) and not os.path.exists(backup):
        shutil.copy2(path, backup)
    tmp = path + ".galpanel-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)
    return status
