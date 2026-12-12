"""Synthetic subprocess backend for MCP stdio protocol tests."""

from __future__ import annotations

from typing import Any
import sys

from uit_mcp.auth_providers import TokenAuthProvider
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


if __name__ == "__main__":
    print("synthetic MCP fixture starting", file=sys.stderr, flush=True)
    build_mcp_server(
        settings=Settings(base_url="https://courses.example.test"),
        moodle=SyntheticMoodle(),  # type: ignore[arg-type]
        auth=TokenAuthProvider("synthetic-only"),
    ).run("stdio")
    print("synthetic MCP fixture stopped", file=sys.stderr, flush=True)
