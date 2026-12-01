"""从游戏目录 / 现有库里只读收集识别线索。"""
from __future__ import annotations

import codecs
import html
import json
import os
import re
import sqlite3
import urllib.parse
from datetime import date

# 先匹配位置，再按出现顺序输出；前缀统一转大写。
_DLSITE_RE = re.compile(r"(?<![A-Za-z0-9])(RJ|VJ|BJ|RE)(\d{6}|\d{8})(?!\d)", re.IGNORECASE)
_VNDB_RE = re.compile(r"vndb\.org/(v\d+)", re.IGNORECASE)
_GETCHU_RE = re.compile(r"\[(\d{7})\]")
_DATE_RE = re.compile(r"^\[(\d{2})(\d{2})(\d{2})\]")

_NUM7_RE = re.compile(r"(?<![A-Za-z0-9])(\d{7})(?![A-Za-z0-9])")
_FANZA_RE = re.compile(r"(?<![A-Za-z0-9])d_(\d{4,8})(?!\d)", re.IGNORECASE)
_ID_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,12})_(\d{3,8})(?!\d)")
_ID_STOPWORDS = frozenset({
    "ver", "version", "vol", "part", "disc", "cd", "dvd", "data",
    "save", "file", "img", "image", "pic", "cg", "bgm", "se", "voice",
    "ev", "bg", "chapter", "ch", "ep", "update", "patch", "build",
    "rev", "setup", "ins", "unins", "sound", "movie", "log", "chrome",
})

_RENPY_NAME_RE = re.compile(
    r"""^[ \t]*(?:define[ \t]+)?config\.name[ \t]*=[ \t]*"""
    r"""(?:(?P<tr_open>_\([ \t]*))?"""
    r"""[uU]?(?P<q>["'])(?P<val>(?:\\.|(?!(?P=q))[^\\\r\n])*)(?P=q)"""
    r"""(?(tr_open)[ \t]*\))""",
    re.MULTILINE,
)

_META_SKIP_DIRS = frozenset({"node_modules", ".git"})
_META_MAX_ENTRIES = 20000
_META_MAX_PER_KIND = 3
_META_MAX_STR = 200
_NUMBERS_MAX_NAMES = 300

_EXE_EXCLUDE_PREFIXES = (
    "unins",
    "unitycrashhandler",
    "notification_helper",
    "dxsetup",
    "vcredist",
    "vc_redist",
    "dotnet",
    "crashpad",
    "zsync",
)

_README_RE = re.compile(
    r"readme|read me|説明|说明|使用须知|はじめ|最初|manual|steam_appid", re.IGNORECASE)
_README_EXTS = {".txt", ".md", ".htm", ".html", ".json"}
_MAX_README_BYTES = 8000
_MAX_README_CHARS = 1500


def find_codes(text: str) -> list[str]:
    """从普通文本里找 DLsite / VNDB / Getchu 编号，去重并保持出现顺序。"""
    if not isinstance(text, str) or not text:
        return []
    hits: list[tuple[int, str]] = []
    for m in _DLSITE_RE.finditer(text):
        hits.append((m.start(), f"dlsite:{m.group(1).upper()}{m.group(2)}"))
    for m in _VNDB_RE.finditer(text):
        hits.append((m.start(), f"vndb:{m.group(1).lower()}"))
    for m in _GETCHU_RE.finditer(text):
        hits.append((m.start(), f"getchu:{m.group(1)}"))
    hits.sort(key=lambda pair: pair[0])

    out: list[str] = []
    seen: set[str] = set()
    for _, code in hits:
        if code not in seen:
            seen.add(code)
            out.append(code)
    return out


def _parse_date(name: str) -> str | None:
    m = _DATE_RE.match(name or "")
    if not m:
        return None
    yy, mm, dd = (int(x) for x in m.groups())
    try:
        return date(2000 + yy, mm, dd).isoformat()
    except ValueError:
        return None


