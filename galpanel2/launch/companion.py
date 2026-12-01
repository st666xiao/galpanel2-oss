"""Independent translator companion process coordination (no Job Object coupling)."""
from __future__ import annotations

from dataclasses import dataclass
import ntpath
import os
import re
import socket
import subprocess
import threading
import time

from galpanel2.launch import luna_games


class ElevationCancelled(Exception):
    """The user declined the Windows UAC elevation prompt."""


@dataclass(frozen=True)
class GameContext:
    pid: int | None
    exe_path: str
    cwd: str
    title: str = ""


@dataclass(frozen=True)
class TranslatorConfig:
    enabled: bool = False
    tool: str = "luna"
    exe_path: str = ""
    args: str = ""
    auto_launch: bool = True
    api_check: bool = False
    api_port: int = 2333
    allow_uac_prompt: bool = False
    close_with_game: bool = False
    luna_register: bool = True

    @classmethod
    def from_dict(cls, data: dict | None) -> "TranslatorConfig":
        if not isinstance(data, dict):
            return cls()
        tool = data.get("tool")
        exe_path = data.get("exe_path")
        args = data.get("args")
        port = data.get("api_port")
        clean_exe = (
            exe_path.strip()
            if isinstance(exe_path, str) and "\0" not in exe_path and len(exe_path) <= 1000
            else ""
        )
        clean_args = (
            args
            if isinstance(args, str) and "\0" not in args and len(args) <= 1000
            else ""
        )
        clean_port = (
            port
            if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535
            else 2333
        )
        return cls(
            enabled=data.get("enabled") is True,
            tool=tool if tool in ("luna", "custom") else "luna",
            exe_path=clean_exe,
            args=clean_args,
            auto_launch=data.get("auto_launch", True) is not False,
            api_check=data.get("api_check") is True,
            api_port=clean_port,
            allow_uac_prompt=data.get("allow_uac_prompt") is True,
            close_with_game=data.get("close_with_game") is True,
            luna_register=data.get("luna_register", True) is not False,
        )

    @property
    def tool_label(self) -> str:
        return "LunaTranslator" if self.tool == "luna" else "翻译伴侣"


@dataclass(frozen=True)
class CompanionStatus:
    configured: bool
    exe_exists: bool
    process_running: bool
    api_reachable: bool | None
    summary: str


@dataclass(frozen=True)
class CompanionOutcome:
    status: str
    message: str
    ok: bool
    pid: int | None = None


def _norm_win_path(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path.replace("/", "\\")))


_PLACEHOLDER_RE = re.compile(r"\{(pid|exe|exe_dir)\}")


def _has_placeholders(args: str) -> bool:
    return bool(args and _PLACEHOLDER_RE.search(args))


def expand_translator_args(args: str, game: GameContext | None) -> str:
    """Expand `{pid}`, `{exe}`, and `{exe_dir}` placeholders using ``game`` context."""
    if not args:
        return ""
    if "{pid}" in args and (game is None or game.pid is None):
        raise ValueError("启动参数用到了 {pid}，但拿不到游戏进程号")
    if ("{exe}" in args or "{exe_dir}" in args) and game is None:
        raise ValueError("启动参数用到了游戏路径占位符，但拿不到游戏信息")

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        assert game is not None
        if key == "pid":
            return str(game.pid)
        if key == "exe":
            return subprocess.list2cmdline([game.exe_path]) if game.exe_path else '""'
        exe_dir = ntpath.dirname(game.exe_path) or game.cwd
        return subprocess.list2cmdline([exe_dir]) if exe_dir else '""'

    return _PLACEHOLDER_RE.sub(_replace, args)


