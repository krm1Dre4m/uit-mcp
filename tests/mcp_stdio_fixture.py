"""Synthetic subprocess backend for MCP stdio protocol tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from uit_mcp.auth_providers import TokenAuthProvider
from uit_mcp.browser_deadlines import BrowserDeadline, parse_timeline_html
from uit_mcp.config import Settings
from uit_mcp.mcp_server import build_mcp_server


class SyntheticMoodle:
    base_url = "https://courses.example.test"

    async def call(self, function: str, params: dict[str, Any] | None = None) -> Any:
        if function == "core_enrol_get_users_courses":
            return [{"id": 41, "fullname": "Synthetic Course", "shortname": "SYN"}]
        if function == "mod_assign_get_assignments":
            return {"courses": [{"id": 41, "assignments": [{"id": 8, "name": "Synthetic assignment"}]}]}
        if function == "core_course_get_contents":
            return [{"id": 1, "name": "Week 1", "modules": []}]
        return []


class SyntheticBrowserDeadlines:
    async def aclose(self) -> None:
        pass

    async def deadlines(self, date_range: str = "7_days") -> list[BrowserDeadline]:
        if date_range not in {"7_days", "30_days", "3_months", "6_months"}:
            raise ValueError("unsupported test date range")
        fixture = Path(__file__).parent / "fixtures" / "timeline.html"
        return parse_timeline_html(fixture.read_text(encoding="utf-8-sig"), base_url="https://courses.example.test")


if __name__ == "__main__":
    print("synthetic MCP fixture starting", file=sys.stderr, flush=True)
    browser_mode = os.environ.get("UIT_MCP_BACKEND") == "browser"
    settings = Settings(base_url="https://courses.example.test", backend_mode="browser" if browser_mode else "rest")
    options: dict[str, Any] = {}
    if browser_mode:
        options["browser_deadlines"] = SyntheticBrowserDeadlines()
    else:
        options.update(moodle=SyntheticMoodle(), auth=TokenAuthProvider("synthetic-only"))
    build_mcp_server(settings=settings, **options).run("stdio")
    print("synthetic MCP fixture stopped", file=sys.stderr, flush=True)