def _parents(path: str) -> list[str]:
    out: list[str] = []
    current = os.path.dirname(os.path.normpath(path))
    while current and len(out) < 3:
        name = os.path.basename(current)
        if not name:
            break
        out.append(name)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return out


def _walk_limited(root: str, max_dir_depth: int):
    """遍历 root；只产出所在目录深度 <= max_dir_depth 的文件。"""
    for base, dirs, files in os.walk(root):
        rel = os.path.relpath(base, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth >= max_dir_depth:
            dirs[:] = []
        dirs.sort()
        yield base, depth, sorted(files)


def _clean_str(value) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:_META_MAX_STR]


def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    for encoding in ("utf-8", "gbk", "cp932"):
        try:
            decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
            # final=False 会忽略末尾被截断的半个字符
            return decoder.decode(data, final=False)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _decode_jp_first(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    for encoding in ("utf-8", "cp932", "gbk"):
        try:
            decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
            return decoder.decode(data, final=False)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _read_bytes_limited(path: str, limit: int) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            return fh.read(limit)
    except OSError:
        return None


def _parse_unity_app_info(full_path: str, rel_file: str) -> dict | None:
    data = _read_bytes_limited(full_path, 4096)
    if not data:
        return None
    try:
        lines = _decode(data).splitlines()
    except Exception:  # noqa: BLE001
        return None
    company = _clean_str(lines[0]) if len(lines) >= 1 else ""
    product = _clean_str(lines[1]) if len(lines) >= 2 else ""
    if not company and not product:
        return None
    return {"company": company, "product": product, "file": rel_file}


def _parse_rpgmaker_system_json(full_path: str, rel_file: str) -> dict | None:
    data = _read_bytes_limited(full_path, 4 * 1024 * 1024)
    if not data:
        return None
    try:
        obj = json.loads(_decode(data))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(obj, dict):
        return None
    title = _clean_str(obj.get("gameTitle"))
    if not title:
        return None
    return {"title": title, "file": rel_file}


def _parse_rpgmaker_game_ini(full_path: str, rel_file: str) -> dict | None:
    data = _read_bytes_limited(full_path, 16 * 1024)
    if not data:
        return None
    try:
        text = _decode_jp_first(data)
    except Exception:  # noqa: BLE001
        return None
    in_game = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith((";", "#")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_game = line[1:-1].strip().lower() == "game"
            continue
        if in_game and "=" in line:
            k, _, v = line.partition("=")
            if k.strip().lower() == "title":
                title = _clean_str(v)
                if title:
                    return {"title": title, "file": rel_file}
                return None
    return None


def _parse_nwjs_package_json(full_path: str, rel_file: str) -> dict | None:
    data = _read_bytes_limited(full_path, 64 * 1024)
    if not data:
        return None
    try:
        obj = json.loads(_decode(data))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(obj, dict):
        return None
    name = _clean_str(obj.get("name"))
    window = obj.get("window")
    title = _clean_str(window.get("title")) if isinstance(window, dict) else ""
    if not name and not title:
        return None
    return {"name": name, "title": title, "file": rel_file}


def _parse_renpy_options(full_path: str, rel_file: str) -> dict | None:
    data = _read_bytes_limited(full_path, 64 * 1024)
    if not data:
        return None
    try:
        text = _decode(data)
    except Exception:  # noqa: BLE001
        return None
    m = _RENPY_NAME_RE.search(text)
    if not m:
        return None
    raw_val = re.sub(r"\\([\"'\\])", r"\1", m.group("val"))
    name = _clean_str(raw_val)
    if not name:
        return None
    return {"name": name, "file": rel_file}


def _read_exe_version(full_path: str, rel_file: str) -> dict | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        ver = ctypes.windll.version
        ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        ver.GetFileVersionInfoW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        ]
        ver.GetFileVersionInfoW.restype = wintypes.BOOL
        ver.VerQueryValueW.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
        ]
        ver.VerQueryValueW.restype = wintypes.BOOL

        dummy = wintypes.DWORD(0)
        size = ver.GetFileVersionInfoSizeW(full_path, ctypes.byref(dummy))
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(full_path, 0, size, buf):
            return None

        translations: list[str] = []
        lp_buf = ctypes.c_void_p()
        length = wintypes.UINT(0)
        if ver.VerQueryValueW(buf, r"\VarFileInfo\Translation", ctypes.byref(lp_buf), ctypes.byref(length)):
            if lp_buf.value and length.value >= 4:
                count = length.value // 4
                words = (wintypes.WORD * (count * 2)).from_address(lp_buf.value)
                for i in range(count):
                    code = f"{words[i * 2]:04x}{words[i * 2 + 1]:04x}"
                    if code not in translations:
                        translations.append(code)
        if not translations:
            translations = ["040904b0", "041104b0", "080404b0"]

        def query(field: str) -> str:
            for code in translations:
                ptr = ctypes.c_void_p()
                nchars = wintypes.UINT(0)
                subblock = f"\\StringFileInfo\\{code}\\{field}"
                if ver.VerQueryValueW(buf, subblock, ctypes.byref(ptr), ctypes.byref(nchars)):
                    if ptr.value and nchars.value:
                        raw = ctypes.wstring_at(ptr.value, nchars.value).split("\x00", 1)[0]
                        cleaned = _clean_str(raw)
                        if cleaned:
                            return cleaned
            return ""

        product = query("ProductName")
        company = query("CompanyName")
        description = query("FileDescription")
        if not (product or company or description):
            return None
        return {
            "exe": rel_file,
            "product": product,
            "company": company,
            "description": description,
        }
    except Exception:  # noqa: BLE001
        return None