class SystemCompanionBackend:
    """Default OS backend; replace or subclass in tests for cross-platform mocking."""

    def is_windows(self) -> bool:
        return os.name == "nt"

    def file_exists(self, path: str) -> bool:
        return bool(path) and os.path.isfile(path)

    def monotonic(self) -> float:
        return time.monotonic()

    def probe_api(self, port: int, timeout: float = 0.3) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
                return True
        except OSError:
            return False

    def is_process_running(self, exe_path: str) -> bool:
        if not self.is_windows() or not exe_path:
            return False
        import ctypes
        from ctypes import wintypes as W

        target_norm = _norm_win_path(exe_path)
        target_name = ntpath.basename(target_norm).lower()
        if not target_name:
            return False

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", W.DWORD),
                ("cntUsage", W.DWORD),
                ("th32ProcessID", W.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", W.DWORD),
                ("cntThreads", W.DWORD),
                ("th32ParentProcessID", W.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", W.DWORD),
                ("szExeFile", W.WCHAR * 260),
            ]

        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        ERROR_ACCESS_DENIED = 5
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
        k32.CreateToolhelp32Snapshot.restype = W.HANDLE
        k32.Process32FirstW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32FirstW.restype = W.BOOL
        k32.Process32NextW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = W.BOOL
        k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        k32.OpenProcess.restype = W.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
        k32.QueryFullProcessImageNameW.restype = W.BOOL
        k32.CloseHandle.argtypes = [W.HANDLE]
        k32.CloseHandle.restype = W.BOOL

        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return False
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                exe_name = (entry.szExeFile or "").lower()
                if exe_name == target_name:
                    proc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, entry.th32ProcessID)
                    if proc:
                        try:
                            buf = ctypes.create_unicode_buffer(1024)
                            size = W.DWORD(len(buf))
                            if k32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                                if _norm_win_path(buf.value) == target_norm:
                                    return True
                        finally:
                            k32.CloseHandle(proc)
                    else:
                        if ctypes.get_last_error() == ERROR_ACCESS_DENIED:
                            # Process exists at higher integrity level (e.g. elevated); reuse it.
                            return True
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            return False
        finally:
            k32.CloseHandle(snap)

    def spawn_detached(self, exe_path: str, args: str, cwd: str) -> int | None:
        if not self.is_windows():
            raise OSError("只支持 Windows")
        cmd = subprocess.list2cmdline([exe_path]) + (" " + args if args else "")
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        base_flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd or None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB,
            )
            return proc.pid
        except OSError as exc:
            if getattr(exc, "winerror", None) == 5:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd or None,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=base_flags,
                )
                return proc.pid
            raise

    def spawn_elevated(self, exe_path: str, args: str, cwd: str) -> bool:
        if not self.is_windows():
            raise OSError("只支持 Windows")
        import ctypes
        from ctypes import wintypes as W

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteW.argtypes = [
            W.HWND,
            W.LPCWSTR,
            W.LPCWSTR,
            W.LPCWSTR,
            W.LPCWSTR,
            ctypes.c_int,
        ]
        shell32.ShellExecuteW.restype = W.HINSTANCE
        ret = shell32.ShellExecuteW(None, "runas", exe_path, args or None, cwd or None, 1)
        code = int(ret or 0)
        if code > 32:
            return True
        last_err = ctypes.get_last_error()
        if last_err == 1223 or code == 5:
            raise ElevationCancelled("已取消 UAC 授权")
        raise OSError(f"ShellExecuteW failed with code {code}")

    def process_image_path(self, pid: int) -> str | None:
        if not self.is_windows() or not pid or int(pid) <= 0:
            return None
        import ctypes
        from ctypes import wintypes as W

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        k32.OpenProcess.restype = W.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
        k32.QueryFullProcessImageNameW.restype = W.BOOL
        k32.CloseHandle.argtypes = [W.HANDLE]
        k32.CloseHandle.restype = W.BOOL

        proc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not proc:
            return None
        try:
            buf = ctypes.create_unicode_buffer(4096)
            size = W.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                return buf.value
            return None
        finally:
            k32.CloseHandle(proc)

    def luna_register_game(self, cfg_dir: str, game_path: str, title: str) -> str:
        return luna_games.register_game(cfg_dir, game_path, title)

    def luna_is_registered(self, cfg_dir: str, game_path: str) -> bool:
        return luna_games.is_registered(cfg_dir, game_path)

    def terminate_pid(self, pid: int) -> bool:
        if not self.is_windows() or not pid or int(pid) <= 0:
            return False
        import ctypes
        from ctypes import wintypes as W

        PROCESS_TERMINATE = 0x0001
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        k32.OpenProcess.restype = W.HANDLE
        k32.TerminateProcess.argtypes = [W.HANDLE, W.UINT]
        k32.TerminateProcess.restype = W.BOOL
        k32.CloseHandle.argtypes = [W.HANDLE]
        k32.CloseHandle.restype = W.BOOL

        proc = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not proc:
            return False
        try:
            return bool(k32.TerminateProcess(proc, 0))
        finally:
            k32.CloseHandle(proc)


