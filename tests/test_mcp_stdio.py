from __future__ import annotations

import tempfile
import os
import shutil
import sys
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_real_mcp_stdio_subprocess_protocol_and_synthetic_tools() -> None:
    diagnostics = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tests.mcp_stdio_fixture"],
        cwd=ROOT,
            env={**os.environ, "UIT_MCP_BACKEND": "rest", "UIT_MOODLE_WS_TOKEN": "", "PYTHONPATH": str(ROOT / "src") + os.pathsep + str(ROOT)},
    )
    async with stdio_client(params, errlog=diagnostics) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            initialized = await session.initialize()
            assert initialized.serverInfo.name == "UIT Courses MCP"
            tools = (await session.list_tools()).tools
            by_name = {tool.name: tool for tool in tools}
            assert set(by_name) == {
                "list_enrolled_courses", "get_course_contents", "get_assignments", "get_deadlines",
                "get_announcements", "get_grades", "download_course_documents",
                "convert_resource",
            }
            assert by_name["get_assignments"].inputSchema["properties"]["course_id"]["type"] == "integer"
            assert all(tool.annotations.readOnlyHint for tool in tools if tool.name != "convert_resource")
            assert by_name["convert_resource"].annotations.readOnlyHint is False
            assert all(tool.inputSchema.get("type") == "object" for tool in tools)
            listed = await session.call_tool("list_enrolled_courses", {})
            assert listed.isError is False
            assert "Synthetic Course" in listed.structuredContent["result"][0].values()
            assignment = await session.call_tool("get_assignments", {"course_id": 41})
            assert assignment.isError is False
            assert assignment.structuredContent["result"][0]["name"] == "Synthetic assignment"
    # stdio_client closes stdin and waits for the subprocess, using its graceful shutdown path.
    diagnostics.seek(0)
    diagnostic_text = diagnostics.read().casefold()
    assert "synthetic mcp fixture starting" in diagnostic_text
    assert "synthetic mcp fixture stopped" in diagnostic_text
    diagnostics.close()


@pytest.mark.asyncio
async def test_server_entrypoint_reports_missing_auth_without_stdout_protocol_noise() -> None:
    import asyncio

    env = {key: value for key, value in os.environ.items() if key not in {"UIT_MOODLE_WS_TOKEN", "UIT_MCP_BACKEND"}}
    env["UIT_MCP_BACKEND"] = "rest"
    process = await asyncio.create_subprocess_exec(
        "uv", "run", "--no-sync", "uit-mcp-server",
        cwd=ROOT, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 2
    assert stdout == b""
    assert b"UIT_MOODLE_WS_TOKEN" in stderr


@pytest.mark.asyncio
async def test_documented_server_entrypoint_handshake_and_tool_discovery() -> None:
    diagnostics = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available on PATH")
    params = StdioServerParameters(
        command=uv,
        args=["run", "--no-sync", "uit-mcp-server"],
        cwd=ROOT,
        env={**os.environ, "UIT_MCP_BACKEND": "rest", "UIT_MOODLE_WS_TOKEN": "synthetic-not-used"},
    )
    async with stdio_client(params, errlog=diagnostics) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            initialized = await session.initialize()
            assert initialized.serverInfo.name == "UIT Courses MCP"
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert "list_enrolled_courses" in names
            assert "get_grades" in names
    diagnostics.close()


@pytest.mark.asyncio
async def test_browser_mode_stdio_subprocess_discovers_and_invokes_deadlines() -> None:
    diagnostics = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tests.mcp_stdio_fixture"],
        cwd=ROOT,
        env={
            **os.environ,
            "UIT_MCP_BACKEND": "browser",
            "UIT_MOODLE_WS_TOKEN": "",
            "PYTHONPATH": str(ROOT / "src") + os.pathsep + str(ROOT),
        },
    )
    async with stdio_client(params, errlog=diagnostics) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            initialized = await session.initialize()
            assert initialized.serverInfo.name == "UIT Courses MCP"
            tools = (await session.list_tools()).tools
            assert {tool.name for tool in tools} == {"get_deadlines"}
            schema = tools[0].inputSchema
            assert schema["properties"]["date_range"]["enum"] == ["7_days", "30_days", "3_months", "6_months"]
            result = await session.call_tool("get_deadlines", {"date_range": "30_days"})
            assert result.isError is False
            item = result.structuredContent["result"][0]
            assert item["title"] == "Lab 1"
            assert item["course_name"] == "Operating Systems"
            assert item["timezone"] is None
            assert item["submission_status"] == "unknown"
    diagnostics.close()