def collect_meta(path: str) -> dict:
    """只读一次有限遍历，收集游戏自带元数据。任何异常都不向外抛出。"""
    try:
        root = os.fspath(path)
    except TypeError:
        return {}
    if not isinstance(root, str) or not root:
        return {}
    try:
        if not os.path.isdir(root):
            return {}
    except OSError:
        return {}

    unity: list[dict] = []
    rpgmaker: list[dict] = []
    nwjs: list[dict] = []
    renpy: list[dict] = []
    exe_candidates: list[tuple[str, str]] = []
    seen_entries = 0
    stop = False

    try:
        for base, dirs, files in os.walk(root, onerror=lambda _e: None):
            rel_dir = os.path.relpath(base, root)
            depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
            if depth >= 3:
                dirs[:] = []
            else:
                dirs[:] = sorted(d for d in dirs if d.lower() not in _META_SKIP_DIRS)

            seen_entries += len(dirs)
            if seen_entries > _META_MAX_ENTRIES:
                dirs[:] = []
                break

            base_name = os.path.basename(base) if depth > 0 else ""
            base_lower = base_name.lower()
            rel_prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/").replace(os.sep, "/") + "/"

            for filename in sorted(files):
                seen_entries += 1
                if seen_entries > _META_MAX_ENTRIES:
                    dirs[:] = []
                    stop = True
                    break

                lower = filename.lower()
                full = os.path.join(base, filename)
                rel_file = f"{rel_prefix}{filename}"

                if (
                    len(unity) < _META_MAX_PER_KIND
                    and depth >= 1
                    and base_lower.endswith("_data")
                    and lower == "app.info"
                ):
                    item = _parse_unity_app_info(full, rel_file)
                    if item is not None:
                        unity.append(item)

                if len(rpgmaker) < _META_MAX_PER_KIND:
                    if depth >= 1 and base_lower == "data" and lower == "system.json":
                        item = _parse_rpgmaker_system_json(full, rel_file)
                        if item is not None:
                            rpgmaker.append(item)
                    elif lower == "game.ini":
                        item = _parse_rpgmaker_game_ini(full, rel_file)
                        if item is not None:
                            rpgmaker.append(item)

                if len(nwjs) < _META_MAX_PER_KIND and lower == "package.json":
                    item = _parse_nwjs_package_json(full, rel_file)
                    if item is not None:
                        nwjs.append(item)

                if (
                    len(renpy) < _META_MAX_PER_KIND
                    and depth >= 1
                    and base_lower == "game"
                    and lower == "options.rpy"
                ):
                    item = _parse_renpy_options(full, rel_file)
                    if item is not None:
                        renpy.append(item)

                if (
                    os.name == "nt"
                    and len(exe_candidates) < _META_MAX_PER_KIND
                    and lower.endswith(".exe")
                    and not lower.startswith(_EXE_EXCLUDE_PREFIXES)
                ):
                    exe_candidates.append((full, rel_file))

            if stop:
                break
    except Exception:  # noqa: BLE001
        pass

    out: dict = {}
    if unity:
        out["unity"] = unity
    if rpgmaker:
        out["rpgmaker"] = rpgmaker
    if nwjs:
        out["nwjs"] = nwjs
    if renpy:
        out["renpy"] = renpy
    if os.name == "nt" and exe_candidates:
        exe_versions: list[dict] = []
        for full, rel_file in exe_candidates:
            info = _read_exe_version(full, rel_file)
            if info is not None:
                exe_versions.append(info)
        if exe_versions:
            out["exe_version"] = exe_versions
    return out


