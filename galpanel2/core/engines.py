"""Read-only game engine fingerprinting and non-invasive translation guidance."""
from __future__ import annotations

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class EngineInfo:
    key: str
    name: str
    recommended_mode: str
    method_label: str
    guidance: str
    evidence: tuple[str, ...] = ()


UNKNOWN_ENGINE = EngineInfo(
    "unknown",
    "未知引擎",
    "companion",
    "Hook / OCR 通用",
    "可先联动翻译伴侣尝试文本 Hook；若抓不到文本，可改用 OCR 或剪贴板模式。",
    (),
)

_MAX_DEPTH = 2
_MAX_ENTRIES = 4000


def _bounded_scan(root: str):
    """Collect lowercase relative paths up to depth 2 without following symlinks."""
    rel_files: dict[str, str] = {}
    rel_dirs: dict[str, str] = {}
    count = 0
    stack: list[tuple[str, str, int]] = [(root, "", 0)]
    while stack:
        current, prefix, depth = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if count >= _MAX_ENTRIES:
                return rel_files, rel_dirs
            try:
                if entry.is_symlink():
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = not is_dir and entry.is_file(follow_symlinks=False)
            except OSError:
                continue
            count += 1
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            low = rel.lower()
            if is_dir:
                rel_dirs[low] = rel
                if depth < _MAX_DEPTH:
                    stack.append((entry.path, rel, depth + 1))
            elif is_file:
                rel_files[low] = rel
    return rel_files, rel_dirs


def _unity_info(rel_files: dict[str, str], rel_dirs: dict[str, str]) -> EngineInfo | None:
    has_unity_player = "unityplayer.dll" in rel_files
    data_dirs = [d for d in rel_dirs if "/" not in d and d.endswith("_data")]
    unity_data_markers = (
        "globalgamemanagers",
        "data.unity3d",
        "managed/assembly-csharp.dll",
        "il2cpp_data",
    )
    has_data_marker = any(
        any(f.startswith(d + "/") and any(m in f for m in unity_data_markers) for f in rel_files)
        or any(sub == d + "/il2cpp_data" for sub in rel_dirs)
        for d in data_dirs
    )
    if not (has_unity_player or has_data_marker):
        return None

    il2cpp_evidence = [
        orig
        for low, orig in rel_files.items()
        if low == "gameassembly.dll" or "/il2cpp_data/" in low
    ] + [orig for low, orig in rel_dirs.items() if low.endswith("/il2cpp_data") or low == "il2cpp_data"]
    if il2cpp_evidence:
        return EngineInfo(
            "unity_il2cpp",
            "Unity (IL2CPP)",
            "guide",
            "OCR / 外挂参考",
            "Unity (IL2CPP) 通常无法直接文本 Hook，建议优先用 LunaTranslator OCR / 剪贴板，或自行手动部署 BepInEx (IL2CPP) + XUnity.AutoTranslator（本程序不改游戏文件）。",
            tuple(sorted(set(il2cpp_evidence))[:3]),
        )

    mono_evidence = [
        orig
        for low, orig in rel_files.items()
        if low.endswith("/managed/assembly-csharp.dll") or low == "managed/assembly-csharp.dll"
    ] + [
        orig
        for low, orig in rel_dirs.items()
        if low in ("monobleedingedge", "mono") or low.endswith(("/monobleedingedge", "/mono"))
    ]
    if mono_evidence:
        return EngineInfo(
            "unity_mono",
            "Unity (Mono)",
            "guide",
            "外挂参考 / OCR",
            "Unity (Mono) 建议自行手动部署 BepInEx + XUnity.AutoTranslator 实现内嵌机翻，或配合 LunaTranslator OCR（本程序不改游戏文件）。",
            tuple(sorted(set(mono_evidence))[:3]),
        )

    base_ev = tuple(
        orig for low, orig in rel_files.items() if low == "unityplayer.dll" or low.endswith("/globalgamemanagers")
    )[:3]
    return EngineInfo(
        "unity",
        "Unity",
        "guide",
        "外挂参考 / OCR",
        "检测到 Unity 引擎结构，建议配合 LunaTranslator OCR 或手动使用 XUnity.AutoTranslator（本程序不改游戏文件）。",
        base_ev,
    )


def _match_files(rel_files: dict[str, str], predicate) -> tuple[str, ...]:
    return tuple(sorted(orig for low, orig in rel_files.items() if predicate(low))[:3])


