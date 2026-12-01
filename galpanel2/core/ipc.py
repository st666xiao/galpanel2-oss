"""Local loopback IPC bridge and GUI/Core dual-path write router (stdlib only).

Avoids ``LibraryLocked`` conflicts while the desktop GUI holds the library writer
lock by routing Tier-1 mutations to the live GUI's ``Window.run_job`` queue over
an authenticated ``127.0.0.1`` loopback endpoint.
"""
from __future__ import annotations

import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time

from . import ai_log, artstyle, meta, repository, shelf, store
from .ai_log import list_ai_writes
from .domain import GalPanelError, LibraryLocked, WriteConflict, path_key, utc_now

ALLOWED_ACTIONS = frozenset({"set_shelf", "update_tags", "update_notes"})
MAX_IPC_BODY_BYTES = 1_048_576


class IpcError(GalPanelError):
    """Base error for Local IPC transport and dispatch."""


class IpcBusyError(IpcError):
    """GUI is currently busy and queued request timed out."""


class IpcUnavailableError(IpcError):
    """GUI is closing or library is read-only/unavailable."""


class IpcRemoteError(IpcError):
    def __init__(self, status: int, error_type: str, message: str):
        self.status = int(status)
        self.error_type = str(error_type)
        super().__init__(message)


def ipc_path(lib_path: str) -> str:
    return str(lib_path) + ".ipc.json"


def _library_key(lib_path: str) -> str:
    try:
        return path_key(str(lib_path))
    except (TypeError, ValueError):
        return os.path.normcase(os.path.abspath(str(lib_path)))


