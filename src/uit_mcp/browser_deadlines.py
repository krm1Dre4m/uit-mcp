from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field
from playwright.async_api import Browser, BrowserContext, Error as PlaywrightError, Page, Playwright, TimeoutError as PlaywrightTimeoutError, async_playwright

from .config import Settings
from .course_models import Course, CourseModule, CourseSection, DownloadReference, ResourceMetadata
from .document_storage import DocumentStorage
from .document_service import DocumentService
from .errors import (
    AuthenticationError,
    DocumentError,
    MissingConfigurationError,
    MoodleClientError,
    ResponseFormatError,
)

_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:")
_SESSION_EXPIRED_MESSAGE = "Saved Moodle browser session has expired; run the interactive login utility again"
_DOWNLOAD_SIZE_LIMIT = 50 * 1024 * 1024
_MAX_REDIRECTS = 10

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


def _header(headers: dict[str, str] | None, name: str) -> str | None:
    target = name.casefold()
    for key, value in (headers or {}).items():
        if str(key).casefold() == target:
            return str(value)
    return None


def _validated_download_url(base_url: str, raw_url: str) -> str:
    """Validate a same-origin Moodle file or resource route without dropping safe query data."""
    raw = raw_url.strip() if isinstance(raw_url, str) else ""
    if not raw or raw.startswith("//") or "\\" in raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise BrowserExtractionError("resource download route is invalid")
    target = urlsplit(urljoin(base_url.rstrip("/") + "/", raw))
    origin = urlsplit(base_url)
    if (
        target.scheme != "https"
        or target.netloc != origin.netloc
        or target.fragment
        or target.username
        or target.password
    ):
        raise BrowserExtractionError("resource download must remain on the configured Moodle origin")
    if "%2f" in target.path.casefold() or "%5c" in target.path.casefold():
        raise BrowserExtractionError("resource download route is invalid")
    decoded = unquote(target.path)
    if "\\" in decoded or "%" in decoded:
        raise BrowserExtractionError("resource download route is invalid")
    segments = decoded.split("/")
    if len(segments) < 2 or segments[0] != "" or any(segment in {"", ".", ".."} for segment in segments[1:]):
        raise BrowserExtractionError("resource download route is invalid")
    query = target.query
    if query:
        sensitive = {"token", "wstoken", "sesskey", "session", "cookie", "authorization", "key"}
        query = urlencode(
            [(key, value) for key, value in parse_qsl(query, keep_blank_values=True) if key.casefold() not in sensitive],
            doseq=True,
        )
    if decoded == "/mod/resource/view.php":
        values = parse_qs(query, keep_blank_values=True).get("id", [])
        if len(values) != 1 or not values[0].isdigit() or int(values[0]) <= 0:
            raise BrowserExtractionError("Moodle resource route requires one positive id")
        return urlunsplit((target.scheme, target.netloc, target.path, f"id={values[0]}", ""))
    if decoded.startswith("/webservice/pluginfile.php/"):
        minimum_segments = 5  # "", "webservice", "pluginfile.php", context, filename
    elif decoded.startswith("/pluginfile.php/"):
        minimum_segments = 4  # "", "pluginfile.php", context, filename
    else:
        raise BrowserExtractionError("resource download route is not an allowed Moodle resource")
    if len(segments) < minimum_segments:
        raise BrowserExtractionError("Moodle file route is invalid")
    return urlunsplit((target.scheme, target.netloc, target.path, query, ""))


