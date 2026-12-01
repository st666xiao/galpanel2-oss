"""Proposal-based MCP server that cooperates with an open GalPanel 2 window."""
from __future__ import annotations

from .handlers import GalPanelMcpBackend
from .protocol import McpServer

__all__ = ["GalPanelMcpBackend", "McpServer"]
