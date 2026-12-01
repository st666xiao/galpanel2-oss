"""Zero-dependency JSON-RPC 2.0 stdio MCP server protocol loop."""
from __future__ import annotations

import json
import sys
from typing import BinaryIO

from galpanel2 import __version__
from . import sanitize
from .handlers import GalPanelMcpBackend, ResourceNotFoundError

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")


def _rpc_result(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id, code: int, message: str, data=None) -> dict:
    err: dict = {"code": int(code), "message": sanitize.scrub_text(message)}
    if data is not None:
        err["data"] = sanitize.sanitize_value(data)
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


class McpServer:
    """Line-delimited JSON-RPC 2.0 MCP server over stdio streams."""

    def __init__(self, backend: GalPanelMcpBackend):
        self.backend = backend

    def handle_message(self, msg: dict) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(msg.get("id"), -32600, "Missing method")

        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            return _rpc_error(req_id, -32602, "params must be an object") if has_id else None
        params = params or {}

        # Notifications have no "id" and must never produce a JSON-RPC response.
        if not has_id:
            return None

        try:
            if method == "initialize":
                requested = params.get("protocolVersion")
                negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
                return _rpc_result(
                    req_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {
                            "name": "galpanel2",
                            "title": "蔵書帖 · GalPanel 2 MCP",
                            "version": __version__,
                        },
                    },
                )

            if method == "ping":
                return _rpc_result(req_id, {})

            if method == "tools/list":
                return _rpc_result(req_id, {"tools": self.backend.list_tools()})

            if method == "tools/call":
                tool_name = params.get("name")
                if not isinstance(tool_name, str) or not tool_name:
                    return _rpc_error(req_id, -32602, "tools/call requires non-empty 'name'")
                result = self.backend.call_tool(tool_name, params.get("arguments"))
                return _rpc_result(req_id, result)

            if method == "resources/list":
                return _rpc_result(req_id, {"resources": self.backend.list_resources()})

            if method == "resources/templates/list":
                return _rpc_result(req_id, {"resourceTemplates": self.backend.list_resource_templates()})

            if method == "resources/read":
                uri = params.get("uri")
                if not isinstance(uri, str) or not uri:
                    return _rpc_error(req_id, -32602, "resources/read requires 'uri'")
                try:
                    return _rpc_result(req_id, self.backend.read_resource(uri))
                except ResourceNotFoundError as exc:
                    return _rpc_error(req_id, -32002, str(exc), {"uri": uri})

            return _rpc_error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            return _rpc_error(req_id, -32603, f"Internal error: {exc}")

    def serve_streams(self, infile: BinaryIO, outfile: BinaryIO) -> int:
        while True:
            raw_line = infile.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError as exc:
                resp = _rpc_error(None, -32700, f"Parse error: {exc}")
            else:
                resp = self.handle_message(msg)
            if resp is not None:
                encoded = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                outfile.write(encoded)
                outfile.flush()
        return 0


def run_stdio(backend: GalPanelMcpBackend) -> int:
    return McpServer(backend).serve_streams(sys.stdin.buffer, sys.stdout.buffer)
