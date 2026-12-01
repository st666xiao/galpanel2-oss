"""CLI entrypoint for ``python -m galpanel2.mcp_live``."""
from __future__ import annotations

import argparse
import os
import sys

from .handlers import GalPanelMcpBackend, WRITE_POLICIES
from .protocol import run_stdio


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m galpanel2.mcp_live",
        description="GalPanel 2 (蔵書帖) stdio MCP Server",
    )
    ap.add_argument(
        "--library",
        default=os.environ.get("GALPANEL2_LIBRARY"),
        help="Path to .galdb library file (or set GALPANEL2_LIBRARY)",
    )
    ap.add_argument(
        "--write-policy",
        choices=WRITE_POLICIES,
        default="tiered",
        help="tiered (default): Tier 1 direct + Tier 2/3 proposals; propose_only: all proposals; ro: read-only",
    )
    ap.add_argument(
        "--allow-network",
        action="store_true",
        help="Allow external site lookups (DLsite/VNDB/Bangumi/Steam/F95zone)",
    )
    ap.add_argument(
        "--client-name",
        default="mcp",
        help="Source client identifier recorded in submitted proposals",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    # Frozen exes ignore PYTHONUTF8; non-UTF-8 consoles would crash on --help and error text.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.library:
        ap.error("--library (or GALPANEL2_LIBRARY environment variable) is required")
    backend = GalPanelMcpBackend(
        args.library,
        write_policy=args.write_policy,
        allow_network=args.allow_network,
        source_client=args.client_name,
    )
    return run_stdio(backend)


if __name__ == "__main__":
    raise SystemExit(main())