def write_discovery(
    lib_path: str,
    library_uuid: str,
    host: str,
    port: int,
    token: str,
    pid: int | None = None,
    app_version: str = "",
) -> str:
    """Atomically write ``<lib>.ipc.json`` with restrictive POSIX permissions."""
    target = Path(ipc_path(lib_path))
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "library_uuid": str(library_uuid),
        "library_path_key": _library_key(lib_path),
        "pid": int(os.getpid() if pid is None else pid),
        "host": str(host),
        "port": int(port),
        "token": str(token),
        "started_at": utc_now(),
        "app_version": str(app_version),
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    fd, tmp = tempfile.mkstemp(prefix=".gp2-ipc-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, target)
        tmp = ""
        if os.name != "nt":
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    return str(target)


def read_discovery(lib_path: str) -> dict | None:
    """Read and validate ``<lib>.ipc.json``; returns ``None`` if absent or invalid."""
    p = Path(ipc_path(lib_path))
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    if data.get("host") != "127.0.0.1":
        return None
    port = data.get("port")
    if type(port) is not int or not (1 <= port <= 65535):
        return None
    if not isinstance(data.get("token"), str) or not data["token"]:
        return None
    if not isinstance(data.get("library_uuid"), str) or not data["library_uuid"]:
        return None
    return data


def remove_discovery(lib_path: str, *, expected_token: str | None = None) -> bool:
    """Remove ``<lib>.ipc.json`` if it belongs to ``expected_token`` (or unconditionally)."""
    p = Path(ipc_path(lib_path))
    if not p.exists():
        return False
    if expected_token is not None:
        current = read_discovery(lib_path)
        if current is not None and not hmac.compare_digest(current["token"], expected_token):
            return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def execute_core_action(lib, action: str, params: dict, *, via: str = "direct_core") -> dict:
    """Execute one whitelisted Tier-1 action against an open writable ``Library``."""
    if lib.readonly:
        raise ValueError("Library is read-only")
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"Action not allowed via IPC: {action!r}")
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    if via not in ai_log.VALID_VIAS:
        raise ValueError(f"Invalid write via: {via!r}")

    if action == "set_shelf":
        work_id = int(params["work_id"])
        has_cat = "category" in params
        has_status = "status" in params
        if not has_cat and not has_status:
            raise ValueError("At least one of category or status must be provided")
        with lib.transaction():
            detail = repository.get_work(lib, work_id)
            if params.get("expected_revision") is not None:
                if detail.revision != int(params["expected_revision"]):
                    raise WriteConflict("Work changed or was removed")
            before_sh = shelf.list_shelf(lib).get(work_id)
            if has_cat:
                shelf.set_category(lib, work_id, params["category"])
            if has_status:
                shelf.set_status(lib, work_id, params["status"])
            sh = shelf.list_shelf(lib).get(work_id)
            ai_log.record_ai_write(
                lib,
                action="set_shelf",
                work_id=work_id,
                via=via,
                before={
                    "category": before_sh.category if before_sh else None,
                    "status": before_sh.status if before_sh else None,
                },
                after={
                    "category": sh.category if sh else None,
                    "status": sh.status if sh else None,
                },
            )
        return {
            "work_id": work_id,
            "revision": detail.revision,
            "category": sh.category if sh else None,
            "status": sh.status if sh else None,
            "label": "更新分类/状态",
        }

    if action == "update_tags":
        work_id = int(params["work_id"])
        if "expected_revision" not in params or params["expected_revision"] is None:
            raise ValueError("expected_revision is required for update_tags")
        expected_revision = int(params["expected_revision"])
        add_tokens = list(params.get("add_tags") or [])
        remove_tokens = list(params.get("remove_tags") or [])
        create_missing = bool(params.get("create_missing", False))
        default_group = str(params.get("default_group") or "其他").strip() or "其他"
        if default_group == artstyle.ART_STYLE_GROUP_NAME:
            raise ValueError("画风标签请用画风提案")
        if not add_tokens and not remove_tokens:
            raise ValueError("At least one of add_tags or remove_tags must be non-empty")
        with lib.transaction():
            detail = repository.get_work(lib, work_id)
            if detail.revision != expected_revision:
                raise WriteConflict("Work changed or was removed")
            wm = meta.list_work_meta(lib).get(work_id, meta.WorkMeta(work_id, (), ()))
            before_tag_ids = list(wm.tag_ids)
            add_ids = artstyle.resolve_tag_ids(
                lib,
                add_tokens,
                create_missing=create_missing,
                default_group=default_group,
            )
            rem_ids = set(
                artstyle.resolve_tag_ids(
                    lib,
                    remove_tokens,
                    create_missing=False,
                    default_group="其他",
                )
            )
            next_tags = [tid for tid in wm.tag_ids if tid not in rem_ids]
            for tid in add_ids:
                if tid not in next_tags:
                    next_tags.append(tid)
            new_rev = meta.set_work_meta(lib, work_id, expected_revision, wm.brand_ids, next_tags)
            tags_by_id = {t.id: t.name for t in meta.list_tags(lib)}
            ai_log.record_ai_write(
                lib,
                action="update_tags",
                work_id=work_id,
                via=via,
                before={
                    "tag_ids": before_tag_ids,
                    "tags": [tags_by_id[tid] for tid in before_tag_ids if tid in tags_by_id],
                },
                after={
                    "tag_ids": list(next_tags),
                    "tags": [tags_by_id[tid] for tid in next_tags if tid in tags_by_id],
                },
            )
        return {
            "work_id": work_id,
            "revision": new_rev,
            "tags": [tags_by_id[tid] for tid in next_tags if tid in tags_by_id],
            "added_count": len(add_ids),
            "removed_count": len(rem_ids),
            "label": "更新标签",
        }

    # action == "update_notes"
    work_id = int(params["work_id"])
    if "expected_revision" not in params or params["expected_revision"] is None:
        raise ValueError("expected_revision is required for update_notes")
    expected_revision = int(params["expected_revision"])
    raw_notes = params.get("notes")
    if raw_notes is None:
        raise ValueError("notes must be provided")
    notes_text = str(raw_notes)
    mode = str(params.get("mode") or "replace")
    if mode not in ("replace", "append"):
        raise ValueError(f"Invalid notes mode: {mode!r}")
    with lib.transaction():
        detail = repository.get_work(lib, work_id)
        if detail.revision != expected_revision:
            raise WriteConflict("Work changed or was removed")
        final_notes = ai_log.compute_ai_notes(detail.notes, notes_text, mode)
        updated = repository.edit_work(lib, work_id, expected_revision, notes=final_notes)
        ai_log.record_ai_write(
            lib,
            action="update_notes",
            work_id=work_id,
            via=via,
            before={"notes": detail.notes},
            after={"notes": updated.notes},
        )
    return {
        "work_id": work_id,
        "revision": updated.revision,
        "notes": updated.notes,
        "label": "更新备注",
    }