def extract_numbers(text: str) -> list[str]:
    """从文本里提取可代表作品的编号，去重并按出现位置排序。"""
    if not isinstance(text, str) or not text:
        return []
    hits: list[tuple[int, str]] = []
    for m in _DLSITE_RE.finditer(text):
        hits.append((m.start(), f"dlsite:{m.group(1).upper()}{m.group(2)}"))
    for m in _NUM7_RE.finditer(text):
        hits.append((m.start(), f"num:{m.group(1)}"))
    for m in _FANZA_RE.finditer(text):
        hits.append((m.start(), f"fanza:d_{m.group(1)}"))
    for m in _ID_RE.finditer(text):
        prefix = m.group(1).lower()
        if prefix in _ID_STOPWORDS:
            continue
        hits.append((m.start(), f"id:{prefix}_{m.group(2)}"))
    hits.sort(key=lambda pair: pair[0])

    out: list[str] = []
    seen: set[str] = set()
    for _, token in hits:
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


def numbers_for_path(path: str) -> list[str]:
    """提取路径名、前 2 级父目录名、以及文件夹深度 <= 1 的项名里的编号（去重保序）。"""
    try:
        path = os.fspath(path)
    except TypeError:
        return []
    if not isinstance(path, str) or not path:
        return []

    out: list[str] = []
    seen: set[str] = set()
    norm = os.path.normpath(path)
    name = os.path.basename(norm) or norm
    _add_codes(out, seen, extract_numbers(name))
    for parent in _parents(path)[:2]:
        _add_codes(out, seen, extract_numbers(parent))

    try:
        is_dir = os.path.isdir(path)
    except OSError:
        is_dir = False

    if is_dir:
        seen_names = 0
        subdirs: list[str] = []
        try:
            with os.scandir(path) as it:
                entries = sorted((e for e in it if e.name not in (".", "..")), key=lambda e: e.name)
        except OSError:
            entries = []
        for entry in entries:
            if seen_names >= _NUMBERS_MAX_NAMES:
                break
            seen_names += 1
            _add_codes(out, seen, extract_numbers(entry.name))
            try:
                if entry.is_dir(follow_symlinks=False):
                    subdirs.append(entry.path)
            except OSError:
                pass
        for subdir in subdirs:
            if seen_names >= _NUMBERS_MAX_NAMES:
                break
            try:
                with os.scandir(subdir) as it:
                    sub_entries = sorted((e for e in it if e.name not in (".", "..")), key=lambda e: e.name)
            except OSError:
                continue
            for entry in sub_entries:
                if seen_names >= _NUMBERS_MAX_NAMES:
                    break
                seen_names += 1
                _add_codes(out, seen, extract_numbers(entry.name))
    return out


