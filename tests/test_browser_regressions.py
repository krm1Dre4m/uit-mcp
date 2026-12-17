from __future__ import annotations

from pathlib import Path
import re

import pytest

from uit_mcp.browser_deadlines import (
    BrowserDeadlineService,
    BrowserExtractionError,
    _course_from_row,
    _forum_activity_url,
    _timeline_filter_active,
    parse_timeline_html,
)
from uit_mcp.config import Settings


class _Locator:
    def __init__(self, *, count: int = 0, text: str = "", rows: list[dict[str, object]] | None = None) -> None:
        self._count = count
        self._text = text
        self._rows = rows or []

    def nth(self, _index: int) -> "_Locator":
        return self

    @property
    def first(self) -> "_Locator":
        return self

    async def count(self) -> int:
        return self._count

    async def get_attribute(self, _name: str) -> str | None:
        return ""

    async def inner_text(self) -> str:
        return self._text

    async def input_value(self) -> str:
        return ""

    async def is_visible(self) -> bool:
        return True

    async def fill(self, _value: str) -> None:
        return None

    async def click(self) -> None:
        return None

    async def evaluate_all(self, _script: str) -> list[dict[str, object]]:
        return self._rows


class _CoursesPage:
    def __init__(self, rows: list[dict[str, object]], body: str = "Course overview") -> None:
        self.url = "https://courses.example.test/"
        self.rows = rows
        self.body = body
        self.redirect = False

    async def goto(self, url: str, **_: object) -> None:
        self.url = "https://courses.example.test/login/index.php" if self.redirect else url

    def locator(self, selector: str) -> _Locator:
        if selector == "body":
            return _Locator(count=1, text=self.body)
        if "logout" in selector:
            return _Locator(count=1)
        if "course/view.php" in selector:
            return _Locator(rows=self.rows)
        if "pagination" in selector or "paging-bar" in selector:
            return _Locator(rows=[])
        return _Locator()

    async def wait_for_function(self, *_args: object, **_kwargs: object) -> None:
        return None


def test_course_card_rows_accept_relative_links_and_reject_non_course_links() -> None:
    course = _course_from_row(
        {"href": "/course/view.php?id=42", "name": "  CS 115  "},
        base_url="https://courses.example.test",
    )
    assert course is not None
    assert course.id == 42
    assert course.full_name == "CS 115"
    assert _course_from_row(
        {"href": "https://elsewhere.example/course/view.php?id=42", "name": "Private"},
        base_url="https://courses.example.test",
    ) is None


def test_forum_activity_url_uses_same_origin_course_link() -> None:
    assert _forum_activity_url(
        "https://courses.example.test",
        ["https://courses.example.test/mod/forum/view.php?id=71017", "https://elsewhere.test/mod/forum/view.php?id=1"],
    ) == "https://courses.example.test/mod/forum/view.php?id=71017"
    assert _forum_activity_url("https://courses.example.test", ["/course/view.php?id=7101"]) is None


def test_timeline_filter_selection_is_idempotent_for_active_value() -> None:
    assert _timeline_filter_active(
        button_text="Filter timeline by date",
        button_value="next7days",
        active_option_count=0,
        label="Next 7 days",
        value="next7days",
    )
    assert _timeline_filter_active(
        button_text="Next 30 days",
        button_value="",
        active_option_count=0,
        label="Next 30 days",
        value="next30days",
    )


@pytest.mark.asyncio
async def test_courses_extract_rendered_course_rows(tmp_path: Path) -> None:
    html = (Path(__file__).parent / "fixtures" / "uit_course_overview.html").read_text(encoding="utf-8")
    rows = [{"href": href, "name": name} for href, name in re.findall(
        r'<a href="([^"]+course/view\.php\?id=\d+)">([^<]+)</a>', html
    )]
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_CoursesPage(rows),  # type: ignore[arg-type]
    )
    courses = await service.courses()
    assert [(course.id, course.full_name) for course in courses] == [(101, "Course A"), (202, "Course B")]


def test_timeline_fixture_matches_observed_filter_contract() -> None:
    fixture = (Path(__file__).parent / "fixtures" / "uit_timeline_controls.html").read_text(encoding="utf-8")
    deadlines = parse_timeline_html(fixture, base_url="https://courses.example.test")
    assert len(deadlines) == 1


@pytest.mark.asyncio
async def test_courses_raise_when_rendered_page_has_no_cards_or_empty_state(tmp_path: Path) -> None:
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_CoursesPage([]),  # type: ignore[arg-type]
    )
    with pytest.raises(BrowserExtractionError, match="rendered no course cards"):
        await service.courses()


@pytest.mark.asyncio
async def test_auth_status_checks_live_dashboard_instead_of_state_file(tmp_path: Path) -> None:
    page = _CoursesPage([])
    service = BrowserDeadlineService(
        Settings(
            base_url="https://courses.example.test",
            backend_mode="browser",
            auth_state_path=tmp_path / "missing-state.json",
            storage_root=tmp_path,
        ),
        page=page,  # type: ignore[arg-type]
    )
    assert await service.authentication_status() is True
    page.redirect = True
    assert await service.authentication_status() is False