def _is_private_relative_path(value: str) -> bool:
    return (
        not isinstance(value, str)
        or not value
        or value.startswith(("/", "\\"))
        or bool(_WINDOWS_ABSOLUTE.match(value))
        or "\\" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    )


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
        self._storage_is_explicit = storage is not None
        self.storage = storage or DocumentStorage(settings.storage_root)
        self._account_id: str | None = None

    def set_account_id(self, value: str | None) -> None:
        """Set a non-secret account scope identifier for browser storage; fail closed if absent."""
        if value is None:
            self._account_id = None
            return
        text = str(value).strip()
        if not text or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", text):
            raise BrowserExtractionError("browser account identifier is invalid")
        self._account_id = text

    async def _remember_account(self, page: Page) -> None:
        if self._account_id is not None:
            return
        try:
            result = page.evaluate("() => (window.M && window.M.cfg && window.M.cfg.userId) || null")
            user_id = await result if inspect.isawaitable(result) else result
        except Exception:
            user_id = None
        if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
            self.set_account_id(str(user_id))
        elif isinstance(user_id, str) and user_id.isdigit() and int(user_id) > 0:
            self.set_account_id(user_id)

    def _account_scope(self) -> str:
        if self._account_id is None:
            raise AuthenticationError("Authenticated browser identity is unavailable; cannot scope stored documents to an account")
        return self._account_id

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

    async def _session_is_authenticated(self, page: Page) -> bool:
        parsed = urlsplit(page.url)
        if parsed.netloc != urlsplit(self.settings.base_url).netloc or "/login/" in parsed.path:
            return False
        if not hasattr(page, "locator"):
            return True  # test doubles and legacy page facades
        try:
            body_locator = page.locator("body")
            get_attribute = getattr(body_locator, "get_attribute", None)
            if get_attribute is None:
                return True
            body_class = (await get_attribute("class")) or ""
        except Exception:
            return False
        if "notloggedin" in body_class:
            return False
        try:
            return bool(await page.locator('a[href*="logout"], a[href*="/login/logout.php"]').count())
        except Exception:
            return False

    async def _require_authenticated_page(self, page: Page, *, expected_path: str | None = None) -> None:
        parsed = urlsplit(page.url)
        if parsed.netloc != urlsplit(self.settings.base_url).netloc:
            raise BrowserExtractionError("Moodle navigation left the configured origin")
        if "/login/" in parsed.path:
            raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE)
        if not await self._session_is_authenticated(page):
            raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE)
        if expected_path is not None and urlsplit(page.url).path != expected_path:
            raise BrowserRenderingError(f"Moodle navigation left the expected page ({urlsplit(page.url).path})")

    async def _page_snapshot(self, page: Page) -> dict[str, object]:
        await self._require_authenticated_page(page)
        try:
            title = " ".join((await page.locator("h1").first.inner_text()).split()) if await page.locator("h1").count() else ""
            text = " ".join((await page.locator("body").inner_text()).split())
            links = await page.locator("a[href]").evaluate_all(
                "links => links.map(a => ({name:(a.innerText||'').trim(), url:a.href})).filter(x => x.name && x.url).slice(0,200)"
            )
        except Exception:
            raise BrowserExtractionError("Moodle page rendering could not be read safely") from None
        await self._remember_account(page)
        return {"title": title, "text": text[:200_000], "links": links}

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
            except PlaywrightError:
                raise BrowserRenderingError("Moodle authentication check failed") from None
            if not await self._session_is_authenticated(page):
                return False
            await self._remember_account(page)
            return True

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

            async def fail(condition: str) -> None:
                elapsed = time.perf_counter() - started
                detail = f"{condition} (elapsed={elapsed:.2f}s)"
                print(f"browser deadlines: {detail}", file=sys.stderr, flush=True)
                raise BrowserRenderingError(detail) from None

            try:
                timeout_ms = int(self.settings.timeout_seconds * 1000)
                await page.goto(f"{self.settings.base_url}/my/", wait_until="domcontentloaded", timeout=timeout_ms)
                await self._require_authenticated_page(page)
                if "/my/" not in urlsplit(page.url).path:
                    await fail(f"unexpected navigation or redirect to {urlsplit(page.url).path}")
                await self._remember_account(page)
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
            except Exception:
                await fail(f"{stage} failed")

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
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            if parsed.netloc != urlsplit(self.settings.base_url).netloc or parsed.path not in course_paths:
                raise BrowserRenderingError(f"Moodle course page redirected to {parsed.path}")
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
                    await self._require_authenticated_page(page)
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
            try:
                await page.goto(f"{self.settings.base_url}/course/view.php?id={course_id}", wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            except PlaywrightTimeoutError:
                raise BrowserRenderingError("Moodle course page navigation timed out") from None
            except PlaywrightError:
                raise BrowserRenderingError("Moodle course page navigation failed") from None
            await self._require_authenticated_page(page)
            await self._remember_account(page)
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

    @staticmethod
    def _reject_html(body: bytes) -> None:
        sample = body[:1024].lstrip().lower()
        if not (sample.startswith((b"<!doctype html", b"<html", b"<head")) or b"<body" in sample):
            return
        markers = (b"/login/index.php", b"/login/", b"notloggedin", b"log in to moodle", b"loginform")
        if any(marker in sample for marker in markers):
            raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE)
        raise BrowserRenderingError("Moodle returned an unexpected HTML response instead of a file")

    async def _bounded_download(self, page: Page, url: str, temporary: Path) -> int:
        """Fetch one validated resource with bounded redirects and transfer size."""
        origin = urlsplit(self.settings.base_url)
        context = getattr(page, "context", None)
        request = getattr(context, "request", None) if context is not None else None
        if request is not None and hasattr(request, "get"):
            current = url
            for _ in range(_MAX_REDIRECTS + 1):
                current = _validated_download_url(self.settings.base_url, current)
                response = await request.get(
                    current,
                    headers={"Referer": f"{self.settings.base_url}/", "Range": f"bytes=0-{_DOWNLOAD_SIZE_LIMIT - 1}"},
                    max_redirects=0,
                    timeout=int(self.settings.timeout_seconds * 1000),
                    fail_on_status_code=False,
                )
                try:
                    status = getattr(response, "status", 0)
                    if status in {301, 302, 303, 307, 308}:
                        location = _header(getattr(response, "headers", None), "location")
                        if not location:
                            raise BrowserExtractionError("Moodle resource redirect did not include a location")
                        raw_next = location.strip()
                        if not raw_next or raw_next.startswith("//") or "\\" in raw_next or any(ord(char) < 32 or ord(char) == 127 for char in raw_next):
                            raise BrowserExtractionError("Moodle resource redirect location is invalid")
                        next_url = urljoin(current, raw_next)
                        next_origin = urlsplit(next_url)
                        if next_origin.scheme != "https" or next_origin.netloc != origin.netloc:
                            raise BrowserExtractionError("Moodle resource redirected away from the configured origin")
                        next_path = next_origin.path
                        if next_path.startswith("/login/") or next_path.endswith("/login/index.php"):
                            raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE)
                        current = _validated_download_url(self.settings.base_url, next_url)
                        continue
                    final_url = getattr(response, "url", None) or current
                    final = urlsplit(final_url)
                    if final.scheme != "https" or final.netloc != origin.netloc:
                        raise BrowserExtractionError("Moodle resource redirected away from the configured origin")
                    if final.path.startswith("/login/") or final.path.endswith("/login/index.php") or status in {401, 403}:
                        raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE)
                    if status in {200, 206}:
                        _validated_download_url(self.settings.base_url, final_url)
                    if status not in {200, 206}:
                        raise BrowserRenderingError("Moodle resource returned an unsuccessful response")
                    length = _header(getattr(response, "headers", None), "content-length")
                    if length is not None and (not length.isdigit() or int(length) > _DOWNLOAD_SIZE_LIMIT):
                        raise BrowserRenderingError("download exceeded the browser file-size limit")
                    content_range = _header(getattr(response, "headers", None), "content-range")
                    if status == 206 and content_range and "/" in content_range:
                        total = content_range.rsplit("/", 1)[1].strip()
                        if total.isdigit() and int(total) > _DOWNLOAD_SIZE_LIMIT:
                            raise BrowserRenderingError("download exceeded the browser file-size limit")
                    try:
                        body = await response.body()
                    except PlaywrightTimeoutError:
                        raise
                    except PlaywrightError:
                        raise BrowserRenderingError("Moodle resource download failed") from None
                finally:
                    await response.dispose()
                if len(body) > _DOWNLOAD_SIZE_LIMIT:
                    raise BrowserRenderingError("download exceeded the browser file-size limit")
                self._reject_html(body)
                temporary.write_bytes(body)
                return len(body)
            raise BrowserExtractionError("Moodle resource exceeded the redirect limit")

        async with page.expect_download(timeout=int(self.settings.timeout_seconds * 1000)) as event:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            except PlaywrightError as error:
                if "Download is starting" not in str(error):
                    raise BrowserRenderingError("Moodle download navigation failed") from None
        download = await event.value
        try:
            final_url = getattr(download, "url", None) or page.url
            final = urlsplit(final_url)
            if final.netloc != origin.netloc or final.scheme != "https":
                raise BrowserExtractionError("Moodle resource redirected away from the configured origin")
            if "/login/" in final.path:
                raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE)
            _validated_download_url(self.settings.base_url, final_url)
            failure = getattr(download, "failure", None)
            if failure is not None and await failure():
                raise BrowserRenderingError("Moodle download failed before it could be stored")
            await download.save_as(temporary)
            size = temporary.stat().st_size
            if size > _DOWNLOAD_SIZE_LIMIT:
                raise BrowserRenderingError("download exceeded the browser file-size limit")
            with temporary.open("rb") as handle:
                self._reject_html(handle.read(1024))
            return size
        finally:
            for action_name in ("cancel", "delete"):
                action = getattr(download, action_name, None)
                if action is not None:
                    try:
                        await action()
                    except Exception:
                        pass

    async def download_resource(self, course_id: int, resource_url: str, filename: str) -> dict[str, object]:
        """Download one validated same-origin Moodle resource into account-scoped storage."""
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0 or not isinstance(resource_url, str) or not isinstance(filename, str):
            raise ValueError("course_id, resource_url, and filename are required")
        target_url = _validated_download_url(self.settings.base_url, resource_url)
        target = urlsplit(target_url)
        temporary: Path | None = None
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self._establish_account(page)
            storage = self._scoped_storage()
            temporary = storage.root / ".browser-downloads" / f"{uuid.uuid4().hex}.part"
            temporary.parent.mkdir(parents=True, exist_ok=True)
            try:
                size = await self._bounded_download(page, target_url, temporary)
                course = Course(id=course_id, full_name=f"course-{course_id}", short_name=f"course-{course_id}")
                section = CourseSection(id=course_id, number=1, name="Browser resources")
                source_url = target_url
                module_id = int.from_bytes(hashlib.sha256(f"{target.path}?id={course_id}".encode()).digest()[:4], "big") or 1
                module = CourseModule(id=module_id, name=filename, module_type="resource", activity_type="resource")
                resource = ResourceMetadata(
                    filename=filename,
                    resource_type="browser",
                    source_module_id=module_id,
                    download_reference=DownloadReference.from_file_url(source_url, expected_base_url=self.settings.base_url),
                )
                manifest = storage.load_manifest(course_id)
                destination = storage.destination_for(course, section, module, resource, manifest)
                destination.parent.mkdir(parents=True, exist_ok=True)
                temporary.replace(destination)
                entry = storage.entry_for(course, section, module, resource, destination, status="downloaded", sha256=storage.sha256(destination))
                manifest.entries[resource.source_identity] = entry
                storage.save_manifest(manifest)
                return {
                    "course_id": course_id,
                    "filename": resource.filename,
                    "resource_ref": resource.source_identity,
                    "resource_url": target_url,
                    "local_path": destination.relative_to(storage.root).as_posix(),
                    "size": size,
                    "sha256": entry.downloaded_file_sha256,
                }
            except (BrowserSessionExpiredError, BrowserExtractionError, BrowserRenderingError, AuthenticationError, DocumentError):
                raise
            except PlaywrightTimeoutError:
                raise BrowserRenderingError("Moodle resource download timed out") from None
            except PlaywrightError:
                raise BrowserRenderingError("Moodle resource download failed") from None
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
    async def _establish_account(self, page: Page) -> None:
        if self._storage_is_explicit or self._account_id is not None:
            return
        try:
            await page.goto(
                f"{self.settings.base_url}/my/",
                wait_until="domcontentloaded",
                timeout=int(self.settings.timeout_seconds * 1000),
            )
        except PlaywrightTimeoutError:
            raise BrowserRenderingError("Moodle authentication check timed out") from None
        except PlaywrightError:
            raise BrowserRenderingError("Moodle authentication check failed") from None
        await self._require_authenticated_page(page)
        await self._remember_account(page)

    def _scoped_storage(self) -> DocumentStorage:
        if self._storage_is_explicit:
            return self.storage
        return self.storage.with_account(self._account_scope())

    async def read_resource(self, relative_path: str) -> dict[str, object]:
        if _is_private_relative_path(relative_path):
            raise DocumentError("stored resource path is invalid")
        if self._storage_is_explicit:
            storage = self.storage
        else:
            if self._account_id is None:
                async with self._lock:
                    await self.start()
                    assert self._page is not None
                    await self._establish_account(self._page)
            storage = self._scoped_storage()
        return DocumentService(None, storage).read_stored(relative_path)  # type: ignore[arg-type]

    async def assignment(self, assignment_url: str) -> dict[str, object]:
        if not isinstance(assignment_url, str) or not assignment_url.strip() or assignment_url.startswith("//") or "\\" in assignment_url:
            raise BrowserExtractionError("assignment URL is invalid")
        target = urlsplit(urljoin(self.settings.base_url + "/", assignment_url.strip()))
        origin = urlsplit(self.settings.base_url)
        if target.scheme != "https" or target.netloc != origin.netloc or target.path != "/mod/assign/view.php" or target.fragment:
            raise BrowserExtractionError("assignment URL must remain on the configured Moodle origin")
        values = parse_qs(target.query, keep_blank_values=True).get("id", [])
        if len(values) != 1 or not values[0].isdigit() or int(values[0]) <= 0:
            raise BrowserExtractionError("assignment URL must identify one Moodle assignment")
        clean_url = urlunsplit((target.scheme, target.netloc, target.path, f"id={values[0]}", ""))
        async with self._lock:
            await self.start()
            assert self._page is not None
            try:
                await self._page.goto(clean_url, wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            except PlaywrightTimeoutError:
                raise BrowserRenderingError("Moodle assignment page navigation timed out") from None
            except PlaywrightError:
                raise BrowserRenderingError("Moodle assignment page navigation failed") from None
            snapshot = await self._page_snapshot(self._page)
            lowered = str(snapshot["text"]).casefold()
            status = "submitted" if "submitted for grading" in lowered else "draft" if "draft" in lowered and "submission" in lowered else "not_submitted"
            attachments = [link for link in snapshot["links"] if "/pluginfile.php/" in str(link["url"])]
            return {"title": snapshot["title"], "instructions": snapshot["text"], "attachments": attachments, "submission_status": status}

    async def _goto_academic_page(self, page: Page, url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
        except PlaywrightTimeoutError:
            raise BrowserRenderingError("Moodle page navigation timed out") from None
        except PlaywrightError:
            raise BrowserRenderingError("Moodle page navigation failed") from None

    async def academic_page(self, path: str, *, course_id: int | None = None) -> dict[str, object]:
        """Extract bounded rendered academic information from a same-origin page."""
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or ".." in path or "\\" in path or "#" in path or "//" in path:
            raise BrowserExtractionError("academic page path is invalid")
        if course_id is not None and (not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0):
            raise BrowserExtractionError("course identifier is invalid")
        query = f"?id={course_id}" if course_id is not None else ""
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            target = f"{self.settings.base_url}{path}{query}"
            if path == "/mod/forum/index.php" and course_id is not None:
                await self._goto_academic_page(page, f"{self.settings.base_url}/course/view.php?id={course_id}")
                await self._require_authenticated_page(page)
                forum_url = _forum_activity_url(
                    self.settings.base_url,
                    await page.locator('a[href*="/mod/forum/view.php?id="]').evaluate_all("links => links.map(a => a.href)"),
                )
                if forum_url is not None:
                    target = forum_url
            await self._goto_academic_page(page, target)
            snapshot = await self._page_snapshot(page)
            return {"path": path, "course_id": course_id, "text": snapshot["text"], "links": snapshot["links"]}

    async def forum_discussions(self, course_id: int | None = None) -> dict[str, object]:
        page = await self.academic_page("/mod/forum/index.php", course_id=course_id)
        discussions = [link for link in page["links"] if "/mod/forum/discuss.php?" in link["url"]]
        return {**page, "discussions": discussions}

    async def announcements(self, course_id: int | None = None) -> dict[str, object]:
        page = await self.academic_page("/mod/forum/index.php", course_id=course_id)
        announcements = [link for link in page["links"] if "/mod/forum/discuss.php?" in link["url"]]
        return {**page, "announcements": announcements}