def build_number_index(lib_path: str) -> dict:
    """只读打开 .galdb，为所有作品的所有拷贝建立编号索引。"""
    con = _connect_readonly(lib_path)
    try:
        bound: set[int] = set()
        for (work_id,) in con.execute("SELECT work_id FROM external_links"):
            bound.add(int(work_id))

        works: dict[int, dict] = {}
        for work_id, title in con.execute("SELECT id, title FROM works ORDER BY id"):
            wid = int(work_id)
            works[wid] = {"title": title or "", "bound": wid in bound}

        token_works: dict[str, set[int]] = {}
        for work_id, copy_path in con.execute("SELECT work_id, path FROM copies"):
            wid = int(work_id)
            if wid not in works or not copy_path:
                continue
            for token in numbers_for_path(copy_path):
                token_works.setdefault(token, set()).add(wid)

        tokens = {
            token: sorted(wids)
            for token, wids in token_works.items()
            if len(wids) <= 3
        }
        return {"tokens": tokens, "works": works}
    finally:
        con.close()


def same_numbers(numbers: list[str], index: dict, self_work_id: int | None) -> list[dict]:
    """根据编号索引找出除 self_work_id 以外共享编号的作品列表，按 (work_id, number) 排序。"""
    if not numbers or not isinstance(index, dict):
        return []
    tokens_map = index.get("tokens") or {}
    works_map = index.get("works") or {}
    self_id = int(self_work_id) if self_work_id is not None else None
    pairs: set[tuple[int, str]] = set()
    for token in numbers:
        if not isinstance(token, str):
            continue
        for wid in tokens_map.get(token) or ():
            wid_int = int(wid)
            if self_id is not None and wid_int == self_id:
                continue
            pairs.add((wid_int, token))

    out: list[dict] = []
    for wid_int, token in sorted(pairs):
        info = works_map.get(wid_int) or works_map.get(str(wid_int)) or {}
        out.append({
            "number": token,
            "work_id": wid_int,
            "title": info.get("title") or "",
            "bound": bool(info.get("bound", False)),
        })
    return out


def _html_text(text: str) -> str:
    parts: list[str] = []
    for m in re.finditer(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL):
        parts.append(html.unescape(re.sub(r"<[^>]+>", " ", m.group(1))))
    parts.extend(re.findall(r"https?://[^\s\"'<>]+", text))
    return " ".join(parts)


def _read_text_file(path: str, ext: str) -> str:
    try:
        with open(path, "rb") as fh:
            data = fh.read(_MAX_README_BYTES)
    except OSError:
        return ""
    text = _decode(data)
    if ext in (".htm", ".html"):
        text = _html_text(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:_MAX_README_CHARS]


def _trim_potatovn(value):
    if isinstance(value, str):
        return value[:300]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, list):
        if all(isinstance(x, str) for x in value):
            return [x[:300] for x in value]
        return _DROP
    return _DROP


class _Drop:
    pass


_DROP = _Drop()


def _load_potatovn(root: str) -> dict | None:
    if not os.path.isdir(root):
        return None
    for base, depth, files in _walk_limited(root, 3):
        if os.path.basename(base) != ".PotatoVN":
            continue
        if "meta.json" not in files:
            continue
        try:
            with open(os.path.join(base, "meta.json"), "rb") as fh:
                raw = json.loads(_decode(fh.read()))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        clean: dict = {}
        for key, value in raw.items():
            if not isinstance(key, str):
                continue
            trimmed = _trim_potatovn(value)
            if trimmed is not _DROP:
                clean[key] = trimmed
        return clean
    return None


def _steam_appids(root: str) -> list[str]:
    out: list[str] = []
    if not os.path.isdir(root):
        return out
    for base, _depth, files in _walk_limited(root, 2):
        for name in files:
            if name.lower() != "steam_appid.txt":
                continue
            try:
                with open(os.path.join(base, name), "rb") as fh:
                    text = fh.read().decode("ascii", "ignore").strip()
            except OSError:
                continue
            if re.fullmatch(r"\d+", text):
                out.append(f"steam:{text}")
    return out


def _add_codes(out: list[str], seen: set[str], codes) -> None:
    for code in codes:
        if code not in seen:
            seen.add(code)
            out.append(code)


