from __future__ import annotations

from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from uit_mcp.browser_deadlines import (
    BrowserDeadlineService,
    BrowserExtractionError,
    parse_timeline_html,
)
from uit_mcp.config import Settings
from uit_mcp.mcp_server import build_mcp_server

FIXTURE = Path(__file__).parent / "fixtures" / "timeline.html"


def test_timeline_parser_normalizes_and_deduplicates_visible_assignment_events() -> None:
    deadlines = parse_timeline_html(FIXTURE.read_text(encoding="utf-8"), base_url="https://courses.example.test")
    assert [item.title for item in deadlines] == ["Lab 1", "Essay"]
    assert deadlines[0].course_name == "Operating Systems"
    assert deadlines[0].due_at_display == "Thursday, 17 December 2026 00:00"
    assert deadlines[0].timezone is None
    assert deadlines[0].activity_type == "assignment"
    assert deadlines[0].submission_status == "unknown"
    assert deadlines[0].source_url.endswith("/mod/assign/view.php?id=101")


def test_timeline_parser_ignores_non_assignment_and_rejects_bad_cards_or_external_links() -> None:
    html = '<div data-region="event-list-item"><a href="/mod/forum/view.php?id=2">News</a></div>'
    assert parse_timeline_html(html, base_url="https://courses.example.test") == []
    malformed = '<div data-region="event-list-item"><a href="/mod/assign/view.php?id=1">Missing</a><small>Assignment is due · Course</small></div>'
    with pytest.raises(BrowserExtractionError):
        parse_timeline_html(malformed, base_url="https://courses.example.test")
    external = FIXTURE.read_text(encoding="utf-8-sig").replace(
        "https://courses.example.test/mod/assign/view.php?id=101",
        "https://elsewhere.example/mod/assign/view.php?id=101",
    )
    with pytest.raises(BrowserExtractionError):
        parse_timeline_html(external, base_url="https://courses.example.test")


def test_timeline_parser_uses_rendered_heading_without_relying_on_html_whitespace() -> None:
    html = (
        '<div data-region="event-list-wrapper"><h4>Thursday, 17 December 2026</h4>'
        '<div data-region="event-list-item"><small>00:00</small>'
        '<h5><a href="/mod/assign/view.php?id=301" data-date="17 December 2026" '
        'aria-label="Lab activity is due on 17 December 2026, 12:00 AM">Lab</a></h5>'
        '<small>Assignment is due &#183; Course</small></div></div>'
    )
    deadline = parse_timeline_html(html, base_url="https://courses.example.test")[0]
    assert deadline.due_at_display == "Thursday, 17 December 2026 00:00"

@pytest.mark.asyncio
async def test_missing_browser_state_has_actionable_configuration_error(tmp_path: Path) -> None:
    from uit_mcp.errors import MissingConfigurationError

    service = BrowserDeadlineService(Settings(
        backend_mode="browser",
        auth_state_path=tmp_path / "missing-state.json",
        storage_root=tmp_path / "storage",
    ))
    with pytest.raises(MissingConfigurationError, match="Saved browser authentication state"):
        await service.deadlines()


class SyntheticBrowserDeadlines:
    async def deadlines(self, date_range: str = "7_days") -> list[dict[str, object]]:
        assert date_range in {"7_days", "30_days", "3_months", "6_months"}
        return [{
            "title": "Synthetic deadline",
            "course_name": "Synthetic course",
            "due_at_display": "Thursday, 17 December 2026 00:00",
            "timezone": None,
            "activity_type": "assignment",
            "source_url": "https://courses.example.test/mod/assign/view.php?id=1",
            "submission_status": "unknown",
        }]


@pytest.mark.asyncio
async def test_browser_mode_exposes_only_deadlines_without_rest_token(tmp_path: Path) -> None:
    server = build_mcp_server(
        settings=Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        browser_deadlines=SyntheticBrowserDeadlines(),  # type: ignore[arg-type]
    )
    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        assert {tool.name for tool in tools} == {"get_deadlines"}
        result = await session.call_tool("get_deadlines", {"date_range": "30_days"})
    assert result.isError is False
    assert result.structuredContent["result"][0]["submission_status"] == "unknown"


@pytest.mark.asyncio
async def test_real_browser_registry_has_public_signatures(tmp_path: Path) -> None:
    server = build_mcp_server(
        settings=Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        browser_deadlines=BrowserDeadlineService(Settings(
            base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path,
        )),
    )
    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
    assert {"get_deadlines", "list_courses", "search_courses", "get_auth_status"} <= tools.keys()
    assert "_operation" not in str(tools)





