import json
import os
from pathlib import Path
import tempfile

from galpanel2.core import storage

TRANSLATOR_TOOLS = ("luna", "custom")
DEFAULT_TRANSLATOR = {
    "enabled": False,
    "tool": "luna",
    "exe_path": "",
    "args": "",
    "auto_launch": True,
    "api_check": False,
    "api_port": 2333,
    "allow_uac_prompt": False,
    "close_with_game": False,
    "luna_register": True,
}


def normalize_translator(raw) -> dict:
    """Validate and normalize local machine translator settings."""
    if not isinstance(raw, dict):
        return dict(DEFAULT_TRANSLATOR)
    tool = raw.get("tool")
    exe_path = raw.get("exe_path")
    args = raw.get("args")
    port = raw.get("api_port")
    clean_exe = exe_path.strip() if isinstance(exe_path, str) and "\0" not in exe_path and len(exe_path) <= 1000 else ""
    clean_args = args if isinstance(args, str) and "\0" not in args and len(args) <= 1000 else ""
    clean_port = port if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535 else 2333
    return {
        "enabled": raw.get("enabled") is True,
        "tool": tool if tool in TRANSLATOR_TOOLS else "luna",
        "exe_path": clean_exe,
        "args": clean_args,
        "auto_launch": raw.get("auto_launch", True) is not False,
        "api_check": raw.get("api_check") is True,
        "api_port": clean_port,
        "allow_uac_prompt": raw.get("allow_uac_prompt") is True,
        "close_with_game": raw.get("close_with_game") is True,
        "luna_register": raw.get("luna_register", True) is not False,
    }


DEFAULTS = dict(recent=[], theme="sakura", show_mascot=True, window_position=None, native_frame=False,
                wall_aspect="portrait", show_launch=True, motion_posters=True, page_buttons=True,
                last_opened={}, cold_root=storage.DEFAULT_COLD_ROOT, translator=dict(DEFAULT_TRANSLATOR))


def settings_dir() -> Path:
    """The one directory used for settings.json and as the fallback library location."""
    base = os.environ.get("GALPANEL2_SETTINGS_DIR") or str(
        Path(os.environ.get("APPDATA", str(Path.home() / ".config"))) / "GalPanel2")
    return Path(base)


def default_library_path() -> str:
    """Where 「开始使用」 puts a brand new library."""
    override = os.environ.get("GALPANEL2_DEFAULT_LIBRARY")
    if override:
        return override
    if os.path.isdir("D:\\"):
        return r"D:\GalPanel2\library.galdb"
    return str(settings_dir() / "library.galdb")


class Settings:
    def __init__(self):
        self.path = settings_dir() / "settings.json"
        self.data = dict(DEFAULTS, recent=[], translator=dict(DEFAULT_TRANSLATOR), last_opened={})
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self.data["recent"] = list(dict.fromkeys(p for p in saved.get("recent", []) if isinstance(p, str)))[:8]
            self.data["theme"] = saved.get("theme") if saved.get("theme") in ("sakura", "day", "night", "media") else "sakura"
            self.data["show_mascot"] = saved.get("show_mascot", True) is not False
            self.data["show_launch"] = saved.get("show_launch", True) is not False
            self.data["motion_posters"] = saved.get("motion_posters", True) is not False
            self.data["page_buttons"] = saved.get("page_buttons", True) is not False
            # Only real booleans are accepted; anything else (1, "true", None…) is False.
            self.data["native_frame"] = saved.get("native_frame") is True
            self.data["wall_aspect"] = saved.get("wall_aspect") if saved.get("wall_aspect") in ("portrait", "wide") else "portrait"
            last_opened = saved.get("last_opened")
            if isinstance(last_opened, dict):
                items = [
                    (k, v) for k, v in last_opened.items() if isinstance(k, str) and isinstance(v, str)
                ]
                self.data["last_opened"] = dict(items[-16:])
            cold_root = saved.get("cold_root")
            if isinstance(cold_root, str) and cold_root.strip():
                self.data["cold_root"] = cold_root
            pos = saved.get("window_position")
            if isinstance(pos, list) and len(pos) == 4 and all(type(x) is int for x in pos):
                self.data["window_position"] = pos
            self.data["translator"] = normalize_translator(saved.get("translator"))
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data["translator"] = normalize_translator(self.data.get("translator"))
        fd, tmp = tempfile.mkstemp(prefix=".settings-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({k: self.data[k] for k in DEFAULTS}, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def remember(self, path):
        self.data["recent"] = [path] + [p for p in self.data["recent"] if p != path]
        self.data["recent"] = self.data["recent"][:8]
        self.save()