def validate_ipc_request(
    headers,
    expected_host: str,
    expected_token: str,
    expected_uuid: str,
    content_length: int = 0,
) -> tuple[int, str] | None:
    """Validate Host, Origin absence, Bearer token, Library UUID, and body size."""
    host = (headers.get("Host") or "").strip()
    if host.lower() != expected_host.lower():
        return 403, "Invalid Host header"
    if headers.get("Origin") is not None:
        return 403, "Origin header is not allowed"
    auth = (headers.get("Authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        return 401, "Missing Bearer authorization"
    provided = auth[7:].strip()
    if not provided or not hmac.compare_digest(provided, expected_token):
        return 401, "Invalid IPC token"
    req_uuid = (headers.get("X-GalPanel-Library-UUID") or "").strip()
    if not req_uuid or not hmac.compare_digest(req_uuid, expected_uuid):
        return 409, "Library UUID mismatch"
    if content_length < 0 or content_length > MAX_IPC_BODY_BYTES:
        return 413, "Request payload exceeds 1 MiB limit"
    return None


class LocalIpcServer:
    """Zero-dependency ``127.0.0.1`` loopback control server for a single open library."""

    def __init__(
        self,
        lib_path: str,
        library_uuid: str,
        *,
        dispatcher,
        status_provider=None,
        notify_callback=None,
        app_version: str = "",
    ):
        self.lib_path = str(lib_path)
        self.library_uuid = str(library_uuid)
        self.dispatcher = dispatcher
        self.status_provider = status_provider or (lambda: {"busy": False})
        self.notify_callback = notify_callback
        self.app_version = app_version
        self.token = secrets.token_hex(32)
        self.host = "127.0.0.1"
        self.port: int = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> int:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002 - stdlib signature
                return

            def _send_json(self, code: int, obj: dict):
                self.close_connection = True
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _drain_body(self, length: int) -> None:
                # Drain bounded incoming payloads before returning 4xx so Windows
                # Winsock does not emit TCP RST while the client reads the response.
                if 0 < length <= 4 * MAX_IPC_BODY_BYTES:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)

            def _auth(self, content_length: int = 0) -> bool:
                expected_host = f"{owner.host}:{owner.port}"
                err = validate_ipc_request(
                    self.headers,
                    expected_host,
                    owner.token,
                    owner.library_uuid,
                    content_length,
                )
                if err is not None:
                    self._drain_body(content_length)
                    self._send_json(err[0], {"ok": False, "error": "AuthError", "message": err[1]})
                    return False
                return True

            def _read_json_body(self) -> dict | None:
                raw_len = self.headers.get("Content-Length")
                try:
                    length = int(raw_len) if raw_len is not None else 0
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "BadRequest", "message": "Invalid Content-Length"})
                    return None
                if not self._auth(length):
                    return None
                data = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    parsed = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeError):
                    self._send_json(400, {"ok": False, "error": "BadRequest", "message": "Invalid JSON body"})
                    return None
                if not isinstance(parsed, dict):
                    self._send_json(400, {"ok": False, "error": "BadRequest", "message": "JSON body must be object"})
                    return None
                return parsed

            def do_GET(self):
                if not self._auth(0):
                    return
                if self.path == "/v1/ping":
                    status = owner.status_provider() or {}
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "library_uuid": owner.library_uuid,
                            "pid": os.getpid(),
                            **status,
                        },
                    )
                    return
                self._send_json(404, {"ok": False, "error": "NotFound", "message": "Unknown endpoint"})

            def do_POST(self):
                body = self._read_json_body()
                if body is None:
                    return
                if self.path == "/v1/notify":
                    event = str(body.get("event") or "")
                    payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
                    if owner.notify_callback is not None:
                        owner.notify_callback(event, payload)
                    self._send_json(200, {"ok": True})
                    return
                if self.path == "/v1/execute":
                    action = body.get("action")
                    params = body.get("params") if isinstance(body.get("params"), dict) else {}
                    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
                        self._send_json(
                            400,
                            {"ok": False, "error": "ValueError", "message": f"Unsupported action: {action!r}"},
                        )
                        return
                    try:
                        res = owner.dispatcher(action, params)
                        self._send_json(200, {"ok": True, "result": res})
                    except WriteConflict as exc:
                        self._send_json(409, {"ok": False, "error": "WriteConflict", "message": str(exc)})
                    except IpcBusyError as exc:
                        self._send_json(409, {"ok": False, "error": "gui_busy", "message": str(exc)})
                    except IpcUnavailableError as exc:
                        self._send_json(503, {"ok": False, "error": "gui_unavailable", "message": str(exc)})
                    except KeyError as exc:
                        self._send_json(404, {"ok": False, "error": "KeyError", "message": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": "ValueError", "message": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": type(exc).__name__, "message": str(exc)})
                    return
                self._send_json(404, {"ok": False, "error": "NotFound", "message": "Unknown endpoint"})

        class _Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = False

        with self._lock:
            if self._httpd is not None:
                return self.port
            httpd = _Server((self.host, 0), _Handler)
            self._httpd = httpd
            self.port = int(httpd.server_address[1])
            write_discovery(
                self.lib_path,
                self.library_uuid,
                self.host,
                self.port,
                self.token,
                app_version=self.app_version,
            )
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="gp2-local-ipc",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return self.port

    def stop(self) -> None:
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        remove_discovery(self.lib_path, expected_token=self.token)