class CompanionManager:
    """Coordinates translator reuse/launch independently of the game's Job Object."""

    def __init__(self, backend=None, cooldown_seconds: float = 3.0):
        self.backend = backend if backend is not None else SystemCompanionBackend()
        self.cooldown_seconds = float(cooldown_seconds)
        self._lock = threading.Lock()
        self._last_launch: dict[str, float] = {}

    def inspect(self, config: TranslatorConfig) -> CompanionStatus:
        exe = config.exe_path.strip()
        if not exe:
            return CompanionStatus(False, False, False, None, "未填写翻译伴侣路径")
        exists = self.backend.file_exists(exe)
        running = self.backend.is_process_running(exe) if exists else False
        api_ok = self.backend.probe_api(config.api_port) if config.api_check else None

        parts = []
        if not exists:
            parts.append("可执行文件不存在")
        else:
            parts.append("程序运行中" if running else "程序未运行")
        if api_ok is True:
            parts.append(f"本地 API {config.api_port} 可达")
        elif api_ok is False:
            parts.append(f"本地 API {config.api_port} 未监听")
        if not config.enabled:
            parts.append("全局联动开关当前未勾选")
        return CompanionStatus(True, exists, running, api_ok, " · ".join(parts))

    def ensure_running(
        self,
        config: TranslatorConfig,
        *,
        force_launch: bool = False,
        game: GameContext | None = None,
    ) -> CompanionOutcome:
        label = config.tool_label
        if not force_launch and not config.enabled:
            return CompanionOutcome("disabled", "全局翻译伴侣未启用（可在设置中开启）", True)

        exe = config.exe_path.strip()
        if not exe:
            return CompanionOutcome("unconfigured", f"未配置 {label} 路径，请在设置中指定", False)

        if not self.backend.is_windows():
            return CompanionOutcome("unsupported_os", "翻译伴侣仅支持在 Windows 上自动拉起", False)

        if not self.backend.file_exists(exe):
            return CompanionOutcome("missing_exe", f"{label} 路径不存在：{exe}", False)

        has_ph = _has_placeholders(config.args)

        # Layer 1: Local API port check (only when enabled by user).
        if config.api_check and self.backend.probe_api(config.api_port):
            msg = (
                f"翻译伴侣已在运行，本局游戏信息没有传给它（{label} 端口 {config.api_port} 在线）"
                if has_ph
                else f"已复用运行中的 {label}（端口 {config.api_port} 在线）"
            )
            return CompanionOutcome("reused_api", msg + self._luna_reuse_hint(config, game), True)

        # Layer 2: OS process enumeration check.
        if self.backend.is_process_running(exe):
            msg = (
                f"翻译伴侣已在运行，本局游戏信息没有传给它（{label}）"
                if has_ph
                else f"检测到 {label} 已在运行，直接复用"
            )
            return CompanionOutcome("reused_process", msg + self._luna_reuse_hint(config, game), True)

        # Layer 3: Short cooldown window to prevent double-spawn during cold startup.
        key = _norm_win_path(exe)
        with self._lock:
            now = self.backend.monotonic()
            last = self._last_launch.get(key)
            if last is not None and (now - last) < self.cooldown_seconds:
                msg = (
                    f"翻译伴侣已在运行，本局游戏信息没有传给它（{label} 刚启动过）"
                    if has_ph
                    else f"{label} 刚刚启动过，正在初始化，已跳过重复拉起"
                )
                return CompanionOutcome("reused_cooldown", msg + self._luna_reuse_hint(config, game), True)

            if not force_launch and not config.auto_launch:
                return CompanionOutcome(
                    "skipped_manual",
                    f"{label} 未运行，当前设置为手动启动",
                    True,
                )

            try:
                launch_args = expand_translator_args(config.args, game)
            except ValueError as exc:
                return CompanionOutcome("failed", str(exc), False)

            cwd = ntpath.dirname(exe) or os.path.dirname(exe)
            reg_note = self._luna_register(config, game)
            try:
                pid = self.backend.spawn_detached(exe, launch_args, cwd)
                self._last_launch[key] = self.backend.monotonic()
                return CompanionOutcome("launched", f"已独立拉起 {label}" + reg_note, True, pid=pid)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 740:
                    if not config.allow_uac_prompt:
                        return CompanionOutcome(
                            "elevation_required",
                            f"{label} 需要管理员权限；可在设置中允许 UAC 授权或提前手动启动",
                            False,
                        )
                    try:
                        self.backend.spawn_elevated(exe, launch_args, cwd)
                        self._last_launch[key] = self.backend.monotonic()
                        return CompanionOutcome(
                            "launched_uac",
                            f"已通过系统 UAC 拉起 {label}" + reg_note,
                            True,
                        )
                    except ElevationCancelled:
                        return CompanionOutcome(
                            "uac_cancelled",
                            f"已取消 {label} 的管理员权限授权，游戏与计时不受影响",
                            False,
                        )
                    except Exception as uac_exc:
                        return CompanionOutcome(
                            "failed",
                            f"拉起 {label} 失败：{uac_exc}",
                            False,
                        )
                return CompanionOutcome("failed", f"拉起 {label} 失败：{exc}", False)
            except Exception as exc:
                return CompanionOutcome("failed", f"拉起 {label} 失败：{exc}", False)

    def _luna_game_path(self, game: GameContext) -> str:
        actual = None
        if game.pid:
            try:
                actual = self.backend.process_image_path(int(game.pid))
            except Exception:
                actual = None
        return str(actual or game.exe_path or "")

    def _luna_applies(self, config: TranslatorConfig, game: GameContext | None) -> bool:
        return (
            config.tool == "luna"
            and config.luna_register
            and game is not None
            and bool(game.exe_path)
            and hasattr(self.backend, "luna_register_game")
        )

    def _luna_register(self, config: TranslatorConfig, game: GameContext | None) -> str:
        """Put the game in Luna's own list before Luna starts, so Luna attaches by itself."""
        if not self._luna_applies(config, game):
            return ""
        assert game is not None
        exe = config.exe_path.strip()
        try:
            for other in luna_games.luna_exe_paths(exe):
                if self.backend.is_process_running(other):
                    return "；LunaTranslator 另一个程序已在运行，没有改它的游戏列表"
            game_path = self._luna_game_path(game)
            cfg_dir = luna_games.userconfig_dir(exe, config.args)
            status = self.backend.luna_register_game(cfg_dir, game_path, game.title)
        except Exception as exc:
            return f"；没能把本作加进它的游戏列表（{exc}），可在 LunaTranslator 里手动添加"
        if status == "exists":
            return "，本作已在它的游戏列表里，会自动挂上"
        return "，并把本作加进了它的游戏列表，会自动挂上"

    def _luna_reuse_hint(self, config: TranslatorConfig, game: GameContext | None) -> str:
        if not self._luna_applies(config, game):
            return ""
        assert game is not None
        try:
            cfg_dir = luna_games.userconfig_dir(config.exe_path.strip(), config.args)
            if self.backend.luna_is_registered(cfg_dir, self._luna_game_path(game)):
                return ""
        except Exception:
            return ""
        return "；本作还不在它的游戏列表里，关掉 LunaTranslator 再从这里启动一次就会自动加进去"

    def stop_launched(self, pid: int, exe_path: str) -> bool:
        """Terminate a companion process only if ``pid`` still matches ``exe_path``."""
        if not pid or not exe_path:
            return False
        actual = self.backend.process_image_path(int(pid))
        if actual is None:
            return False
        if _norm_win_path(str(actual)) != _norm_win_path(exe_path):
            return False
        return bool(self.backend.terminate_pid(int(pid)))
