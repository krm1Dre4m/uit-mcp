from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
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
from .course_models import ActivityType, Course, CourseModule, CourseSection, DownloadReference, ResourceMetadata, classify_activity
from .document_storage import DocumentStorage
from .document_service import DocumentService
from .credential_reauth import CredentialReauthService
from .credential_store import KeyringCredentialStore
from .errors import (
    AuthenticationError,
    DownloadRejectedError,
    DocumentError,
    MissingConfigurationError,
    MoodleClientError,
    ResponseFormatError,
)

_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:")
_SESSION_EXPIRED_MESSAGE = "Saved Moodle browser session has expired; run the interactive login utility again"
_DOWNLOAD_SIZE_LIMIT = 50 * 1024 * 1024
_MAX_REDIRECTS = 10
_MAX_RESOURCE_RESULTS = 100
_MAX_BATCH_DOWNLOADS = 10
_MAX_BATCH_DOWNLOAD_BYTES = 100 * 1024 * 1024
_MAX_BATCH_READS = 10
_MAX_BATCH_READ_TOTAL_CHARS = 200_000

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


def _reauthenticate_command() -> str:
    scripts_dir = Path(sys.executable).resolve().parent
    for name in ("uit-mcp-login.exe", "uit-mcp-login"):
        candidate = scripts_dir / name
        if candidate.is_file():
            return str(candidate)
    return f"{sys.executable} -m uit_mcp.auth"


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

    def __init__(self, settings: Settings, *, page: Page | None = None, storage: DocumentStorage | None = None,
                 credential_reauth: CredentialReauthService | None = None) -> None:
        self.settings = settings
        self._page = page
        self._owns_page = page is None
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._lock = asyncio.Lock()
        self._storage_is_explicit = storage is not None
        self.storage = storage or DocumentStorage(settings.storage_root)
        self._account_id: str | None = None
        self._loaded_auth_signature: str | None = None
        self.credential_reauth = credential_reauth or CredentialReauthService(KeyringCredentialStore(), settings)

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

    def _auth_state_signature(self) -> str | None:
        try:
            return hashlib.sha256(self.settings.auth_state_path.read_bytes()).hexdigest()
        except OSError:
            return None

    async def _close_owned_browser(self) -> None:
        if not self._owns_page:
            return
        context, browser, playwright = self._context, self._browser, self._playwright
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._account_id = None
        self._loaded_auth_signature = None
        for resource in (context, browser, playwright):
            if resource is None:
                continue
            try:
                if resource is playwright:
                    await resource.stop()
                else:
                    await resource.close()
            except Exception:
                pass

    async def start(self) -> None:
        if self._page is not None and not self._owns_page:
            return  # injected page/test double; never touch disk state
        signature = self._auth_state_signature()
        if signature is None:
            await self._close_owned_browser()
            raise MissingConfigurationError("Saved browser authentication state was not found")
        if self._page is not None and signature == self._loaded_auth_signature:
            return
        if self._page is not None:
            await self._close_owned_browser()
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=self.settings.headless)
            self._context = await self._browser.new_context(
                storage_state=str(self.settings.auth_state_path),
                timezone_id="Asia/Ho_Chi_Minh",
            )
            self._page = await self._context.new_page()
            self._loaded_auth_signature = signature
        except Exception:
            await self._close_owned_browser()
            raise BrowserRenderingError("browser launch or authentication-state loading failed") from None

    async def aclose(self) -> None:
        if self._owns_page:
            await self._close_owned_browser()
            return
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

    async def pre_action_session_check(self, page: Page) -> None:
        """Recover an expired session before a read or write action starts."""
        if await self._session_is_authenticated(page):
            return
        try:
            await page.goto(f"{self.settings.base_url}/my/", wait_until="domcontentloaded",
                            timeout=int(self.settings.timeout_seconds * 1000))
        except PlaywrightError:
            raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE) from None
        if await self._session_is_authenticated(page):
            return
        if not await self.credential_reauth.reauthenticate(page):
            raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE)
        context = getattr(page, "context", None)
        storage_state = getattr(context, "storage_state", None)
        if storage_state is None:
            raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE)
        destination = self.settings.auth_state_path
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            await storage_state(path=str(temporary))
            os.chmod(temporary, 0o600)
            os.replace(temporary, destination)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise BrowserSessionExpiredError(_SESSION_EXPIRED_MESSAGE) from None
        self._loaded_auth_signature = self._auth_state_signature()
        self._account_id = None
        await self._remember_account(page)


    async def authentication_state(self) -> dict[str, object]:
        """Verify saved state against Moodle and report a safe connection state."""
        def result(state: str, message: str) -> dict[str, object]:
            return {
                "state": state,
                "authenticated": state == "connected",
                "message": message,
                "reauthenticate_with": "uit-mcp-login",
                "reauthenticate_command": _reauthenticate_command(),
            }

        async with self._lock:
            if self._owns_page and self._auth_state_signature() is None:
                await self._close_owned_browser()
                return result("disconnected", "Saved browser authentication state was not found")
            try:
                await self.start()
            except MissingConfigurationError:
                return result("disconnected", "Saved browser authentication state was not found")
            except BrowserRenderingError:
                return result("connection_failed", "Could not launch the browser or load saved authentication state")
            assert self._page is not None
            page = self._page
            try:
                await page.goto(
                    f"{self.settings.base_url}/my/",
                    wait_until="domcontentloaded",
                    timeout=int(self.settings.timeout_seconds * 1000),
                )
            except PlaywrightTimeoutError:
                return result("connection_failed", "Moodle authentication check timed out")
            except PlaywrightError:
                return result("connection_failed", "Moodle authentication check failed")
            if not await self._session_is_authenticated(page):
                return result("expired", _SESSION_EXPIRED_MESSAGE)
            await self._remember_account(page)
            return result("connected", "Browser session is authenticated")

    async def authentication_status(self) -> bool:
        """Verify the saved state against Moodle's rendered dashboard."""
        return bool((await self.authentication_state())["authenticated"])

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
            await self.pre_action_session_check(page)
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
            await self.pre_action_session_check(page)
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
            await self.pre_action_session_check(page)
            try:
                await page.goto(f"{self.settings.base_url}/course/view.php?id={course_id}", wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            except PlaywrightTimeoutError:
                raise BrowserRenderingError("Moodle course page navigation timed out") from None
            except PlaywrightError:
                raise BrowserRenderingError("Moodle course page navigation failed") from None
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => document.querySelectorAll('li.section').length > 0 || /no sections|nothing to display/i.test(document.body?.innerText || '')""",
                int(self.settings.timeout_seconds * 1000),
            )
            raw_sections = await page.locator("li.section").evaluate_all(r"""items => items.map(section => {
                const heading = section.querySelector('.sectionname, h3, h2');
                const titleLink = heading ? heading.querySelector('a[href]') : null;
                const activityItems = [...section.querySelectorAll('li.activity')];
                const seen = new Set();
                const activities = [];
                for (const item of activityItems) {
                    const idAttr = (item.getAttribute('data-id') || item.id || '').replace(/^module-/, '');
                    const link = item.querySelector('.activity-item a.aalink[href], .activity-item a[href*="/mod/"], .activity-item a[href], .activity-item[href], a[href]');
                    const href = link ? (link.href || link.getAttribute('href') || '') : '';
                    const nameAttr = (item.querySelector('.activity-item')?.getAttribute('data-activityname') || link?.getAttribute('data-activityname') || '').trim();
                    const name = nameAttr || ((link?.innerText || '').trim());
                    const classes = (item.className || '').split(/\s+/);
                    const modMatch = classes.map(c => /^modtype_(.+)$/.exec(c)).find(Boolean);
                    let modType = modMatch ? modMatch[1] : '';
                    if (!modType) {
                        const pathMatch = /\/mod\/([^/]+)\//.exec(href);
                        modType = pathMatch ? pathMatch[1] : '';
                    }
                    const urlKey = href.split('#')[0] || (idAttr ? 'id:' + idAttr : '');
                    if (seen.has(urlKey) || (!name && !href)) continue;
                    seen.add(urlKey);
                    activities.push({
                        id: /^\d+$/.test(idAttr) ? Number(idAttr) : null,
                        name: name.split('\n')[0].trim(),
                        href: href,
                        module_type: modType,
                    });
                }
                return {
                    id: section.getAttribute('data-id') || '',
                    number: section.getAttribute('data-number') || '',
                    name: (heading ? (titleLink ? titleLink.innerText : heading.innerText) : '').trim(),
                    hash: section.getAttribute('data-sectionname') || '',
                    link: titleLink ? titleLink.href : '',
                    has_sectionname: !!section.querySelector('.sectionname'),
                    hidden: /(^|\s)(hidden|d-none)(\s|$)/.test(section.className || ''),
                    activity_count: activityItems.length,
                    activities,
                };
            })""")
            rendered_section_count = await page.locator("li.section").count()
            warnings: list[str] = []
            if isinstance(raw_sections, list) and len(raw_sections) < rendered_section_count:
                warnings.append(f"only {len(raw_sections)} of {rendered_section_count} rendered sections were extracted")
            sections: list[dict[str, object]] = []
            seen_cmids: set[int] = set()
            for index, raw in enumerate(raw_sections):
                name = " ".join(str(raw.get("name", "")).split())
                if not name:
                    warnings.append(f"section {index} has no visible heading")
                if raw.get("hidden"):
                    warnings.append(f"section {index} is hidden in the rendered page")
                number_raw = str(raw.get("number", "")).strip()
                number = int(number_raw) if number_raw.isdigit() else index
                section_id_raw = str(raw.get("id", "")).strip()
                section_id = int(section_id_raw) if section_id_raw.isdigit() else number
                activities: list[dict[str, object]] = []
                section_seen: set[int] = set()
                for activity in raw.get("activities", []):
                    cmid = activity.get("id")
                    module_type = str(activity.get("module_type", "") or "").strip().casefold()
                    activity_name = " ".join(str(activity.get("name", "")).split())
                    if not activity_name:
                        warnings.append(f"activity in section {index} has no name")
                        continue
                    if isinstance(cmid, int) and not isinstance(cmid, bool):
                        if cmid in section_seen:
                            continue
                        if cmid in seen_cmids:
                            warnings.append(f"duplicate activity id {cmid} appeared in more than one section; kept first")
                            continue
                        section_seen.add(cmid)
                        seen_cmids.add(cmid)
                    else:
                        warnings.append(f"activity '{activity_name}' has no stable Moodle id")
                    raw_href = str(activity.get("href", "") or "").strip()
                    url = ""
                    if raw_href:
                        try:
                            candidate = urlsplit(urljoin(self.settings.base_url.rstrip("/") + "/", raw_href))
                            origin = urlsplit(self.settings.base_url)
                            if candidate.scheme == "https" and candidate.netloc == origin.netloc and not candidate.fragment:
                                url = urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))
                            else:
                                warnings.append(f"activity '{activity_name}' has a non-same-origin URL and was omitted")
                        except ValueError:
                            warnings.append(f"activity '{activity_name}' has an invalid URL")
                    if not module_type:
                        warnings.append(f"activity '{activity_name}' has an unknown module type")
                    if module_type == "folder" and isinstance(cmid, int) and not isinstance(cmid, bool) and cmid > 0:
                        if not url or urlsplit(url).path != "/mod/folder/view.php":
                            url = f"{self.settings.base_url.rstrip('/')}/mod/folder/view.php?id={cmid}"
                    activity_type = classify_activity(module_type).value if module_type else ActivityType.OTHER.value
                    activities.append({
                        "id": cmid,
                        "name": activity_name,
                        "activity_type": activity_type,
                        "module_type": module_type or "unknown",
                        "url": url,
                    })
                rendered_activity_count = raw.get("activity_count")
                if isinstance(rendered_activity_count, int) and rendered_activity_count > len(activities):
                    warnings.append(
                        f"section {number} rendered {rendered_activity_count} activities but only {len(activities)} were extracted"
                    )
                sections.append({
                    "id": section_id,
                    "number": number,
                    "name": name,
                    "activity_count": len(activities),
                    "activities": activities,
                })
            if not sections:
                warnings.append("no course sections were extracted from the rendered page")
            elif not seen_cmids:
                warnings.append("no activities were extracted from the rendered page")
            return {"course_id": course_id, "sections": sections, "warnings": warnings}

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
            await self.pre_action_session_check(page)
            await self._establish_account(page)
            storage = self._scoped_storage()
            temporary = storage.root / ".browser-downloads" / f"{uuid.uuid4().hex}.part"
            temporary.parent.mkdir(parents=True, exist_ok=True)
            try:
                size = await self._bounded_download(page, target_url, temporary)
                course = Course(id=course_id, full_name=f"course-{course_id}", short_name=f"course-{course_id}")
                section = CourseSection(id=course_id, number=1, name="Browser resources")
                source_url = target_url
                query_ids = parse_qs(target.query).get("id", [])
                module_id = (
                    int(query_ids[0])
                    if target.path == "/mod/resource/view.php" and len(query_ids) == 1 and query_ids[0].isdigit() and int(query_ids[0]) > 0
                    else int.from_bytes(hashlib.sha256(f"{target.path}|course:{course_id}".encode()).digest()[:4], "big") or 1
                )
                module = CourseModule(id=module_id, name=filename, module_type="resource", activity_type="resource")
                resource = ResourceMetadata(
                    filename=filename,
                    resource_type="browser",
                    source_module_id=module_id,
                    download_reference=DownloadReference.from_file_url(source_url, expected_base_url=self.settings.base_url),
                )
                manifest = storage.load_manifest(course_id)
                destination = storage.destination_for(course, section, module, resource, manifest)
                previous = manifest.entries.get(resource.source_identity)
                if destination.exists():
                    expected = previous.downloaded_file_sha256 if previous is not None else None
                    if not expected or storage.sha256(destination) != expected:
                        raise DownloadRejectedError(
                            "destination already exists; refusing to overwrite an unrelated or modified file"
                        )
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
        if self._storage_is_explicit:
            return
        await self.pre_action_session_check(page)
        if self._account_id is not None:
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

    async def google_drive_storage(self) -> DocumentStorage:
        """Return this browser account's storage scope without sharing browser cookies."""
        if self._storage_is_explicit:
            return self.storage
        async with self._lock:
            await self.start()
            assert self._page is not None
            await self._establish_account(self._page)
            return self._scoped_storage()

    async def list_stored_resources(self) -> list[dict[str, object]]:
        """List documents already downloaded into this account's storage scope."""
        if self._storage_is_explicit:
            return self.storage.list_stored()
        async with self._lock:
            await self.start()
            assert self._page is not None
            await self._establish_account(self._page)
            return self._scoped_storage().list_stored()

    async def find_resources(
        self,
        *,
        query: str | None = None,
        course_id: int | None = None,
        section: str | int | None = None,
        activity_type: str | None = "resource",
        limit: int = 50,
    ) -> dict[str, object]:
        """Find remote course activities across visible courses with simple filters."""
        if course_id is not None and (not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0):
            raise BrowserExtractionError("course identifier is invalid")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise BrowserExtractionError("resource limit must be a positive integer")
        limit = min(limit, _MAX_RESOURCE_RESULTS)
        needle = query.casefold().strip() if isinstance(query, str) else ""
        section_needle = str(section).casefold().strip() if section is not None else ""
        type_filter = activity_type.casefold().strip() if isinstance(activity_type, str) and activity_type.strip() else "all"
        courses = [Course(id=course_id, full_name=f"course-{course_id}", short_name=f"course-{course_id}")] if course_id is not None else await self.courses()
        resources: list[dict[str, object]] = []
        warnings: list[str] = []
        truncated = False
        for course in courses:
            if len(resources) >= limit:
                truncated = True
                break
            try:
                contents = await self.course_contents(course.id)
            except BrowserSessionExpiredError:
                raise
            except BrowserExtractionError as error:
                warnings.append(f"course {course.id} contents could not be read: {error}")
                continue
            for section_item in contents.get("sections", []):
                if not isinstance(section_item, dict):
                    continue
                if section_needle:
                    section_matches = section_needle in str(section_item.get("name", "")).casefold() or section_needle == str(section_item.get("number", "")).casefold()
                    if not section_matches:
                        continue
                for activity in section_item.get("activities", []):
                    if not isinstance(activity, dict):
                        continue
                    if needle and needle not in str(activity.get("name", "")).casefold():
                        continue
                    if type_filter != "all" and type_filter != str(activity.get("activity_type", "")).casefold():
                        continue
                    resources.append({
                        "course_id": course.id,
                        "course_name": course.full_name,
                        "section_id": section_item.get("id"),
                        "section_number": section_item.get("number"),
                        "section_name": section_item.get("name"),
                        "activity_id": activity.get("id"),
                        "name": activity.get("name"),
                        "activity_type": activity.get("activity_type"),
                        "module_type": activity.get("module_type"),
                        "url": activity.get("url"),
                    })
                    if len(resources) >= limit:
                        truncated = True
                        break
                if truncated:
                    break
        if truncated:
            warnings.append(f"resource results were limited to {limit}")
        return {"resources": resources, "warnings": warnings, "truncated": truncated}

    async def download_resources(self, resources: list[dict[str, object]]) -> dict[str, object]:
        """Download a bounded batch of same-origin resources, continuing past individual failures."""
        if not isinstance(resources, list) or not resources:
            raise BrowserExtractionError("resource batch is invalid")
        if len(resources) > _MAX_BATCH_DOWNLOADS:
            raise BrowserExtractionError(f"resource batch is limited to {_MAX_BATCH_DOWNLOADS} items")
        results: list[dict[str, object]] = []
        warnings: list[str] = []
        total_bytes = 0
        for item in resources:
            if not isinstance(item, dict):
                results.append({"status": "rejected", "detail": "resource entry is invalid"})
                continue
            course_id = item.get("course_id")
            resource_url = item.get("resource_url")
            filename = item.get("filename")
            if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0 or not isinstance(resource_url, str) or not isinstance(filename, str):
                results.append({"status": "rejected", "detail": "course_id, resource_url, and filename are required"})
                continue
            if total_bytes >= _MAX_BATCH_DOWNLOAD_BYTES:
                warnings.append("batch download stopped at the byte limit")
                break
            try:
                result = await self.download_resource(course_id, resource_url, filename)
            except BrowserSessionExpiredError:
                raise
            except (BrowserExtractionError, BrowserRenderingError, AuthenticationError, DocumentError) as error:
                results.append({"course_id": course_id, "filename": filename, "status": "failed", "detail": str(error)})
                continue
            results.append({"status": "downloaded", **result})
            total_bytes += int(result.get("size", 0) or 0)
        return {"results": results, "warnings": list(dict.fromkeys(warnings))}

    async def read_resources(self, relative_paths: list[str], *, max_chars_per_document: int = 20_000, max_total_chars: int = 50_000) -> dict[str, object]:
        """Read a bounded batch of stored documents with explicit truncation metadata."""
        if not isinstance(relative_paths, list) or not relative_paths:
            raise BrowserExtractionError("stored resource batch is invalid")
        if len(relative_paths) > _MAX_BATCH_READS:
            raise BrowserExtractionError(f"stored resource batch is limited to {_MAX_BATCH_READS} items")
        per_document = min(max(1, int(max_chars_per_document)), 200_000)
        total_limit = min(max(1, int(max_total_chars)), _MAX_BATCH_READ_TOTAL_CHARS)
        documents: list[dict[str, object]] = []
        warnings: list[str] = []
        consumed = 0
        for relative_path in relative_paths:
            if not isinstance(relative_path, str):
                documents.append({"path": "", "error": "stored resource path is invalid"})
                continue
            remaining = total_limit - consumed
            if remaining <= 0:
                warnings.append("batch read stopped at the total character limit")
                break
            try:
                result = await self.read_resource(relative_path, max_chars=min(per_document, remaining))
            except BrowserSessionExpiredError:
                raise
            except DocumentError as error:
                documents.append({"path": relative_path, "error": str(error)})
                continue
            if result.get("truncated"):
                warnings.append(f"{relative_path} was truncated")
            text = str(result.get("text", ""))
            consumed += len(text)
            documents.append({**result, "path": relative_path})
            if len(text) >= remaining:
                warnings.append("batch read stopped at the total character limit")
                break
        return {"documents": documents, "warnings": list(dict.fromkeys(warnings)), "truncated": bool(warnings)}

    async def read_resource(self, relative_path: str, *, max_chars: int = 200_000) -> dict[str, object]:
        if _is_private_relative_path(relative_path):
            raise DocumentError("stored resource path is invalid")
        if self._storage_is_explicit:
            storage = self.storage
        else:
            async with self._lock:
                await self.start()
                assert self._page is not None
                await self._establish_account(self._page)
                storage = self._scoped_storage()
        return DocumentService(None, storage).read_stored(relative_path, max_chars=max_chars)  # type: ignore[arg-type]

    async def convert_resource(self, relative_path: str) -> dict[str, object]:
        if _is_private_relative_path(relative_path):
            raise DocumentError("stored resource path is invalid")
        if self._storage_is_explicit:
            storage = self.storage
        else:
            async with self._lock:
                await self.start()
                assert self._page is not None
                await self._establish_account(self._page)
                storage = self._scoped_storage()
        return DocumentService(None, storage).convert_stored(relative_path)  # type: ignore[arg-type]

    async def _same_origin_path(
        self, page: Page, href: str, allowed_paths: set[str], *, query_param: str = "id"
    ) -> str:
        candidate = urlsplit(urljoin(page.url, href))
        origin = urlsplit(self.settings.base_url)
        if (
            candidate.scheme != "https"
            or candidate.netloc != origin.netloc
            or candidate.path not in allowed_paths
            or candidate.fragment
            or candidate.username
            or candidate.password
        ):
            return ""
        query = parse_qs(candidate.query)
        ids = query.get(query_param, [])
        if len(ids) == 1 and ids[0].isdigit() and int(ids[0]) > 0:
            return urlunsplit((candidate.scheme, candidate.netloc, candidate.path, f"{query_param}={ids[0]}", ""))
        return ""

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
        assignment_id = int(values[0])
        clean_url = urlunsplit((target.scheme, target.netloc, target.path, f"id={assignment_id}", ""))
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            try:
                await page.goto(clean_url, wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            except PlaywrightTimeoutError:
                raise BrowserRenderingError("Moodle assignment page navigation timed out") from None
            except PlaywrightError:
                raise BrowserRenderingError("Moodle assignment page navigation failed") from None
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const title = clean(document.querySelector('h1')?.innerText);
                const dates = clean(document.querySelector('.activity-dates')?.innerText);
                const intro = document.querySelector('#intro.activity-description, #intro, .activity-description');
                const requirements = intro ? clean(intro.innerText) : '';
                const attachmentLinks = intro ? [...intro.querySelectorAll('a[href]')].map(a => ({
                    name: clean(a.innerText) || clean(a.getAttribute('title')),
                    href: a.href || a.getAttribute('href') || '',
                })) : [];
                const statusRows = [...document.querySelectorAll('.submissionstatustable tr')].map(row => ({
                    label: clean(row.querySelector('th, td')?.innerText),
                    value: clean(row.children[1]?.innerText),
                })).filter(row => row.label);
                const submissionFileLinks = [...document.querySelectorAll('.submissionstatustable a[href*="/assignsubmission_file/"]')]
                    .map(a => {
                        const href = a.getAttribute('href') || '';
                        const name = clean(a.innerText) || clean(decodeURIComponent((href.split('?')[0].split('/').pop() || '')));
                        return {name, href: new URL(href, location.href).href};
                    }).filter(link => link.name);
                const commentLink = [...document.querySelectorAll('a[href*="view.php?id="]')]
                    .map(a => a.href || '')
                    .find(href => /\/mod\/assign\/view\.php\?id=/.test(href) && /comments?/i.test(href) || false) || '';
                const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
                const feedbackNodes = [...document.querySelectorAll('.feedback, .feedbackcomments, [data-region="feedback"], .gradingform_rubric .feedback')]
                    .filter(visible).map(n => clean(n.innerText)).filter(Boolean).slice(0, 50);
                const rubricCriteria = [];
                const seenCriteria = new Set();
                for (const row of [...document.querySelectorAll('.gradingform_rubric tr, .advancedgrading .criterion')].filter(visible)) {
                    const cells = [...row.querySelectorAll('th, td')].map(c => clean(c.innerText)).filter(Boolean);
                    if (!cells.length) continue;
                    const key = cells.join('|').slice(0, 500);
                    if (seenCriteria.has(key)) continue;
                    seenCriteria.add(key);
                    const numeric = cells.find(c => /\d/.test(c) && /(?:\/|out of|mark|point)/i.test(c));
                    rubricCriteria.push({
                        criterion: cells[0].slice(0, 2000),
                        level: cells.length > 1 ? cells[1].slice(0, 200) : '',
                        points: numeric || '',
                        feedback: cells.slice(2).join(' ').slice(0, 4000),
                    });
                    if (rubricCriteria.length >= 100) break;
                }
                const commentNodes = [...document.querySelectorAll('.submissioncomment, [data-region="comment"], .comment')]
                    .filter(visible).map(n => clean(n.innerText)).filter(Boolean).slice(0, 50);
                const onlineNodes = [...document.querySelectorAll('.assignsubmission_onlinetext .fullcontent, .assignsubmission_onlinetext')]
                    .filter(visible).map(n => clean(n.innerText)).filter(Boolean);
                const onlineText = onlineNodes.join(' ').slice(0, 20000);
                return {title, dates, requirements, attachmentLinks, statusRows, submissionFileLinks, commentLink,
                        feedbackNodes, rubricCriteria, commentNodes, onlineText};
            }""")
            warnings: list[str] = []
            attachments: list[dict[str, object]] = []
            seen_urls: set[str] = set()
            for link in data.get("attachmentLinks", []):
                href = str(link.get("href", "") or "").strip()
                if not href:
                    continue
                saved = await self._same_origin_path(page, href, {"/pluginfile.php", "/webservice/pluginfile.php"})
                if not saved:
                    # introattachments can be resource links; keep only validated downloadable resource URLs
                    try:
                        saved = _validated_download_url(self.settings.base_url, href)
                    except BrowserExtractionError:
                        warnings.append("an assignment attachment link was omitted because it was not a safe Moodle file route")
                        continue
                if saved in seen_urls:
                    continue
                seen_urls.add(saved)
                attachments.append({
                    "name": " ".join(str(link.get("name", "")).split()),
                    "url": saved,
                    "path": urlsplit(saved).path,
                })
            status_rows = {str(row.get("label", "")): str(row.get("value", "")) for row in data.get("statusRows", []) if str(row.get("label", "")).strip()}
            status_map = {key.casefold(): value for key, value in status_rows.items()}
            submission_text = status_map.get("submission status", "")
            grading_text = status_map.get("grading status", "")
            lowered = submission_text.casefold()
            if "draft" in lowered:
                submission_status = "draft"
            elif "not submitted" in lowered or "no submission" in lowered:
                submission_status = "not_submitted"
            elif "submitted" in lowered:
                submission_status = "submitted"
            else:
                submission_status = "unknown"
                if not submission_text:
                    warnings.append("submission status row was not found")
            submission_files: list[dict[str, object]] = []
            seen_submission_urls: set[str] = set()
            for link in data.get("submissionFileLinks", []) or []:
                href = str(link.get("href", "") or "").strip()
                try:
                    saved = _validated_download_url(self.settings.base_url, href)
                except BrowserExtractionError:
                    continue
                if saved in seen_submission_urls:
                    continue
                seen_submission_urls.add(saved)
                submission_files.append({
                    "name": " ".join(str(link.get("name", "")).split()),
                    "url": saved,
                    "path": urlsplit(saved).path,
                })
            if not submission_files:
                for row in data.get("statusRows", []):
                    if str(row.get("label", "")).casefold() == "file submissions" and str(row.get("value", "")).strip():
                        submission_files.append({"name": row.get("value", "")})
            if not data.get("dates"):
                warnings.append("assignment dates were not found on the page")
            feedback_nodes = [str(item).strip()[:10000] for item in (data.get("feedbackNodes") or []) if str(item).strip()]
            rubric_criteria = []
            for item in data.get("rubricCriteria") or []:
                if not isinstance(item, dict):
                    continue
                criterion = str(item.get("criterion", "")).strip()
                if not criterion:
                    continue
                rubric_criteria.append({
                    "criterion": criterion[:2000],
                    "level": str(item.get("level", "")).strip()[:200],
                    "points": str(item.get("points", "")).strip()[:200],
                    "feedback": str(item.get("feedback", "")).strip()[:4000],
                })
            comment_texts = [str(item).strip()[:4000] for item in (data.get("commentNodes") or []) if str(item).strip()]
            submission_comment_display = status_map.get("submission comments", "")
            if not comment_texts and submission_comment_display and not re.fullmatch(r"comments?\s*\(0\)", submission_comment_display, re.IGNORECASE):
                comment_texts.append(submission_comment_display[:4000])
            online_text = str(data.get("onlineText", "") or "").strip()[:20000]
            online_source = "visible" if online_text else ""
            if not online_text:
                for key, value in status_rows.items():
                    if "online text" in key.casefold() and value.strip():
                        online_text = value.strip()[:20000]
                        online_source = "status_row"
                        break
            feedback_rows = {
                key: value for key, value in status_rows.items()
                if value and any(term in key.casefold() for term in ("feedback", "grading", "grade"))
            }
            feedback_text = " ".join(feedback_nodes)[:20000]
            if not feedback_text and not rubric_criteria:
                warnings.append("no released grading feedback or rubric was visible on the assignment page")
            return {
                "assignment_id": assignment_id,
                "url": clean_url,
                "title": data.get("title", ""),
                "requirements": data.get("requirements", ""),
                "dates_display": data.get("dates", ""),
                "attachments": attachments,
                "submission_status": submission_status,
                "status_display": {key: value for key, value in status_rows.items() if value},
                "submission_files": submission_files,
                "feedback": {
                    "grading_status": grading_text,
                    "rows": feedback_rows,
                    "text": feedback_text,
                    "comments": comment_texts,
                },
                "rubric": {"present": bool(rubric_criteria), "criteria": rubric_criteria},
                "comments": comment_texts,
                "online_text": {"present": bool(online_text), "text": online_text, "source": online_source},
                "warnings": warnings,
            }

    async def _wait_for_rendered(self, page: Page, condition: str, timeout_ms: int) -> None:
        waiter = getattr(page, "wait_for_function", None)
        if waiter is None:
            return  # shortcut: lightweight page doubles have no wait_for_function; extractors still warn when content is missing
        try:
            await waiter(condition, timeout=timeout_ms)
        except PlaywrightTimeoutError:
            pass

    async def _goto_academic_page(self, page: Page, url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
        except PlaywrightTimeoutError:
            raise BrowserRenderingError("Moodle page navigation timed out") from None
        except PlaywrightError:
            raise BrowserRenderingError("Moodle page navigation failed") from None


    async def quiz_review(self, review_url: str) -> dict[str, object]:
        """Read a released Moodle quiz review page without starting or changing an attempt."""
        if not isinstance(review_url, str) or not review_url.strip() or review_url.startswith("//") or "\\" in review_url:
            raise BrowserExtractionError("quiz review URL is invalid")
        target = urlsplit(urljoin(self.settings.base_url + "/", review_url.strip()))
        origin = urlsplit(self.settings.base_url)
        if target.scheme != "https" or target.netloc != origin.netloc or target.path != "/mod/quiz/review.php" or target.fragment:
            raise BrowserExtractionError("quiz review URL must remain on the configured Moodle origin")
        query = parse_qs(target.query, keep_blank_values=True)
        attempt_values = query.get("attempt", [])
        if len(attempt_values) != 1 or not attempt_values[0].isdigit() or int(attempt_values[0]) <= 0:
            raise BrowserExtractionError("quiz review URL must identify one Moodle quiz attempt")
        params = [("attempt", str(int(attempt_values[0])))]
        cmid_values = query.get("cmid", [])
        if cmid_values:
            if len(cmid_values) != 1 or not cmid_values[0].isdigit() or int(cmid_values[0]) <= 0:
                raise BrowserExtractionError("quiz review course module identifier is invalid")
            params.append(("cmid", str(int(cmid_values[0]))))
        clean_url = urlunsplit((target.scheme, target.netloc, target.path, urlencode(params), ""))
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            await self._goto_academic_page(page, clean_url)
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => document.querySelectorAll('.que').length > 0 || !!document.querySelector('h1, .quizreviewsummary')""",
                int(self.settings.timeout_seconds * 1000),
            )
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
                const title = clean(document.querySelector('h1')?.innerText);
                const summary = {};
                for (const row of document.querySelectorAll('table.quizreviewsummary tr')) {
                    const label = clean(row.children[0]?.innerText).replace(/:$/, '');
                    const value = clean(row.children[1]?.innerText);
                    if (label && value) summary[label] = value;
                }
                const questions = [...document.querySelectorAll('.que')].slice(0, 101).map(q => {
                    const classes = [...q.classList];
                    const type = classes.find(c => !['que', 'question', 'clearfix', 'correct', 'incorrect', 'partiallycorrect'].includes(c)) || '';
                    const answers = [...q.querySelectorAll('.answer .r0, .answer .r1, .answer > div')].filter(visible).slice(0, 100).map(a => {
                        const input = a.querySelector('input');
                        const marker = [...a.querySelectorAll('[title], [aria-label]')]
                            .map(n => clean(n.getAttribute('title')) + ' ' + clean(n.getAttribute('aria-label'))).join(' ');
                        const correct = /\bcorrect\b/i.test(a.className || '') || /\bcorrect\b/i.test(marker);
                        return {
                            text: clean(a.innerText).slice(0, 4000),
                            selected: !!(input && input.checked),
                            correct: correct,
                        };
                    });
                    const right = clean(q.querySelector('.rightanswer')?.innerText);
                    const feedback = clean(q.querySelector('.feedback')?.innerText);
                    const general = clean(q.querySelector('.generalfeedback')?.innerText);
                    const state = clean(q.querySelector('.state')?.innerText);
                    const grade = clean(q.querySelector('.grade')?.innerText);
                    const unsupported = [];
                    if (q.querySelector('iframe')) unsupported.push('iframe');
                    if (q.querySelector('[contenteditable="true"]')) unsupported.push('contenteditable');
                    if (q.querySelector('.drag-and-drop, .ddarea, .dropzone, .match, .im-controls')) unsupported.push('interactive widget');
                    return {
                        id: q.id || '',
                        number: clean(q.querySelector('.qno')?.innerText || ''),
                        type: type,
                        text: clean(q.querySelector('.qtext')?.innerText).slice(0, 10000),
                        answers: answers,
                        right_answer: right.slice(0, 4000),
                        feedback: feedback.slice(0, 10000),
                        general_feedback: general.slice(0, 10000),
                        state: state,
                        grade: grade,
                        unsupported: unsupported,
                    };
                });
                return {title, summary, questions};
            }""")
            warnings: list[str] = []
            if not data.get("title"):
                warnings.append("quiz review title was not found")
            questions: list[dict[str, object]] = []
            for item in (data.get("questions") or [])[:100]:
                if not isinstance(item, dict):
                    continue
                answers = [a for a in (item.get("answers") or []) if isinstance(a, dict)]
                selected = [str(a.get("text", "")).strip() for a in answers if a.get("selected") and str(a.get("text", "")).strip()]
                correct = [str(a.get("text", "")).strip() for a in answers if a.get("correct") and str(a.get("text", "")).strip()]
                right_answer = str(item.get("right_answer", "") or "").strip()[:4000]
                if right_answer:
                    # Keep the rendered sentence as evidence; correctness is only inferred when Moodle rendered it.
                    cleaned = re.sub(r"^the correct answer is:\s*", "", right_answer, flags=re.IGNORECASE).strip()
                    if cleaned:
                        correct.append(cleaned)
                unsupported = [str(value) for value in (item.get("unsupported") or []) if str(value)]
                if unsupported:
                    warnings.append(f"quiz review question {item.get('number') or item.get('id')} contains unsupported widget markup: {', '.join(dict.fromkeys(unsupported))}")
                questions.append({
                    "id": str(item.get("id", "")),
                    "number": str(item.get("number", "")),
                    "type": str(item.get("type", "")),
                    "text": str(item.get("text", ""))[:10000],
                    "selected_answers": selected,
                    "correct_answers": list(dict.fromkeys(correct)),
                    "released_correct_answer_text": right_answer,
                    "state": str(item.get("state", "")),
                    "grade": str(item.get("grade", "")),
                    "feedback": str(item.get("feedback", ""))[:10000],
                    "general_feedback": str(item.get("general_feedback", ""))[:10000],
                    "unsupported_widgets": list(dict.fromkeys(unsupported)),
                })
            if not questions:
                warnings.append("no released quiz review questions were extracted from the rendered page")
            if questions and not any(q["feedback"] or q["general_feedback"] for q in questions):
                warnings.append("no question feedback was released on this review page")
            return {
                "url": clean_url,
                "title": data.get("title", ""),
                "summary": data.get("summary", {}),
                "questions": questions,
                "warnings": list(dict.fromkeys(warnings)),
            }

    async def resource_content(self, activity_url: str) -> dict[str, object]:
        """Read visible content of a same-origin page, book, folder, URL or resource activity."""
        if not isinstance(activity_url, str) or not activity_url.strip() or activity_url.startswith("//") or "\\" in activity_url:
            raise BrowserExtractionError("activity URL is invalid")
        target = urlsplit(urljoin(self.settings.base_url + "/", activity_url.strip()))
        origin = urlsplit(self.settings.base_url)
        allowed = {
            "/mod/page/view.php": "page",
            "/mod/book/view.php": "book",
            "/mod/folder/view.php": "folder",
            "/mod/url/view.php": "url",
            "/mod/resource/view.php": "resource",
        }
        if target.scheme != "https" or target.netloc != origin.netloc or target.path not in allowed or target.fragment:
            raise BrowserExtractionError("activity URL must be a supported same-origin Moodle activity")
        values = parse_qs(target.query, keep_blank_values=True).get("id", [])
        if len(values) != 1 or not values[0].isdigit() or int(values[0]) <= 0:
            raise BrowserExtractionError("activity URL must identify one Moodle activity")
        activity_type = allowed[target.path]
        clean_url = urlunsplit((target.scheme, target.netloc, target.path, f"id={int(values[0])}", ""))
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            download_meta: dict[str, str] = {}

            def _remember_download(download: object) -> None:
                download_meta["url"] = str(getattr(download, "url", "") or "")
                download_meta["filename"] = str(getattr(download, "suggested_filename", "") or "")

            listen_for_download = activity_type == "resource" and hasattr(page, "on")
            if listen_for_download:
                page.on("download", _remember_download)
            try:
                await page.goto(clean_url, wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
            except PlaywrightTimeoutError:
                raise BrowserRenderingError("Moodle activity page navigation timed out") from None
            except PlaywrightError:
                if not download_meta.get("url"):
                    await asyncio.sleep(0.25)
                if not download_meta.get("url"):
                    raise BrowserRenderingError("Moodle activity page navigation failed") from None
            finally:
                remover = getattr(page, "remove_listener", None)
                if listen_for_download and remover is not None:
                    remover("download", _remember_download)
            if download_meta.get("url"):
                warnings: list[str] = ["Moodle streamed this resource directly to a download; no rendered activity page was available"]
                files: list[dict[str, str]] = []
                try:
                    saved = _validated_download_url(self.settings.base_url, download_meta["url"])
                except BrowserExtractionError:
                    warnings.append("the direct resource download route was omitted because it was not a safe same-origin Moodle file route")
                else:
                    name = download_meta.get("filename") or urlsplit(saved).path.rsplit("/", 1)[-1]
                    files.append({"name": name, "url": saved, "path": urlsplit(saved).path})
                return {
                    "url": clean_url,
                    "activity_type": activity_type,
                    "title": download_meta.get("filename", ""),
                    "intro": "",
                    "text": "",
                    "links": [],
                    "files": files,
                    "chapters": [],
                    "external_targets": [],
                    "warnings": warnings,
                }
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => !!document.querySelector('h1, #region-main')""",
                int(self.settings.timeout_seconds * 1000),
            )
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
                const region = document.querySelector('#region-main') || document.body;
                const folderTree = region.querySelector('.foldertree');
                const bookContent = region.querySelector('.book_content');
                const urlWork = region.querySelector('.urlworkaround');
                const resourceWork = region.querySelector('.resourceworkaround');
                const pageContent = region.querySelector('.no-overflow');
                let contentRoot = region;
                if (folderTree) contentRoot = folderTree.closest('[data-activityname], [data-region="activity-card"], .activity') || folderTree.parentElement || region;
                else if (urlWork) contentRoot = urlWork.closest('[data-activityname], [data-region="activity-card"], .activity') || urlWork.parentElement || region;
                else if (resourceWork) contentRoot = resourceWork.closest('[data-activityname], [data-region="activity-card"], .activity') || resourceWork.parentElement || region;
                let bodyNode = null;
                if (folderTree) bodyNode = folderTree;
                else if (bookContent) bodyNode = bookContent;
                else if (urlWork) bodyNode = urlWork;
                else if (pageContent) bodyNode = pageContent;
                else if (resourceWork) bodyNode = resourceWork;
                else bodyNode = region.querySelector('.box.generalbox, .filemanagement') || region;
                const titleFromActivity = contentRoot?.getAttribute?.('data-activityname') || contentRoot?.querySelector?.('[data-activityname]')?.getAttribute('data-activityname') || '';
                const title = clean(titleFromActivity || document.querySelector('h1')?.innerText);
                const introNode = contentRoot === region ? null : contentRoot.querySelector('.activity-description, #intro');
                const intro = introNode || region.querySelector('.activity-description, #intro');
                const body = clean(bodyNode?.innerText || '').slice(0, 50000);
                const links = [...contentRoot.querySelectorAll('a[href]')].filter(visible).slice(0, 200).map(a => ({
                    name: clean(a.innerText) || clean(a.getAttribute('title')),
                    href: a.href || a.getAttribute('href') || '',
                }));
                const urlTarget = (urlWork || resourceWork)?.querySelector('a[href]');
                const files = [...contentRoot.querySelectorAll('a[href*="/pluginfile.php/"], a[href*="/webservice/pluginfile.php/"]')]
                    .filter(visible).slice(0, 200).map(a => ({
                        name: clean(a.innerText) || clean(a.getAttribute('title')),
                        href: a.href || a.getAttribute('href') || '',
                    }));
                const chapters = [...region.querySelectorAll('.book_toc a[href*="chapterid="], .book_toc a[href]')]
                    .filter(visible).slice(0, 200).map(a => ({
                        name: clean(a.innerText),
                        href: a.href || a.getAttribute('href') || '',
                    }));
                return {title, intro: clean(intro?.innerText), body, links, urlTarget: urlTarget ? (urlTarget.href || urlTarget.getAttribute('href') || '') : '', files, chapters};
            }""")
            warnings: list[str] = []
            if not data.get("title"):
                warnings.append("activity title was not found")
            activity_origin = urlsplit(self.settings.base_url)
            links: list[dict[str, str]] = []
            external_targets: list[dict[str, str]] = []
            files: list[dict[str, str]] = []
            seen_files: set[str] = set()
            seen_links: set[str] = set()
            seen_external: set[str] = set()
            for item in data.get("files") or []:
                if not isinstance(item, dict):
                    continue
                href = str(item.get("href", "") or "").strip()
                try:
                    saved = _validated_download_url(self.settings.base_url, href)
                except BrowserExtractionError:
                    warnings.append("a folder/resource file link was omitted because it was not a safe Moodle file route")
                    continue
                if saved in seen_files:
                    continue
                seen_files.add(saved)
                files.append({"name": " ".join(str(item.get("name", "")).split()), "url": saved, "path": urlsplit(saved).path})
            for item in data.get("links") or []:
                if not isinstance(item, dict):
                    continue
                href = str(item.get("href", "") or "").strip()
                name = " ".join(str(item.get("name", "")).split())
                if not href or href == "#" or href.startswith(("javascript:", "mailto:", "tel:")):
                    continue
                candidate = urlsplit(urljoin(clean_url, href))
                if candidate.scheme == "https" and candidate.netloc == activity_origin.netloc:
                    if any(part in {"login", "logout"} for part in candidate.path.split("/")):
                        continue
                    safe = urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))
                    if safe in seen_links:
                        continue
                    seen_links.add(safe)
                    links.append({"name": name, "url": safe})
                elif candidate.scheme in {"http", "https"}:
                    safe = urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))
                    if safe in seen_external:
                        continue
                    seen_external.add(safe)
                    external_targets.append({"name": name, "url": safe, "metadata_only": True})
            url_target = str(data.get("urlTarget", "") or "").strip()
            if url_target:
                candidate = urlsplit(urljoin(clean_url, url_target))
                if candidate.scheme in {"http", "https"}:
                    safe = urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))
                    if candidate.netloc != activity_origin.netloc and safe not in seen_external:
                        seen_external.add(safe)
                        external_targets.append({"name": "Activity target", "url": safe, "metadata_only": True})
            if activity_type == "url" and not external_targets and not links:
                warnings.append("no URL activity target was found on the rendered page")
            if activity_type == "folder" and not files:
                warnings.append("no downloadable folder files were extracted from the rendered page")
            chapters = []
            for item in data.get("chapters") or []:
                if not isinstance(item, dict):
                    continue
                href = str(item.get("href", "") or "").strip()
                if not href:
                    continue
                candidate = urlsplit(urljoin(clean_url, href))
                if candidate.scheme == "https" and candidate.netloc == activity_origin.netloc and candidate.path == "/mod/book/view.php":
                    chapters.append({"name": " ".join(str(item.get("name", "")).split()), "url": urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))})
            if activity_type == "book":
                if chapters and not data.get("body"):
                    warnings.append("book chapter content was not loaded; only table-of-contents links are available")
                elif not chapters:
                    warnings.append("no book table of contents was extracted from the rendered page")
            return {
                "url": clean_url,
                "activity_type": activity_type,
                "title": data.get("title", ""),
                "intro": data.get("intro", ""),
                "text": data.get("body", ""),
                "links": links,
                "files": files,
                "chapters": chapters,
                "external_targets": external_targets,
                "warnings": list(dict.fromkeys(warnings)),
            }

    async def notifications(self) -> dict[str, object]:
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            await self._goto_academic_page(page, f"{self.settings.base_url}/message/output/popup/notifications.php")
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => document.querySelectorAll('.notification, [data-region="notification"], .content-item-container.notification').length > 0""",
                int(self.settings.timeout_seconds * 1000),
            )
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const count = clean(document.querySelector('[data-region="count-container"]')?.innerText);
                const seen = new Set();
                const items = [];
                for (const node of [...document.querySelectorAll('.content-item-container.notification, .notification, [data-region="notification"]')].slice(0, 100)) {
                    const id = node.getAttribute('data-id') || node.id || '';
                    const key = id || clean(node.innerText).slice(0, 120);
                    if (!key || seen.has(key)) continue;
                    seen.add(key);
                    items.push({
                        id: id,
                        unread: /\bunread\b/.test(node.className || ''),
                        message: clean(node.querySelector('.notification-message, .message, .notification-content')?.innerText || node.innerText).slice(0, 4000),
                        timestamp: clean(node.querySelector('.timestamp, time')?.innerText || ''),
                        href: node.querySelector('a[href]')?.href || '',
                    });
                }
                return {count, items};
            }""")
            notifications = []
            warnings: list[str] = []
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                href = str(item.get("href", "") or "")
                safe_url = ""
                if href:
                    candidate = urlsplit(href)
                    if candidate.scheme == "https" and candidate.netloc == urlsplit(self.settings.base_url).netloc:
                        safe_url = urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))
                notifications.append({
                    "id": str(item.get("id", "")),
                    "unread": bool(item.get("unread")),
                    "message": str(item.get("message", ""))[:4000],
                    "timestamp": str(item.get("timestamp", ""))[:200],
                    "url": safe_url,
                })
            if not notifications:
                warnings.append("no notifications were extracted from the rendered notifications page")
            try:
                unread_count = int(re.sub(r"\D", "", str(data.get("count", ""))) or 0)
            except ValueError:
                unread_count = 0
            return {"count_display": str(data.get("count", "")), "unread_count": unread_count, "notifications": notifications, "warnings": warnings}

    async def messages(self) -> dict[str, object]:
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            await self._goto_academic_page(page, f"{self.settings.base_url}/message/index.php")
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => document.querySelectorAll('a[data-conversation-id]').length > 0""",
                int(self.settings.timeout_seconds * 1000),
            )
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const seen = new Set();
                const conversations = [];
                for (const node of [...document.querySelectorAll('a[data-conversation-id]')].slice(0, 100)) {
                    const id = node.getAttribute('data-conversation-id') || '';
                    if (!id || seen.has(id)) continue;
                    seen.add(id);
                    const badge = node.querySelector('[data-region="unread-count"]');
                    conversations.push({
                        conversation_id: id,
                        user_id: node.getAttribute('data-user-id') || '',
                        name: clean(node.querySelector('strong')?.innerText).slice(0, 300),
                        preview: clean(node.querySelector('[data-region="last-message"]')?.innerText).slice(0, 1000),
                        unread: !!badge && !badge.classList.contains('hidden'),
                    });
                }
                const messages = [...document.querySelectorAll('[data-region="messages-container"] [data-region="list"] .message, [data-region="message"], .message')]
                    .slice(0, 200).map(n => ({
                        text: clean(n.querySelector('.message-content, .text, [data-region="message-content"]')?.innerText || n.innerText).slice(0, 10000),
                        author: clean(n.querySelector('.user, .author, [data-region="message-author"]')?.innerText).slice(0, 200),
                        timestamp: clean(n.querySelector('time, .timestamp')?.innerText).slice(0, 200),
                    })).filter(m => m.text);
                const total = clean(document.body?.innerText || '').match(/(\d+)\s+total conversations/i);
                return {conversations, messages, total: total ? total[1] : ''};
            }""")
            conversations = []
            for item in data.get("conversations") or []:
                if not isinstance(item, dict):
                    continue
                conversations.append({
                    "conversation_id": str(item.get("conversation_id", "")),
                    "user_id": str(item.get("user_id", "")),
                    "name": str(item.get("name", ""))[:300],
                    "preview": str(item.get("preview", ""))[:1000],
                    "unread": bool(item.get("unread")),
                })
            rendered = [m for m in (data.get("messages") or []) if isinstance(m, dict) and str(m.get("text", "")).strip()][:100]
            warnings: list[str] = []
            if not conversations:
                warnings.append("no message conversations were extracted from the rendered page")
            if not rendered:
                warnings.append("message bodies were not rendered; only the conversation overview is available")
            return {
                "total_display": str(data.get("total", "")),
                "conversations": conversations,
                "messages": rendered,
                "warnings": warnings,
            }

    async def quizzes(self, course_id: int) -> dict[str, object]:
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0:
            raise BrowserExtractionError("course identifier is invalid")
        contents = await self.course_contents(course_id)
        quizzes = [
            activity
            for section in contents["sections"]  # type: ignore[index]
            for activity in section.get("activities", [])
            if activity.get("activity_type") == "quiz"
        ]
        warnings = list(contents.get("warnings", []))  # type: ignore[arg-type]
        return {"course_id": course_id, "quizzes": quizzes, "warnings": warnings}

    async def quiz_info(self, quiz_url: str) -> dict[str, object]:
        if not isinstance(quiz_url, str) or not quiz_url.strip() or quiz_url.startswith("//") or "\\" in quiz_url:
            raise BrowserExtractionError("quiz URL is invalid")
        target = urlsplit(urljoin(self.settings.base_url + "/", quiz_url.strip()))
        origin = urlsplit(self.settings.base_url)
        if target.scheme != "https" or target.netloc != origin.netloc or target.path != "/mod/quiz/view.php" or target.fragment:
            raise BrowserExtractionError("quiz URL must remain on the configured Moodle origin")
        values = parse_qs(target.query, keep_blank_values=True).get("id", [])
        if len(values) != 1 or not values[0].isdigit() or int(values[0]) <= 0:
            raise BrowserExtractionError("quiz URL must identify one Moodle quiz")
        clean_url = urlunsplit((target.scheme, target.netloc, target.path, f"id={values[0]}", ""))
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            await self._goto_academic_page(page, clean_url)
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => !!document.querySelector('h1, .activity-dates, .quizinfo, table.quizreviewsummary')""",
                int(self.settings.timeout_seconds * 1000),
            )
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const title = clean(document.querySelector('h1')?.innerText);
                const dates = clean(document.querySelector('.activity-dates')?.innerText);
                const info = {};
                for (const p of document.querySelectorAll('.quizinfo p')) {
                    const text = clean(p.innerText);
                    const idx = text.indexOf(':');
                    if (idx > 0) info[text.slice(0, idx).trim()] = text.slice(idx + 1).trim();
                }
                const summary = {};
                for (const row of document.querySelectorAll('table.quizreviewsummary tr')) {
                    const label = clean(row.children[0]?.innerText);
                    const value = clean(row.children[1]?.innerText);
                    if (label) summary[label] = value;
                }
                const attemptNodes = [...document.querySelectorAll('.quizattempt, .quizattemptsummary, [id^="quizattempt"]')].filter(n => n.querySelector('table.quizreviewsummary'));
                const attemptContainers = attemptNodes.length ? attemptNodes : [...document.querySelectorAll('table.quizreviewsummary')];
                const attempts = attemptContainers.map(node => {
                    const att = {};
                    const table = node.matches('table.quizreviewsummary') ? node : (node.querySelector('table.quizreviewsummary') || node);
                    for (const row of table.querySelectorAll('tr')) {
                        const label = clean(row.children[0]?.innerText).replace(/:$/, '');
                        const value = clean(row.children[1]?.innerText);
                        if (label && value && !(label in att)) att[label] = value;
                    }
                    let container = node;
                    for (let i = 0; i < 4 && container && !container.querySelector('a[href*="/mod/quiz/review.php"]'); i += 1) {
                        container = container.parentElement;
                    }
                    const scope = container || node;
                    const link = [...scope.querySelectorAll('a[href*="/mod/quiz/review.php"], a[href*="/mod/quiz/summary.php"]')]
                        .map(a => ({name: clean(a.innerText), href: a.href || a.getAttribute('href') || ''}))
                        .find(a => a.href) || null;
                    const heading = clean(scope.querySelector('h3, h4, h5, .quizattempthead, .panel-title')?.innerText);
                    return {label: heading, summary: att, review_url: link ? link.href : '', review_label: link ? link.name : ''};
                });
                const reviewLinks = [...document.querySelectorAll('a[href*="/mod/quiz/review.php"]')]
                    .map(a => ({name: clean(a.innerText), href: a.href || a.getAttribute('href') || ''}))
                    .filter(a => a.href);
                const finalGrade = clean([...document.querySelectorAll('h2, h3, .quizinfo p')].map(n => n.innerText).find(t => /final grade for this quiz/i.test(t || '')));
                return {title, dates, info, summary, attempts, reviewLinks, finalGrade};
            }""")
            warnings: list[str] = []
            if not data.get("title"):
                warnings.append("quiz title was not found")
            if not data.get("dates"):
                warnings.append("quiz dates were not found")
            if not data.get("summary") and not data.get("info"):
                warnings.append("quiz information rows were not found")
            attempts: list[dict[str, object]] = []
            for item in data.get("attempts", []) or []:
                if not isinstance(item, dict):
                    continue
                review_url = ""
                raw_review = str(item.get("review_url", "") or "")
                if raw_review:
                    candidate = urlsplit(urljoin(clean_url, raw_review))
                    origin = urlsplit(self.settings.base_url)
                    if (
                        candidate.scheme == "https"
                        and candidate.netloc == origin.netloc
                        and candidate.path in {"/mod/quiz/review.php", "/mod/quiz/summary.php"}
                        and not candidate.fragment
                    ):
                        review_url = urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))
                attempts.append({
                    "label": item.get("label", ""),
                    "summary": item.get("summary", {}),
                    "review_url": review_url,
                })
            review_url = ""
            for link in data.get("reviewLinks", []) or []:
                raw_review = str(link.get("href", "") or "")
                if not raw_review:
                    continue
                candidate = urlsplit(urljoin(clean_url, raw_review))
                origin = urlsplit(self.settings.base_url)
                if (
                    candidate.scheme == "https"
                    and candidate.netloc == origin.netloc
                    and candidate.path == "/mod/quiz/review.php"
                    and not candidate.fragment
                ):
                    review_url = urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))
                    break
            if not attempts and data.get("summary"):
                attempts.append({"label": "Attempt summary", "summary": data.get("summary", {}), "review_url": review_url})
            return {
                "url": clean_url,
                "title": data.get("title", ""),
                "dates_display": data.get("dates", ""),
                "info": data.get("info", {}),
                "attempt": data.get("summary", {}),
                "attempts": attempts,
                "review_url": review_url,
                "final_grade": data.get("finalGrade", ""),
                "warnings": warnings,
            }

    async def grades(self, course_id: int | None = None) -> dict[str, object]:
        if course_id is not None and (not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0):
            raise BrowserExtractionError("course identifier is invalid")
        if course_id is None:
            async with self._lock:
                await self.start()
                assert self._page is not None
                page = self._page
                await self.pre_action_session_check(page)
                await self._goto_academic_page(page, f"{self.settings.base_url}/grade/report/overview/index.php")
                await self._require_authenticated_page(page)
                await self._remember_account(page)
                data = await page.evaluate(r"""() => {
                    const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                    const table = document.querySelector('table.generaltable');
                    if (!table) return {found: false, headers: [], items: []};
                    const headers = [...table.querySelectorAll('thead th')].map(th => clean(th.innerText));
                    const items = [...table.querySelectorAll('tbody tr')].map(row => {
                        const link = row.querySelector('a[href]');
                        const cells = [...row.children].map(cell => clean(cell.innerText));
                        if (cells.length < 2 || !cells[0]) return null;
                        let courseId = null;
                        if (link) {
                            try {
                                const id = new URL(link.href, location.href).searchParams.get('id');
                                courseId = id && /^\d+$/.test(id) ? Number(id) : null;
                            } catch (_) {}
                        }
                        return {course_id: courseId, course_name: cells[0], grade: cells[1]};
                    }).filter(Boolean);
                    return {found: true, headers, items};
                }""")
                warnings: list[str] = []
                if not data.get("found"):
                    warnings.append("grade overview table was not found on the rendered page")
                return {
                    "course_id": None,
                    "report": "overview",
                    "headers": data.get("headers", []),
                    "items": data.get("items", []),
                    "warnings": warnings,
                }
        query = f"?id={course_id}"
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            await self._goto_academic_page(page, f"{self.settings.base_url}/grade/report/user/index.php{query}")
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => !!document.querySelector('table.generaltable') || /no grades|nothing to display/i.test(document.body?.innerText || '')""",
                int(self.settings.timeout_seconds * 1000),
            )
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const table = document.querySelector('table.generaltable');
                if (!table) return {found: false, headers: [], items: []};
                const headers = [...table.querySelectorAll('thead th')].map(th => clean(th.innerText));
                const items = [...table.querySelectorAll('tbody tr')].map(row => {
                    const cells = [...row.children].map(cell => clean(cell.innerText));
                    if (cells.length < 3) return null;
                    const name = cells[0];
                    if (!name) return null;
                    const classes = [...row.children].map(cell => cell.className || '');
                    const item = {name, cells};
                    const index = cls => classes.findIndex(value => value.includes(cls));
                    const by = cls => { const i = index(cls); return i >= 0 ? cells[i] : ''; };
                    item.calculated_weight = by('column-weight');
                    item.grade = by('column-grade');
                    item.range = by('column-range');
                    item.percentage = by('column-percentage');
                    item.feedback = by('column-feedback');
                    item.contribution = by('column-contributiontocoursetotal');
                    return item;
                }).filter(Boolean);
                return {found: true, headers, items};
            }""")
            warnings: list[str] = []
            if not data.get("found"):
                warnings.append("grade table was not found on the rendered page")
            return {
                "course_id": course_id,
                "headers": data.get("headers", []),
                "items": data.get("items", []),
                "warnings": warnings,
            }

    async def calendar_events(self, course_id: int | None = None) -> dict[str, object]:
        if course_id is not None and (not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0):
            raise BrowserExtractionError("course identifier is invalid")
        course_query = f"&course={course_id}" if course_id is not None else ""
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            await self._goto_academic_page(page, f"{self.settings.base_url}/calendar/view.php?view=month{course_query}")
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => document.querySelectorAll('[data-region="event-item"]').length > 0 || /no events|nothing to display/i.test(document.body?.innerText || '')""",
                int(self.settings.timeout_seconds * 1000),
            )
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const events = [];
                for (const node of document.querySelectorAll('[data-region="event-item"]')) {
                    const link = node.querySelector('a[href]');
                    if (!link) continue;
                    const dayCell = node.closest('td[data-day], [data-day]');
                    const day = dayCell ? (dayCell.getAttribute('data-day') || '') : '';
                    events.push({
                        title: clean(node.querySelector('.eventname')?.innerText || link.innerText),
                        href: link.href || link.getAttribute('href') || '',
                        day: day,
                        component: node.getAttribute('data-event-component') || '',
                        event_type: node.getAttribute('data-event-eventtype') || node.getAttribute('data-eventtype-course') || '',
                    });
                }
                return events;
            }""")
            events: list[dict[str, object]] = []
            invalid_links = 0
            for event in data:
                href = str(event.get("href", "") or "")
                if not href:
                    invalid_links += 1
                    continue
                try:
                    candidate = urlsplit(urljoin(self.settings.base_url.rstrip("/") + "/", href))
                    origin = urlsplit(self.settings.base_url)
                    if candidate.scheme != "https" or candidate.netloc != origin.netloc or candidate.fragment:
                        invalid_links += 1
                        continue
                    url = urlunsplit((candidate.scheme, candidate.netloc, candidate.path, candidate.query, ""))
                except ValueError:
                    invalid_links += 1
                    continue
                events.append({
                    "title": " ".join(str(event.get("title", "")).split()),
                    "url": url,
                    "day": event.get("day", ""),
                    "component": event.get("component", ""),
                    "event_type": event.get("event_type", ""),
                })
            warnings: list[str] = []
            if invalid_links:
                warnings.append(f"{invalid_links} calendar event link(s) were omitted as non-same-origin")
            if not events:
                warnings.append("no calendar events were extracted from the rendered page")
            return {"course_id": course_id, "events": events, "warnings": warnings}

    async def _forum_activities(self, course_id: int) -> list[dict[str, str]]:
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            await self._goto_academic_page(page, f"{self.settings.base_url}/course/view.php?id={course_id}")
            await self._require_authenticated_page(page)
            rows = await page.locator('a[href*="/mod/forum/view.php?id="]').evaluate_all(
                r"""links => links.map(a => ({
                    name: ((a.closest('[data-activityname]')?.getAttribute('data-activityname')) || a.getAttribute('data-activityname') || a.innerText || '').replace(/\s+/g, ' ').trim(),
                    href: a.href || a.getAttribute('href') || '',
                }))"""
            )
            if not isinstance(rows, list):
                return []
            if rows and isinstance(rows[0], str):
                links = rows
                return [{"name": "", "url": url} for url in links if _forum_activity_url(self.settings.base_url, [url])]
            activities: list[dict[str, str]] = []
            seen: set[str] = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                url = _forum_activity_url(self.settings.base_url, [str(row.get("href", ""))])
                if not url or url in seen:
                    continue
                seen.add(url)
                activities.append({"name": str(row.get("name", "")), "url": url})
            return activities

    async def _forum_course_id(self, course_id: int) -> str:
        activities = await self._forum_activities(course_id)
        if not activities:
            return ""
        for item in activities:
            if "thông báo" in item["name"].casefold() or "announcement" in item["name"].casefold() or "news" in item["name"].casefold():
                return item["url"]
        return activities[0]["url"]

    async def list_forums(self, course_id: int | None = None) -> dict[str, object]:
        if course_id is None:
            raise BrowserExtractionError("forum retrieval requires a course identifier")
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0:
            raise BrowserExtractionError("course identifier is invalid")
        activities = await self._forum_activities(course_id)
        warnings = [] if activities else ["no visible forum activity was found in the course"]
        return {"course_id": course_id, "forums": activities, "warnings": warnings}

    async def forum_discussions(self, course_id: int | None = None, *, include_posts: bool = True) -> dict[str, object]:
        if course_id is None:
            raise BrowserExtractionError("forum retrieval requires a course identifier")
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0:
            raise BrowserExtractionError("course identifier is invalid")
        activities = await self._forum_activities(course_id)
        forum_url = ""
        for item in activities:
            if "thông báo" in item["name"].casefold() or "announcement" in item["name"].casefold() or "news" in item["name"].casefold():
                forum_url = item["url"]
                break
        if not forum_url and activities:
            forum_url = activities[0]["url"]
        if not forum_url:
            return {"course_id": course_id, "forum_url": "", "discussions": [], "warnings": ["no visible forum activity was found in the course"]}
        async with self._lock:
            await self.start()
            assert self._page is not None
            page = self._page
            await self.pre_action_session_check(page)
            await self._goto_academic_page(page, forum_url)
            await self._require_authenticated_page(page)
            await self._remember_account(page)
            await self._wait_for_rendered(
                page,
                """() => document.querySelectorAll('table.discussion-list tbody tr, .discussion-list tbody tr').length > 0 || /no discussions|nothing to display/i.test(document.body?.innerText || '')""",
                int(self.settings.timeout_seconds * 1000),
            )
            data = await page.evaluate(r"""() => {
                const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                const rows = [...document.querySelectorAll('table.discussion-list tbody tr, .discussion-list tbody tr')];
                return rows.map(row => {
                    const link = row.querySelector('a[href*="discuss.php"]');
                    const time = row.querySelector('time');
                    const cells = [...row.children];
                    const author = cells.find(cell => /author/.test(cell.className || ''));
                    const lastPost = cells.find(cell => /lastpost|text-start/.test(cell.className || ''));
                    return {
                        title: clean(link?.innerText || ''),
                        href: link ? (link.href || link.getAttribute('href') || '') : '',
                        author_display: clean(author?.innerText || ''),
                        last_post_display: clean(lastPost?.innerText || ''),
                        posted_at: time ? (time.getAttribute('datetime') || clean(time.innerText)) : '',
                        replies: clean(cells.length > 4 ? cells[4].innerText : ''),
                    };
                }).filter(item => item.title || item.href);
            }""")
            discussions: list[dict[str, object]] = []
            valid_ids: set[str] = set()
            warnings: list[str] = []
            for item in data:
                saved = await self._same_origin_path(page, str(item.get("href", "") or ""), {"/mod/forum/discuss.php"}, query_param="d")
                if not saved:
                    warnings.append("a forum discussion link was omitted because it was not a same-origin discussion URL")
                    continue
                discussion_id = parse_qs(urlsplit(saved).query).get("d", [""])[0]
                if saved in valid_ids:
                    continue
                valid_ids.add(saved)
                discussions.append({
                    "discussion_id": int(discussion_id) if discussion_id.isdigit() else None,
                    "title": item.get("title", ""),
                    "url": saved,
                    "author_display": item.get("author_display", ""),
                    "posted_at": item.get("posted_at", ""),
                    "last_post_display": item.get("last_post_display", ""),
                    "replies": item.get("replies", ""),
                })
            if not discussions:
                inline = await page.evaluate(r"""() => {
                    const clean = value => (value || '').replace(/\s+/g, ' ').trim();
                    const nodes = [...document.querySelectorAll('[data-region="post"], .forumpost, .post-content-container, .posting')];
                    const seen = new Set();
                    for (const node of nodes) {
                        const key = node.id || node.getAttribute('data-post-id') || clean(node.innerText).slice(0, 120);
                        if (!key || seen.has(key)) continue;
                        seen.add(key);
                        const body = node.querySelector('[data-region="post-content"], .post-content, .posting') || node;
                        const text = clean(body.innerText).slice(0, 10000);
                        if (text.length > 20) return {title: clean(document.querySelector('h1')?.innerText), text};
                    }
                    return null;
                }""")
                if isinstance(inline, dict) and str(inline.get("text", "")).strip():
                    discussions.append({
                        "discussion_id": None,
                        "title": str(inline.get("title", "")),
                        "url": forum_url,
                        "author_display": "",
                        "posted_at": "",
                        "last_post_display": "",
                        "replies": "",
                        "inline_text": str(inline.get("text", "")),
                    })
        if include_posts and discussions:
            async with self._lock:
                await self.start()
                assert self._page is not None
                page = self._page
                await self.pre_action_session_check(page)
                for item in discussions[:10]:
                    try:
                        posts, post_warnings = await self._discussion_posts(page, str(item["url"]), int(self.settings.timeout_seconds * 1000))
                        item["posts"] = posts
                        item["body"] = " ".join(str(post.get("text", "")) for post in posts)[:10000]
                        warnings.extend(post_warnings)
                    except BrowserSessionExpiredError:
                        raise
                    except BrowserExtractionError as error:
                        warnings.append(f"discussion posts could not be read: {error}")
                if len(discussions) > 10:
                    warnings.append("post retrieval was limited to the first 10 discussions")
        return {"course_id": course_id, "forum_url": forum_url, "discussions": discussions, "warnings": list(dict.fromkeys(warnings))}

    async def _discussion_posts(self, page: Page, discussion_url: str, timeout_ms: int) -> tuple[list[dict[str, object]], list[str]]:
        """Read bounded, same-origin visible posts from one discussion page."""
        await self._goto_academic_page(page, discussion_url)
        await self._require_authenticated_page(page)
        await self._wait_for_rendered(
            page,
            """() => document.querySelectorAll('[data-region="post"], .forumpost').length > 0 || /nothing to display|no posts/i.test(document.body?.innerText || '')""",
            timeout_ms,
        )
        data = await page.evaluate(r"""() => {
            const clean = value => (value || '').replace(/\s+/g, ' ').trim();
            const nodes = [...document.querySelectorAll('[data-region="post"], .forumpost')];
            const seen = new Set();
            const posts = [];
            for (const node of nodes) {
                const article = node.matches('article') ? node : node.querySelector('article') || node;
                const key = article.getAttribute('data-post-id') || article.id || clean(article.innerText).slice(0, 120);
                if (!key || seen.has(key)) continue;
                seen.add(key);
                const body = article.querySelector('[data-region="post-content"], .post-content-container, .post-content, .posting');
                const rawText = clean(body?.innerText || '');
                const text = rawText.slice(0, 10000);
                const title = clean(article.querySelector('[data-region="post-header"], .post-header, h3, h4')?.innerText || '').slice(0, 300);
                const author = clean(article.querySelector('[data-region="post-author"], .author, .user')?.innerText || '').slice(0, 200);
                const time = article.querySelector('time');
                posts.push({
                    post_key: key,
                    title: title,
                    author_display: author,
                    posted_at: time ? (time.getAttribute('datetime') || clean(time.innerText)) : '',
                    text: text,
                    truncated: rawText.length > 10000,
                });
            }
            return {posts, total: nodes.length};
        }""")
        posts = data.get("posts", []) if isinstance(data, dict) else []
        warnings: list[str] = []
        if len(posts) > 20:
            posts = posts[:20]
            warnings.append("discussion posts were limited to the first 20")
        elif not posts:
            warnings.append("no forum posts were extracted from the rendered discussion page")
        if any(post.get("truncated") for post in posts):
            warnings.append("one or more forum posts were truncated to 10000 characters")
        return posts, warnings

    async def announcements(self, course_id: int | None = None) -> dict[str, object]:
        result = await self.forum_discussions(course_id, include_posts=True)
        return {
            "course_id": result["course_id"],
            "forum_url": result["forum_url"],
            "announcements": result["discussions"],
            "warnings": result["warnings"],
        }