class IpcClient:
    """Direct loopback HTTP client that intentionally bypasses system HTTP proxies."""

    @staticmethod
    def _request(
        info: dict,
        expected_uuid: str,
        method: str,
        path: str,
        body_obj: dict | None = None,
        *,
        timeout: float = 5.0,
    ) -> tuple[int, dict]:
        host = str(info["host"])
        port = int(info["port"])
        token = str(info["token"])
        headers = {
            "Host": f"{host}:{port}",
            "Authorization": f"Bearer {token}",
            "X-GalPanel-Library-UUID": str(expected_uuid),
            "Connection": "close",
        }
        payload = None
        if body_obj is not None:
            payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
            headers["Content-Length"] = str(len(payload))
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except (ValueError, UnicodeError):
                parsed = {}
            return int(resp.status), parsed if isinstance(parsed, dict) else {}
        finally:
            conn.close()

    @classmethod
    def ping(cls, info: dict, expected_uuid: str, timeout: float = 0.8) -> dict | None:
        try:
            status, data = cls._request(info, expected_uuid, "GET", "/v1/ping", timeout=timeout)
        except (OSError, http.client.HTTPException, ValueError):
            return None
        if status == 200 and data.get("ok") and data.get("library_uuid") == expected_uuid:
            return data
        return None

    @classmethod
    def execute(
        cls,
        info: dict,
        expected_uuid: str,
        action: str,
        params: dict,
        timeout: float = 320.0,
    ) -> dict:
        status, data = cls._request(
            info,
            expected_uuid,
            "POST",
            "/v1/execute",
            {"action": action, "params": params},
            timeout=timeout,
        )
        if status == 200 and data.get("ok"):
            return data.get("result") or {}
        err_type = str(data.get("error") or f"HTTP{status}")
        msg = str(data.get("message") or f"IPC failed with HTTP {status}")
        raise IpcRemoteError(status, err_type, msg)

    @classmethod
    def notify(
        cls,
        info: dict,
        expected_uuid: str,
        event: str,
        payload: dict | None = None,
        timeout: float = 1.0,
    ) -> bool:
        try:
            status, data = cls._request(
                info,
                expected_uuid,
                "POST",
                "/v1/notify",
                {"event": event, "payload": payload or {}},
                timeout=timeout,
            )
            return status == 200 and bool(data.get("ok"))
        except (OSError, http.client.HTTPException, ValueError):
            return False


class WriteRouter:
    """Routes Tier-1 writes to live GUI via Local IPC, or falls back to Core lock."""

    def __init__(self, lib_path: str, library_uuid: str):
        self.lib_path = str(lib_path)
        self.library_uuid = str(library_uuid)

    def is_gui_online(self, timeout: float = 0.8) -> bool:
        info = read_discovery(self.lib_path)
        if not info or info.get("library_uuid") != self.library_uuid:
            return False
        return IpcClient.ping(info, self.library_uuid, timeout=timeout) is not None

    def notify_gui(self, event: str, payload: dict | None = None) -> bool:
        info = read_discovery(self.lib_path)
        if not info or info.get("library_uuid") != self.library_uuid:
            return False
        return IpcClient.notify(info, self.library_uuid, event, payload)

    def execute_action(self, action: str, params: dict) -> dict:
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f"Unsupported write action: {action!r}")

        info = read_discovery(self.lib_path)
        if info is not None and info.get("library_uuid") == self.library_uuid:
            if IpcClient.ping(info, self.library_uuid, timeout=0.8) is not None:
                try:
                    res = IpcClient.execute(info, self.library_uuid, action, params, timeout=320.0)
                    return {**res, "via": "gui_ipc"}
                except IpcRemoteError as exc:
                    if exc.error_type == "WriteConflict":
                        raise WriteConflict(exc.args[0]) from None
                    if exc.error_type == "gui_busy":
                        raise IpcBusyError(exc.args[0]) from None
                    if exc.error_type == "gui_unavailable":
                        raise IpcUnavailableError(exc.args[0]) from None
                    if exc.error_type == "KeyError" or exc.status == 404:
                        raise KeyError(exc.args[0]) from None
                    if exc.error_type == "ValueError" or exc.status == 400:
                        raise ValueError(exc.args[0]) from None
                    raise
                except (OSError, http.client.HTTPException):
                    # GUI died mid-flight; attempt direct lock fallback below.
                    pass

        try:
            with store.open_library(self.lib_path, readonly=False) as lib:
                if lib.uuid != self.library_uuid:
                    raise ValueError("Library UUID mismatch")
                if info is not None:
                    remove_discovery(self.lib_path, expected_token=info.get("token"))
                res = execute_core_action(lib, action, params, via="direct_core")
                return {**res, "via": "direct_core"}
        except LibraryLocked as exc:
            raise LibraryLocked(
                "库正被 GUI（只读/旧版）或其他进程占锁，无法直写；请改用提案队列工具（propose_*）或稍后再试"
            ) from exc