def collect_folder(key: str, path: str) -> dict:
    """只读收集一个文件夹 / 单个文件的线索。路径不存在也不抛异常。"""
    path = os.fspath(path)
    norm = os.path.normpath(path)
    name = os.path.basename(norm) or norm
    is_dir = os.path.isdir(path)
    exists = os.path.exists(path)

    size = 0
    files_top: list[str] = []
    exes: list[str] = []
    readmes: list[dict] = []

    if is_dir:
        try:
            with os.scandir(path) as it:
                entries = sorted((e for e in it if e.name not in (".", "..")), key=lambda e: e.name)
            files_top = [e.name for e in entries][:15]
        except OSError:
            entries = []
        for base, _depth, files in _walk_limited(path, 2):
            for filename in files:
                full = os.path.join(base, filename)
                try:
                    size += os.path.getsize(full)
                except OSError:
                    pass
                lower = filename.lower()
                if lower.endswith(".exe") and len(exes) < 10:
                    exes.append(filename)
                ext = os.path.splitext(filename)[1].lower()
                if (len(readmes) < 4 and ext in _README_EXTS and _README_RE.search(filename)):
                    text = _read_text_file(full, ext)
                    readmes.append({"name": filename, "text": text})
        # 顶层文件也算进 size（_walk_limited 已经包含 depth=0 的文件）
    elif os.path.isfile(path):
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0

    potatovn = _load_potatovn(path) if is_dir else None

    codes: list[str] = []
    seen: set[str] = set()
    parents = _parents(path)
    _add_codes(codes, seen, find_codes(name))
    _add_codes(codes, seen, find_codes("\n".join(parents)))
    for readme in readmes:
        _add_codes(codes, seen, find_codes(readme["text"]))
    if potatovn is not None:
        _add_codes(codes, seen, find_codes(json.dumps(potatovn, ensure_ascii=False)))
    if is_dir:
        for appid in _steam_appids(path):
            _add_codes(codes, seen, [appid])

    return {
        "key": key,
        "path": path,
        "name": name,
        "parents": parents,
        "size_bytes": size,
        "date": _parse_date(name),
        "files_top": files_top,
        "exes": exes,
        "readmes": readmes,
        "potatovn": potatovn,
        "codes": codes,
        "meta": collect_meta(path) if is_dir else {},
        "numbers": numbers_for_path(path),
        "same_numbers": [],
    }


def _connect_readonly(db_path: str) -> sqlite3.Connection:
    absolute = os.path.abspath(db_path).replace(os.sep, "/")
    uri = "file:" + urllib.parse.quote(absolute, safe="/:") + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def collect_library(lib_path: str, only_unbound: bool = True) -> list[dict]:
    """从现有 .galdb 只读收集每部作品的线索。"""
    index = build_number_index(lib_path)
    con = _connect_readonly(lib_path)
    try:
        bound: set[int] = set()
        if only_unbound:
            for (work_id,) in con.execute("SELECT work_id FROM external_links"):
                bound.add(work_id)

        works = list(con.execute("SELECT id, title FROM works ORDER BY id"))
        out: list[dict] = []
        for work_id, title in works:
            if only_unbound and work_id in bound:
                continue
            copies = [row[0] for row in con.execute(
                "SELECT path FROM copies WHERE work_id = ?", (work_id,))]
            if not copies:
                continue
            chosen = next((p for p in copies if os.path.exists(p)), copies[0])
            hint = collect_folder(str(work_id), chosen)
            merged_numbers: list[str] = []
            seen_numbers: set[str] = set()
            _add_codes(merged_numbers, seen_numbers, hint["numbers"])
            for copy_path in copies:
                if copy_path != chosen:
                    _add_codes(merged_numbers, seen_numbers, numbers_for_path(copy_path))
            hint["numbers"] = merged_numbers
            hint["same_numbers"] = same_numbers(merged_numbers, index, work_id)
            hint["work_title"] = title
            hint["copies"] = copies
            out.append(hint)
        return out
    finally:
        con.close()