def detect_engine(folder_path: str | os.PathLike | None) -> EngineInfo:
    """Detect common visual novel / game engine from a folder read-only."""
    if not folder_path:
        return UNKNOWN_ENGINE
    try:
        path = os.fspath(folder_path)
    except TypeError:
        return UNKNOWN_ENGINE
    if not path or os.path.islink(path) or not os.path.isdir(path):
        return UNKNOWN_ENGINE

    rel_files, rel_dirs = _bounded_scan(path)
    if not rel_files and not rel_dirs:
        return UNKNOWN_ENGINE

    unity = _unity_info(rel_files, rel_dirs)
    if unity is not None:
        return unity

    renpy_ev = []
    if "renpy" in rel_dirs:
        renpy_ev.append(rel_dirs["renpy"])
    renpy_game = _match_files(
        rel_files, lambda f: f.startswith("game/") and f.endswith((".rpa", ".rpyc", ".rpy"))
    )
    if renpy_ev or renpy_game:
        return EngineInfo(
            "renpy",
            "Ren'Py",
            "guide",
            "翻译包 / OCR",
            "Ren'Py 建议优先寻找现成 tl 翻译包或启用自动剪贴板输出，也可配合 LunaTranslator 剪贴板/OCR 模式（本程序不改游戏文件）。",
            tuple((renpy_ev + list(renpy_game))[:3]),
        )

    krkr_ev = _match_files(
        rel_files,
        lambda f: f.endswith(".xp3") or (os.path.basename(f).startswith("krkr") and f.endswith(".dll")),
    )
    if krkr_ev:
        return EngineInfo(
            "kirikiri",
            "KiriKiri / 吉里吉里",
            "companion",
            "Hook 推荐",
            "KiriKiri 对文本 Hook 兼容性极佳，推荐直接开启「联动翻译伴侣」使用 LunaTranslator 文本 Hook。",
            krkr_ev,
        )

    if "js/rmmz_core.js" in rel_files:
        return EngineInfo(
            "rpgm_mz",
            "RPG Maker MZ",
            "guide",
            "外挂参考 / OCR",
            "RPG Maker MZ 基于浏览器内核，常规 Hook 较难命中，建议使用 LunaTranslator OCR 或手动文本补丁。",
            (rel_files["js/rmmz_core.js"],),
        )

    mv_ev = _match_files(rel_files, lambda f: f in ("www/js/rpg_core.js", "js/rpg_core.js"))
    if mv_ev:
        return EngineInfo(
            "rpgm_mv",
            "RPG Maker MV",
            "guide",
            "外挂参考 / OCR",
            "RPG Maker MV 基于 NW.js，常规 Hook 较难命中，建议使用 LunaTranslator OCR 或手动翻译插件。",
            mv_ev,
        )

    ace_ev = _match_files(
        rel_files,
        lambda f: os.path.basename(f) == "game.rgss3a"
        or (os.path.basename(f).startswith("rgss3") and f.endswith(".dll")),
    )
    if ace_ev:
        return EngineInfo(
            "rpgm_ace",
            "RPG Maker VX Ace",
            "companion",
            "Hook / 外挂",
            "RPG Maker VX Ace 可尝试联动翻译伴侣 Hook 或使用专用翻译工具。",
            ace_ev,
        )

    artemis_ev = _match_files(rel_files, lambda f: f.endswith(".pfs"))
    if artemis_ev:
        return EngineInfo(
            "artemis",
            "Artemis Engine",
            "companion",
            "Hook 推荐",
            "Artemis Engine 支持文本 Hook，建议启用「联动翻译伴侣」。",
            artemis_ev,
        )

    bgi_ev = _match_files(
        rel_files, lambda f: os.path.basename(f) in ("bgi.exe", "bgi.gdb", "sysprg.arc")
    )
    if bgi_ev:
        return EngineInfo(
            "bgi",
            "BGI / Ethornell",
            "companion",
            "Hook 推荐",
            "BGI / Ethornell 常见版本均可由 LunaTranslator Hook，建议启用「联动翻译伴侣」。",
            bgi_ev,
        )

    int_ev = _match_files(rel_files, lambda f: f.endswith(".int"))
    has_cs2 = any(
        os.path.basename(f).startswith("cs2") and f.endswith((".exe", ".dll")) for f in rel_files
    )
    if "config.int" in rel_files or (int_ev and has_cs2):
        ev = ((rel_files["config.int"],) if "config.int" in rel_files else ()) + int_ev
        return EngineInfo(
            "catsystem2",
            "CatSystem2",
            "companion",
            "Hook 推荐",
            "CatSystem2 支持文本 Hook，建议启用「联动翻译伴侣」。",
            tuple(dict.fromkeys(ev))[:3],
        )

    ypf_ev = _match_files(rel_files, lambda f: f.endswith(".ypf"))
    if ypf_ev:
        return EngineInfo(
            "yuris",
            "YU-RIS",
            "companion",
            "Hook 推荐",
            "YU-RIS 引擎支持文本 Hook，建议启用「联动翻译伴侣」。",
            ypf_ev,
        )

    wolf_ev = _match_files(rel_files, lambda f: os.path.basename(f) == "data.wolf")
    if wolf_ev:
        return EngineInfo(
            "wolf",
            "WOLF RPG Editor",
            "companion",
            "Hook / OCR",
            "WOLF RPG Editor 可联动翻译伴侣尝试 Hook，若加密或版本不兼容可切 OCR。",
            wolf_ev,
        )

    tyrano_ev = [
        rel_dirs[k]
        for k in ("tyrano", "resources/app/tyrano")
        if k in rel_dirs
    ]
    if tyrano_ev:
        return EngineInfo(
            "tyrano",
            "TyranoScript",
            "guide",
            "剪贴板 / OCR",
            "TyranoScript 基于 Web 技术栈，建议配合 LunaTranslator 剪贴板或 OCR 模式。",
            tuple(tyrano_ev[:3]),
        )

    return UNKNOWN_ENGINE
