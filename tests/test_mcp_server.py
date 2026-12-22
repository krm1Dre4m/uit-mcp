from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from uit_mcp.auth_providers import TokenAuthProvider
from uit_mcp.config import Settings
from uit_mcp.mcp_server import build_mcp_server


class MockMoodle:
    base_url = "https://courses.example.test"

    async def call(self, function: str, params: dict[str, Any] | None = None) -> Any:
        if function == "core_enrol_get_users_courses":
            return [{"id": 10, "fullname": "Course", "shortname": "C"}]
        if function == "mod_assign_get_assignments":
            return {"courses": [{"id": 10, "assignments": [{"id": 4, "name": "Essay"}]}]}
        return []


@pytest.mark.asyncio
async def test_mcp_sdk_in_memory_transport_lists_only_specific_read_tools(tmp_path: Path) -> None:
    moodle = MockMoodle()
    server = build_mcp_server(
        settings=Settings(base_url="https://courses.example.test", backend_mode="rest", storage_root=tmp_path / "storage"),
        moodle=moodle,  # type: ignore[arg-type]
        auth=TokenAuthProvider("synthetic-test-token"),
    )
    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        names = {tool.name for tool in tools}
        assert names == {
            "list_enrolled_courses", "get_course_contents", "get_assignments", "get_deadlines",
            "get_announcements", "get_grades", "download_course_documents",
            "convert_resource",
        }
        assert all(tool.annotations.readOnlyHint is True for tool in tools if tool.name != "convert_resource")
        conversion = next(tool for tool in tools if tool.name == "convert_resource")
        assert conversion.annotations.readOnlyHint is False
        assert conversion.annotations.destructiveHint is False
        result = await session.call_tool("get_assignments", {"course_id": 10})
    assert result.isError is False
    assert result.structuredContent == {"result": [{"id": 4, "course_id": 10, "name": "Essay", "intro": None, "due_at": None, "cutoff_at": None, "no_submissions": None, "grading_due_at": None}]}


@pytest.mark.asyncio
async def test_mcp_tool_rejects_non_enrolled_course_cleanly(tmp_path: Path) -> None:
    class EmptyMoodle:
        base_url = "https://courses.example.test"

        async def call(self, function: str, params: dict[str, Any] | None = None) -> Any:
            return []

    server = build_mcp_server(
        settings=Settings(base_url="https://courses.example.test", backend_mode="rest", storage_root=tmp_path / "storage"),
        moodle=EmptyMoodle(),  # type: ignore[arg-type]
        auth=TokenAuthProvider("synthetic-test-token"),
    )
    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        result = await session.call_tool("get_grades", {"course_id": 99})
    assert result.isError is True
    assert "unavailable" in result.content[0].text.casefold()
