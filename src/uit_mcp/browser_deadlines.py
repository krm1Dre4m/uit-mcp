from __future__ import annotations

import asyncio
import hashlib
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field
from playwright.async_api import Browser, BrowserContext, Error as PlaywrightError, Page, Playwright, TimeoutError as PlaywrightTimeoutError, async_playwright

from .config import Settings
from .course_models import Course, CourseModule, CourseSection, ResourceMetadata
from .document_storage import DocumentStorage
from .document_service import DocumentService
from .errors import (
    AuthenticationError,
    MissingConfigurationError,
    MoodleClientError,
    ResponseFormatError,
)

BrowserDateRange = Literal["7_days", "30_days", "3_months", "6_months"]
_DATE_FILTERS: dict[str, str] = {
    "7_days": "Next 7 days",
    "30_days": "Next 30 days",
    "3_months": "Next 3 months",
    "6_months": "Next 6 months",
}
_DATE_FILTER_VALUES: dict[str, str] = {
    "7_days": "next7days",
    "30_days": "next30days",
    "3_months": "next3months",
    "6_months": "next6months",
}


def _course_from_row(row: dict[str, object], *, base_url: str) -> Course | None:
    """Normalize one course card/link returned by the rendered page."""
    href = row.get("href")
    if not isinstance(href, str) or not href:
        return None
    parsed = urlsplit(urljoin(base_url.rstrip("/") + "/", href))
    values = parse_qs(parsed.query).get("id", [])
    if (
        parsed.scheme != "https"
        or parsed.netloc != urlsplit(base_url).netloc
        or parsed.path != "/course/view.php"
        or len(values) != 1
        or not values[0].isdigit()
        or int(values[0]) <= 0
    ):
        return None
    name = " ".join(str(row.get("name", "")).split())
    if not name:
        return None
    return Course(id=int(values[0]), full_name=name, short_name=name)


def _timeline_filter_active(
    *, button_text: str, button_value: str, active_option_count: int, label: str, value: str
) -> bool:
    """Return whether Moodle already has the requested timeline filter."""
    return bool(active_option_count) or label.casefold() in button_text.casefold() or value == button_value


