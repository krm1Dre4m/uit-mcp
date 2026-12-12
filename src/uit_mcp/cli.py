"""CLI entry point for diagnostics and the local MCP server."""

from __future__ import annotations

import argparse
import json

from .config import Settings, redact_text
from .mcp_server import run_server
from .probe import run_probe


def main() -> None:
    parser = argparse.ArgumentParser(description="UIT Courses MCP utilities")
    parser.add_argument("command", choices=("probe", "serve"), nargs="?", default="probe")
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.command == "serve":
        run_server(settings)
    else:
        for result in run_probe(settings):
            print(json.dumps({"name": result.name, "ok": result.ok, "status_code": result.status_code, "detail": redact_text(result.detail)}, ensure_ascii=False))