class BrowserDeadline(BaseModel):
    """A deadline as displayed by Moodle's authenticated dashboard."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(min_length=1)
    course_name: str = Field(min_length=1)
    due_at_display: str = Field(min_length=1)
    timezone: None = None
    activity_type: Literal["assignment"] = "assignment"
    source_url: str = Field(min_length=1)
    submission_status: Literal["unknown"] = "unknown"


class BrowserDeadlineError(MoodleClientError):
    """Base error for the browser-backed deadline adapter."""


class BrowserSessionExpiredError(AuthenticationError, BrowserDeadlineError):
    pass


class BrowserRenderingError(BrowserDeadlineError):
    pass


class BrowserExtractionError(BrowserDeadlineError, ResponseFormatError):
    pass


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str]
    parent: _Node | None = None
    children: list[_Node | str] = field(default_factory=list)

    def text(self) -> str:
        return "".join(child if isinstance(child, str) else child.text() for child in self.children)


class _HTMLTree(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {})
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag.casefold(), {key: value or "" for key, value in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag.casefold() not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if self.stack[-1].tag == tag.casefold():
            self.stack.pop()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)


def _descendants(node: _Node, tag: str | None = None) -> list[_Node]:
    result: list[_Node] = []
    for child in node.children:
        if isinstance(child, _Node):
            if tag is None or child.tag == tag:
                result.append(child)
            result.extend(_descendants(child, tag))
    return result


def _region(node: _Node, value: str) -> bool:
    return node.attrs.get("data-region") == value


def _clean_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _sort_datetime(aria_label: str, date_text: str, time_text: str) -> datetime:
    marker = " is due on "
    if marker in aria_label:
        candidate = aria_label.split(marker, 1)[1].strip()
        for fmt in ("%d %B %Y, %I:%M %p", "%d %B %Y, %H:%M"):
            try:
                return datetime.strptime(candidate, fmt)
            except ValueError:
                pass
    date_text = date_text.removesuffix(",")
    for fmt in ("%A, %d %B %Y", "%d %B %Y"):
        try:
            date = datetime.strptime(date_text, fmt)
            clock = datetime.strptime(time_text, "%H:%M").time()
            return datetime.combine(date.date(), clock)
        except ValueError:
            pass
    raise BrowserExtractionError("Moodle displayed an unsupported deadline date format")


def _source_url(base_url: str, href: str) -> str:
    url = urljoin(base_url.rstrip("/") + "/", href)
    parts = urlsplit(url)
    base = urlsplit(base_url)
    query = parse_qs(parts.query)
    assignment_ids = query.get("id", [])
    if (
        parts.scheme != "https"
        or parts.netloc != base.netloc
        or parts.path != "/mod/assign/view.php"
        or len(assignment_ids) != 1
        or not assignment_ids[0].isdigit()
        or parts.fragment
    ):
        raise BrowserExtractionError("Moodle returned an unexpected assignment link")
    return urlunsplit((base.scheme, base.netloc, parts.path, f"id={assignment_ids[0]}", ""))


def _forum_activity_url(base_url: str, hrefs: list[str]) -> str | None:
    """Select the first same-origin forum activity link from a course page."""
    origin = urlsplit(base_url)
    for href in hrefs:
        candidate = urlsplit(urljoin(base_url.rstrip("/") + "/", href))
        forum_ids = parse_qs(candidate.query).get("id", [])
        if (
            candidate.scheme == "https"
            and candidate.netloc == origin.netloc
            and candidate.path == "/mod/forum/view.php"
            and len(forum_ids) == 1
            and forum_ids[0].isdigit()
            and int(forum_ids[0]) > 0
        ):
            return urlunsplit((origin.scheme, origin.netloc, candidate.path, f"id={forum_ids[0]}", ""))
    return None


def parse_timeline_html(html: str, *, base_url: str) -> list[BrowserDeadline]:
    """Extract visible assignment-due cards from sanitized Moodle timeline HTML."""
    parser = _HTMLTree()
    parser.feed(html)
    events = [node for node in _descendants(parser.root) if _region(node, "event-list-item")]
    result: list[tuple[datetime, BrowserDeadline]] = []
    seen: set[tuple[str, str, str]] = set()
    for event in events:
        links = [node for node in _descendants(event, "a") if "/mod/assign/view.php" in node.attrs.get("href", "")]
        if not links:
            continue
        link = links[0]
        descriptions = [node.text().strip() for node in _descendants(event, "small") if node.text().strip()]
        description = next((item for item in descriptions if "assignment is due" in item.casefold()), None)
        if description is None:
            continue
        course_parts = [part.strip() for part in re.split(r"\s+(?:\u00b7|&middot;)\s+", description, maxsplit=1)]
        if len(course_parts) != 2 or not course_parts[1]:
            raise BrowserExtractionError("Moodle assignment deadline did not include a course name")
        title = " ".join(link.text().split())
        if not title:
            raise BrowserExtractionError("Moodle assignment deadline did not include a title")
        wrappers: list[_Node] = []
        parent = event.parent
        while parent is not None:
            if _region(parent, "event-list-wrapper"):
                wrappers.append(parent)
                break
            parent = parent.parent
        wrapper = wrappers[0] if wrappers else None
        heading = next((node.text().strip() for node in _descendants(wrapper, "h4") if node.text().strip()), "") if wrapper else ""
        date_lines = [node.attrs["data-date"] for node in [link] if node.attrs.get("data-date")] or ([heading] if heading else [line for line in _clean_lines(wrapper.text() if wrapper else "") if not (len(line) == 5 and line[2] == ":")])
        time_text = next((node.text().strip() for node in _descendants(event, "small") if len(node.text().strip()) == 5 and node.text().strip()[2] == ":"), None)
        if not date_lines or time_text is None:
            raise BrowserExtractionError("Moodle assignment deadline did not include a displayed date and time")
        source_url = _source_url(base_url, link.attrs.get("href", ""))
        due_display = f"{heading or date_lines[0]} {time_text}"
        key = (source_url, due_display, title)
        if key in seen:
            continue
        seen.add(key)
        deadline = BrowserDeadline(
            title=title,
            course_name=course_parts[1],
            due_at_display=due_display,
            source_url=source_url,
        )
        aria = link.attrs.get("aria-label", "")
        result.append((_sort_datetime(aria, date_lines[0], time_text), deadline))
    result.sort(key=lambda item: (item[0], item[1].title, item[1].source_url))
    return [item[1] for item in result]


class BrowserDeadlineService:
    """Read assignment deadlines from Moodle's rendered dashboard timeline."""

    def __init__(self, settings: Settings, *, page: Page | None = None, storage: DocumentStorage | None = None) -> None:
        self.settings = settings
        self._page = page
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._lock = asyncio.Lock()
        self.storage = storage or DocumentStorage(settings.storage_root)

    async def start(self) -> None:
        if self._page is not None:
            return
        if not self.settings.auth_state_path.is_file():
            raise MissingConfigurationError("Saved browser authentication state was not found")
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=self.settings.headless)
            self._context = await self._browser.new_context(
                storage_state=str(self.settings.auth_state_path),
                timezone_id="Asia/Ho_Chi_Minh",
            )
            self._page = await self._context.new_page()
        except Exception:
            await self.aclose()
            raise BrowserRenderingError("browser launch or authentication-state loading failed") from None

    async def aclose(self) -> None:
        if self._context is not None:
            await self._context.close()
        if self._browser is not None:
            await self._browser.close()
        if self._playwright is not None:
            await self._playwright.stop()
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None

    async def authentication_status(self) -> bool:
        """Verify the saved state against Moodle's rendered dashboard."""
        async with self._lock:
            if self._page is None and not self.settings.auth_state_path.is_file():
                return False
            await self.start()
            assert self._page is not None
            page = self._page
            try:
                await page.goto(
                    f"{self.settings.base_url}/my/",
                    wait_until="domcontentloaded",
                    timeout=int(self.settings.timeout_seconds * 1000),
                )
            except PlaywrightTimeoutError:
                raise BrowserRenderingError("Moodle authentication check timed out") from None
            parsed = urlsplit(page.url)
            if parsed.netloc != urlsplit(self.settings.base_url).netloc:
                return False
            if "/login/" in parsed.path or "notloggedin" in ((await page.locator("body").get_attribute("class")) or ""):
                return False
            return bool(await page.locator('a[href*="logout"], a[href*="/login/logout.php"]').count())

    async def _select_all_courses_filter(self, page: Page) -> None:
        """Reset the course overview filter/search before collecting cards."""
        filter_button = page.locator('[data-region="filter"] button').first
        if await filter_button.count() and await filter_button.is_visible():
            current = " ".join((await filter_button.inner_text()).split()).casefold()
            if current == "all":
                return
        search = page.locator('input[type="search"], input[placeholder*="Search"]')
        for index in range(await search.count()):
            field = search.nth(index)
            if await field.is_visible() and await field.input_value():
                await field.fill("")
        all_options = page.locator('[data-filter="all"], [data-value="all"]')
        if not await all_options.count():
            return
        active = page.locator(
            '[data-filter="all"][aria-selected="true"], '
            '[data-filter="all"].active, [data-filter="all"].selected, '
            '[data-value="all"][aria-selected="true"], [data-value="all"].active'
        )
        if await active.count():
            return
        buttons = page.locator('[data-region="filter"] button, [data-region="course-overview"] button, button')
        opened = False
        for index in range(await buttons.count()):
            button = buttons.nth(index)
            if not await button.is_visible():
                continue
            label = " ".join((await button.inner_text()).split()).casefold()
            if label in {"all", "in progress", "future", "past", "starred", "removed from view"} or "filter" in label:
                await button.click()
                opened = True
                break
        if opened:
            try:
                await page.wait_for_function(
                    """() => [...document.querySelectorAll('[data-filter="all"], [data-value="all"]')].some(element => {
                        const style = getComputedStyle(element);
                        return style.display !== 'none' && style.visibility !== 'hidden' &&
                            element.getBoundingClientRect().width > 0;
                    })""",
                    timeout=int(self.settings.timeout_seconds * 1000),
                )
            except PlaywrightTimeoutError:
                raise BrowserRenderingError("Moodle course filter menu did not render") from None
        for index in range(await all_options.count()):
            option = all_options.nth(index)
            if await option.is_visible():
                await option.click()
                await page.wait_for_timeout(50)
                return
        visible_all = page.get_by_text("All", exact=True)
        for index in range(await visible_all.count()):
            if await visible_all.nth(index).is_visible():
                await visible_all.nth(index).click()
                return
        raise BrowserRenderingError("Moodle course filter did not expose the All option")

    async def _wait_for_course_page(self, page: Page, timeout_ms: int) -> None:
        try:
            await page.wait_for_function(
                """() => {
                    const cards = document.querySelectorAll(
                        'a[href*="/course/view.php?id="], [data-region="course-content"]'
                    );
                    const text = (document.body?.innerText || '').toLowerCase();
                    return cards.length > 0 || /no courses|no enrolled courses|no courses found|nothing to display/.test(text);
                }""",
                timeout=timeout_ms,
            )
        except PlaywrightTimeoutError:
            raise BrowserRenderingError(
                f"Moodle course page did not render cards or an explicit empty state (path={urlsplit(page.url).path})"
            ) from None

    async def _course_rows(self, page: Page) -> list[dict[str, object]]:
        return await page.locator(
            'a[href*="/course/view.php?id="], [data-course-id] a[href], [data-course-id][href], '
            '[data-courseid] a[href], [data-courseid][href]'
        ).evaluate_all(
            """elements => [...new Set(elements)].map(element => {
                const anchor = element.matches('a[href]') ? element : element.querySelector('a[href]');
                const card = element.closest('[data-course-id], [data-courseid]');
                return {
                    href: anchor?.href || '',
                    name: (anchor?.innerText || anchor?.getAttribute('aria-label') ||
                        card?.getAttribute('data-course-name') || '').trim()
                };
            })"""
        )

    async def _load_all_course_cards(self, page: Page, timeout_ms: int) -> None:
        """Drain Moodle's lazy "Show more" course pagination when present."""
        while True:
            more = page.locator(
                '[data-action="more-courses"]'
            )
            visible_index = None
            for index in range(await more.count()):
                if await more.nth(index).evaluate(
                    """element => {
                        const style = getComputedStyle(element);
                        const rect = element.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                    }"""
                ):
                    visible_index = index
                    break
            if visible_index is None:
                return
            before = await page.locator(
                'a[href*="/course/view.php?id="], [data-course-id] a[href], [data-course-id][href], '
                '[data-courseid] a[href], [data-courseid][href]'
            ).count()
            await more.nth(visible_index).click()
            try:
                await page.wait_for_function(
                    """before => {
                        const cards = document.querySelectorAll(
                            'a[href*="/course/view.php?id="], [data-course-id] a[href], [data-course-id][href], [data-courseid] a[href], [data-courseid][href]'
                        );
                        const more = [...document.querySelectorAll(
                            '[data-action="more-courses"]'
                        )].find(element => /show more/i.test(element.innerText || '') &&
                            getComputedStyle(element).display !== 'none');
                        return cards.length > before || !more;
                    }""",
                    arg=before,
                    timeout=timeout_ms,
                )
            except PlaywrightTimeoutError:
                raise BrowserRenderingError(
                    f"Moodle course pagination did not render additional cards (path={urlsplit(page.url).path})"
                ) from None

    async def _wait_timeline_stable_after_filter(self, page: Page, timeout_ms: int) -> None:
        """Wait through Moodle's empty/intermediate card states after a filter click."""
        started = time.perf_counter()
        last_signature: str | None = None
        stable_since: float | None = None
        while time.perf_counter() - started < timeout_ms / 1000:
            busy = await page.locator(
                '[data-region="timeline"] [aria-busy="true"], '
                '[data-region="timeline"] .loading, [data-region="timeline"] .spinner'
            ).count()
            text = " ".join((await page.locator('[data-region="timeline"]').inner_text()).casefold().split())
            signature = await page.locator('[data-region="timeline"] [data-region="event-list-item"]').evaluate_all(
                """cards => cards.filter(card => {
                    const style = getComputedStyle(card);
                    const rect = card.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                }).map(card => card.outerHTML).join('\\n')"""
            )
            explicit_empty = any(message in text for message in ("no events", "no upcoming events", "nothing to display"))
            elapsed = time.perf_counter() - started
            if not busy and elapsed >= 0.5 and (signature or explicit_empty):
                if signature == last_signature:
                    if stable_since is not None and time.perf_counter() - stable_since >= 0.25:
                        return
                else:
                    last_signature = signature
                    stable_since = time.perf_counter()
            await page.wait_for_timeout(100)
        raise BrowserRenderingError("Moodle timeline did not stabilize after filter selection")

    async def deadlines(self, date_range: BrowserDateRange = "7_days") -> list[BrowserDeadline]:
        filter_label = _DATE_FILTERS.get(date_range)
        if filter_label is None:
            raise ValueError("date_range must be one of 7_days, 30_days, 3_months, or 6_months")
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            started = time.perf_counter()
            stage = "navigation"

            async def fail(condition: str, *, screenshot: bool = True) -> None:
                elapsed = time.perf_counter() - started
                detail = f"{condition} (elapsed={elapsed:.2f}s)"
                print(f"browser deadlines: {detail}", file=sys.stderr, flush=True)
                if screenshot:
                    try:
                        await page.screenshot(path=str(self.settings.storage_root / "browser-deadline-failure.png"), full_page=True)
                    except Exception:
                        pass
                raise BrowserRenderingError(detail) from None

            try:
                timeout_ms = int(self.settings.timeout_seconds * 1000)
                await page.goto(f"{self.settings.base_url}/my/", wait_until="domcontentloaded", timeout=timeout_ms)
                if urlsplit(page.url).netloc != urlsplit(self.settings.base_url).netloc or "/my/" not in page.url:
                    await fail(f"unexpected navigation or redirect to {urlsplit(page.url).path}")
                if "/login/" in page.url or "notloggedin" in ((await page.locator("body").get_attribute("class")) or ""):
                    raise BrowserSessionExpiredError("Saved Moodle browser session has expired; run the interactive login utility again")
                if not await page.locator('a[href*="logout"], a[href*="/login/logout.php"]').count():
                    raise BrowserSessionExpiredError("Moodle dashboard does not show an authenticated session; run the interactive login utility again")
                # Moodle inserts the timeline shell before its controls and cards.
                # Waiting on the shell's visibility races that asynchronous render.
                stage = "timeline container"
                timeline = page.locator('[data-region="timeline"]').first
                await timeline.wait_for(state="attached", timeout=timeout_ms)
                stage = "date-range control"
                button = timeline.locator('button[aria-label*="Filter timeline"]')
                await button.wait_for(state="visible", timeout=timeout_ms)
                filter_value = _DATE_FILTER_VALUES[date_range]
                active = timeline.locator(
                    f'[data-filter="{filter_value}"][aria-selected="true"], '
                    f'[data-filter="{filter_value}"].active, '
                    f'[data-filter="{filter_value}"].selected'
                )
                button_state = await button.evaluate(
                    """button => ({
                        text: (button.innerText || '').trim(),
                        value: button.getAttribute('data-filter') || button.getAttribute('data-value') || button.getAttribute('value') || ''
                    })"""
                )
                already_active = _timeline_filter_active(
                    button_text=str(button_state["text"]),
                    button_value=str(button_state["value"]),
                    active_option_count=await active.count(),
                    label=filter_label,
                    value=filter_value,
                )
                if not already_active:
                    await button.click()
                    stage = "filter selection"
                    option = page.locator(f'a[aria-label="{filter_label} filter option"]')
                    if not await option.count():
                        option = page.get_by_text(filter_label, exact=True)
                    await option.last.wait_for(state="visible", timeout=timeout_ms)
                    await option.last.click()
                    await page.wait_for_function(
                        """label => {
                            const button = document.querySelector('[data-region="timeline"] button[aria-label*="Filter timeline"]');
                            return button && (button.innerText || '').toLowerCase().includes(label.toLowerCase());
                        }""",
                        arg=filter_label,
                        timeout=timeout_ms,
                    )
                    await self._wait_timeline_stable_after_filter(page, timeout_ms)
                # The date filter triggers an AJAX refresh.  A fixed sleep can
                # sample the empty shell and turn a successful render into a timeout.
                stage = "timeline rendering"
                await page.wait_for_function(
                    """() => {
                        const root = document.querySelector('[data-region="timeline"]');
                        if (!root) return false;
                        const busy = root.querySelector('[aria-busy="true"], .loading, .spinner');
                        const cards = [...root.querySelectorAll('[data-region="event-list-item"]')]
                            .filter(card => getComputedStyle(card).display !== 'none');
                        const text = (root.innerText || '').toLowerCase();
                        return !busy && (cards.length > 0 || /no (upcoming )?events|nothing to display/.test(text));
                    }""",
                    timeout=timeout_ms,
                )
                stage = "event cards"
                visible_cards = await page.locator('[data-region="event-list-item"]').evaluate_all(
                    """cards => cards.filter(card => {
                        const style = window.getComputedStyle(card);
                        const rect = card.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                    }).map(card => ({
                        html: card.outerHTML,
                        date: (() => {
                            const wrapper = card.closest('[data-region="event-list-wrapper"]');
                            return wrapper ? (wrapper.innerText || '').split('\\n')[0].trim() : '';
                        })()
                    }))"""
                )
                if not visible_cards:
                    timeline_text = " ".join((await timeline.inner_text()).casefold().split())
                    if any(message in timeline_text for message in ("no events", "no upcoming events", "nothing to display")):
                        return []
                    raise BrowserExtractionError("Moodle timeline rendered no recognizable event cards")
                html = "".join(
                    f'<div data-region="event-list-wrapper"><h4>{item["date"]}</h4>{item["html"]}</div>'
                    for item in visible_cards
                )
                stage = "deadline parser"
                return parse_timeline_html(html, base_url=self.settings.base_url)
            except (BrowserSessionExpiredError, BrowserExtractionError):
                raise
            except PlaywrightTimeoutError:
                await fail(f"{stage} failed")
            except BrowserRenderingError:
                raise
            except Exception as exc:
                await fail(f"{stage} failed ({type(exc).__name__})")

    async def courses(self) -> list[Course]:
        """Extract enrolled course links from Moodle's rendered course index."""
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            timeout_ms = int(self.settings.timeout_seconds * 1000)
            await page.goto(f"{self.settings.base_url}/my/courses.php", wait_until="domcontentloaded", timeout=timeout_ms)
            parsed = urlsplit(page.url)
            course_paths = {"/my/courses.php", "/my/", "/my/index.php"}
            if "/login/" in parsed.path or "notloggedin" in ((await page.locator("body").get_attribute("class")) or ""):
                raise BrowserSessionExpiredError("Saved Moodle browser session has expired; run the interactive login utility again")
            if parsed.netloc != urlsplit(self.settings.base_url).netloc or parsed.path not in course_paths:
                raise BrowserRenderingError(f"Moodle course page redirected to {parsed.path}")
            if not await page.locator('a[href*="logout"], a[href*="/login/logout.php"]').count():
                raise BrowserSessionExpiredError("Moodle course page does not show an authenticated session; run the interactive login utility again")
            await self._select_all_courses_filter(page)
            await self._wait_for_course_page(page, timeout_ms)
            await self._load_all_course_cards(page, timeout_ms)
            result: list[Course] = []
            seen: set[int] = set()
            page_urls = [page.url]
            for href in await page.locator(
                'nav.pagination a[href], a[href*="/my/courses.php?page="]'
            ).evaluate_all("links => links.map(link => link.href)"):
                candidate = urlsplit(href)
                if candidate.netloc == urlsplit(self.settings.base_url).netloc and candidate.path in course_paths:
                    page_urls.append(href)
            for target in dict.fromkeys(page_urls):
                if target != page.url:
                    await page.goto(target, wait_until="domcontentloaded", timeout=timeout_ms)
                    current = urlsplit(page.url)
                    if "/login/" in current.path:
                        raise BrowserSessionExpiredError("Saved Moodle browser session has expired; run the interactive login utility again")
                    if current.netloc != urlsplit(self.settings.base_url).netloc or current.path not in course_paths:
                        raise BrowserRenderingError(f"Moodle course page redirected to {current.path}")
                    await self._select_all_courses_filter(page)
                    await self._wait_for_course_page(page, timeout_ms)
                    await self._load_all_course_cards(page, timeout_ms)
                for row in await self._course_rows(page):
                    course = _course_from_row(row, base_url=self.settings.base_url)
                    if course is not None and course.id not in seen:
                        seen.add(course.id)
                        result.append(course)
            if not result:
                body = " ".join((await page.locator("body").inner_text()).casefold().split())
                if not any(message in body for message in ("no courses", "no enrolled courses", "no courses found", "nothing to display")):
                    link_count = await page.locator('a[href*="/course/view.php?id="]').count()
                    card_count = await page.locator('[data-course-id], [data-courseid], [data-region="course-content"]').count()
                    raise BrowserExtractionError(
                        f"Moodle course page rendered no course cards (path={urlsplit(page.url).path}, "
                        f"course_links={link_count}, course_regions={card_count})"
                    )
            return result

    async def course_contents(self, course_id: int) -> dict[str, object]:
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0:
            raise ValueError("course_id must be a positive integer")
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await page.goto(f"{self.settings.base_url}/course/view.php?id={course_id}", wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            if "/login/" in page.url:
                raise BrowserSessionExpiredError("Saved Moodle browser session has expired; run the interactive login utility again")
            raw_modules = await page.locator('li.activity, [data-for="section"] li').evaluate_all("""items => items.map((item, index) => { const a=item.querySelector('a[href]'); return {id:index+1, name:(a?.innerText||'').trim(), url:a?.href||'', type:item.className||'activity'} }).filter(x=>x.name && x.url)""")
            modules = []
            seen_urls: set[str] = set()
            for module in raw_modules:
                url = module["url"]
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                modules.append(module)
            return {"course_id": course_id, "sections": [{"number": 1, "name": "", "modules": modules}]}

    async def download_resource(self, course_id: int, resource_url: str, filename: str) -> dict[str, object]:
        """Download one same-origin Moodle activity through a browser event."""
        if not isinstance(course_id, int) or course_id <= 0 or not isinstance(resource_url, str) or not isinstance(filename, str):
            raise ValueError("course_id, resource_url, and filename are required")
        target = urlsplit(urljoin(self.settings.base_url + "/", resource_url))
        origin = urlsplit(self.settings.base_url)
        if target.scheme != "https" or target.netloc != origin.netloc or not target.path:
            raise BrowserExtractionError("resource download must remain on the configured Moodle origin")
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            course = Course(id=course_id, full_name=f"course-{course_id}", short_name=f"course-{course_id}")
            section = CourseSection(id=course_id, number=1, name="Browser resources")
            module_id = int.from_bytes(hashlib.sha256(target.path.encode()).digest()[:4], "big") or 1
            module = CourseModule(id=module_id, name=filename, module_type="resource", activity_type="resource")
            resource = ResourceMetadata(filename=filename, resource_type="browser", source_module_id=module_id)
            manifest = self.storage.load_manifest(course_id)
            destination = self.storage.destination_for(course, section, module, resource, manifest)
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(f".{destination.name}.download")
            async with page.expect_download(timeout=int(self.settings.timeout_seconds * 1000)) as event:
                try:
                    await page.goto(urlunsplit((target.scheme, target.netloc, target.path, target.query, "")), wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
                except PlaywrightError as error:
                    if "Download is starting" not in str(error):
                        raise
            download = await event.value
            final = urlsplit(page.url)
            if "/login/" in page.url:
                raise BrowserSessionExpiredError("Saved Moodle browser session has expired; run the interactive login utility again")
            if final.scheme != "https" or final.netloc != origin.netloc:
                raise BrowserExtractionError("Moodle resource redirected away from the configured origin")
            await download.save_as(temporary)
            size = temporary.stat().st_size
            if size > 50 * 1024 * 1024:
                temporary.unlink(missing_ok=True)
                raise BrowserRenderingError("download exceeded the browser file-size limit")
            temporary.replace(destination)
            entry = self.storage.entry_for(course, section, module, resource, destination, status="downloaded", sha256=self.storage.sha256(destination))
            manifest.entries[resource.source_identity] = entry
            self.storage.save_manifest(manifest)
            relative_path = destination.relative_to(self.storage.root).as_posix()
            return {"course_id": course_id, "filename": resource.filename, "local_path": relative_path, "size": size, "sha256": entry.downloaded_file_sha256}

    def read_resource(self, relative_path: str) -> dict[str, object]:
        return DocumentService(None, self.storage).read_stored(relative_path)  # type: ignore[arg-type]

    async def assignment(self, assignment_url: str) -> dict[str, object]:
        target = urlsplit(urljoin(self.settings.base_url + "/", assignment_url))
        origin = urlsplit(self.settings.base_url)
        if target.scheme != "https" or target.netloc != origin.netloc or "/mod/assign/" not in target.path:
            raise BrowserExtractionError("assignment URL must remain on the configured Moodle origin")
        async with self._lock:
            await self.start()
            assert self._page is not None
            await self._page.goto(urlunsplit((target.scheme, target.netloc, target.path, target.query, "")), wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            if "/login/" in self._page.url:
                raise BrowserSessionExpiredError("Saved Moodle browser session has expired; run the interactive login utility again")
            title = " ".join((await self._page.locator("h1").first.inner_text()).split()) if await self._page.locator("h1").count() else ""
            text = " ".join((await self._page.locator("body").inner_text()).split())
            attachments = await self._page.locator('a[href*="/pluginfile.php/"]').evaluate_all("links => links.map(a => ({name:(a.innerText||'').trim(), url:a.href}))")
            lowered = text.casefold()
            status = "submitted" if "submitted for grading" in lowered else "draft" if "draft" in lowered and "submission" in lowered else "not_submitted"
            return {"title": title, "instructions": text[:200_000], "attachments": attachments, "submission_status": status}

    async def academic_page(self, path: str, *, course_id: int | None = None) -> dict[str, object]:
        """Extract bounded rendered academic information from a same-origin page."""
        if not path.startswith("/") or ".." in path:
            raise BrowserExtractionError("academic page path is invalid")
        query = f"?id={course_id}" if course_id is not None else ""
        async with self._lock:
            await self.start()
            assert self._page is not None
            target = f"{self.settings.base_url}{path}{query}"
            if path == "/mod/forum/index.php" and course_id is not None:
                await self._page.goto(
                    f"{self.settings.base_url}/course/view.php?id={course_id}",
                    wait_until="domcontentloaded",
                    timeout=int(self.settings.timeout_seconds * 1000),
                )
                forum_url = _forum_activity_url(
                    self.settings.base_url,
                    await self._page.locator('a[href*="/mod/forum/view.php?id="]').evaluate_all("links => links.map(a => a.href)"),
                )
                if forum_url is not None:
                    target = forum_url
            await self._page.goto(target, wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            if "/login/" in self._page.url:
                raise BrowserSessionExpiredError("Saved Moodle browser session has expired; run the interactive login utility again")
            text = " ".join((await self._page.locator("body").inner_text()).split())
            links = await self._page.locator("a[href]").evaluate_all("links => links.map(a => ({name:(a.innerText||'').trim(), url:a.href})).filter(x => x.name && x.url).slice(0,200)")
            return {"path": path, "course_id": course_id, "text": text[:200_000], "links": links}

    async def forum_discussions(self, course_id: int | None = None) -> dict[str, object]:
        page = await self.academic_page("/mod/forum/index.php", course_id=course_id)
        discussions = [link for link in page["links"] if "/mod/forum/discuss.php?" in link["url"]]
        return {**page, "discussions": discussions}

    async def announcements(self, course_id: int | None = None) -> dict[str, object]:
        page = await self.academic_page("/mod/forum/index.php", course_id=course_id)
        announcements = [link for link in page["links"] if "/mod/forum/discuss.php?" in link["url"]]
        return {**page, "announcements": announcements}







