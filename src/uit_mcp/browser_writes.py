"""Explicitly confirmed Moodle UI writes. No direct write API or arbitrary selectors.

Plans are short-lived and process-local. A caller must obtain actual user approval
before passing confirmed=True. The boolean is not independent proof of consent.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
import unicodedata
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from playwright.async_api import Error as PlaywrightError

from .browser_deadlines import BrowserDeadlineService
from .errors import MoodleClientError, SubmissionDisabledError

MAX_FILES = 10
MAX_BYTES = 50 * 1024 * 1024
PLAN_TTL = 300
MAX_PLANS = 16


class WriteRejected(MoodleClientError):
    """Safe rejection of an unsupported, stale, or unconfirmed action."""


@dataclass(frozen=True)
class Upload:
    name: str
    size: int
    sha256: str
    relative_path: str


@dataclass
class Plan:
    kind: str
    target: str
    account: str
    auth_signature: str | None
    snapshot: dict[str, Any]
    payload: dict[str, Any]
    expires: float


def canonical(base: str, url: str, path: str, key: str = "id") -> str:
    if not url or "\\" in url or url.startswith("//"):
        raise WriteRejected("Invalid Moodle activity URL")
    p = urlsplit(urljoin(base + "/", url))
    o = urlsplit(base)
    values = parse_qs(p.query, keep_blank_values=True)
    ids = values.get(key, [])
    if (p.scheme != "https" or p.netloc != o.netloc or p.path != path
            or p.username or p.password or p.fragment
            or len(ids) != 1 or not ids[0].isascii() or not ids[0].isdigit()
            or int(ids[0]) <= 0):
        raise WriteRejected("Expected exactly one same-origin Moodle activity identifier")
    return urlunsplit((p.scheme, p.netloc, p.path, f"{key}={int(ids[0])}", ""))


def normalize_filename(value: str) -> str:
    """Normalize filename text the same way across Moodle DOM and local paths."""
    return unicodedata.normalize("NFC", str(value)).strip()


def normalized_filenames(values: list[str]) -> list[str]:
    return sorted(normalize_filename(value) for value in values)


def read_uploads(root: Path | None, paths: list[str]) -> tuple[list[Upload], list[dict[str, Any]]]:
    """Read only explicitly staged files, with a hard aggregate byte bound."""
    if root is None:
        raise WriteRejected("Configure UIT_MCP_SUBMISSION_ROOT to a dedicated upload directory")
    if not 1 <= len(paths) <= MAX_FILES:
        raise WriteRejected("Choose between 1 and 10 files")
    try:
        try:
            root = root.resolve(strict=True)
        except FileNotFoundError:
            raise WriteRejected("Submission staging directory does not exist; create or configure it before preparing an upload") from None
        except PermissionError:
            raise WriteRejected("Submission staging directory is not readable by the MCP server") from None
        if not root.is_dir():
            raise WriteRejected("Submission staging path is not a directory")
        files: list[Upload] = []
        payloads: list[dict[str, Any]] = []
        total = 0
        names: set[str] = set()
        for relative in paths:
            # Accept slash-separated paths on Windows too; reject UNC, drive
            # letters, alternate data streams, and all parent components.
            parts = relative.replace("\\", "/").split("/")
            if any(not p or p in {".", ".."} or ":" in p for p in parts):
                raise WriteRejected("Upload paths must be relative to the staging directory")
            candidate = root.joinpath(*parts)
            cursor = root
            for part in parts:
                cursor = cursor / part
                if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
                    raise WriteRejected("Symlinks and junctions are not supported for uploads")
            path = candidate.resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file() or path.name.casefold() in names:
                raise WriteRejected("Upload file is invalid or has a duplicate basename")
            if any(part.startswith(".") for part in parts) or path.name.casefold() in {"auth-state.json", "uit-state.json"} or path.suffix.casefold() in {".pem", ".key", ".pfx", ".p12"}:
                raise WriteRejected("Hidden files and credential formats are not eligible for upload")
            size = path.stat().st_size
            if total + size > MAX_BYTES:
                raise WriteRejected("Combined upload exceeds 50 MiB")
            with path.open("rb") as stream:
                data = stream.read(MAX_BYTES - total + 1)
            if len(data) != size or total + len(data) > MAX_BYTES:
                raise WriteRejected("File changed or exceeded the upload limit")
            total += len(data)
            normalized_name = normalize_filename(path.name)
            normalized_key = normalized_name.casefold()
            if normalized_key in names:
                raise WriteRejected("Upload files contain a duplicate basename after Unicode normalization")
            names.add(normalized_key)
            files.append(Upload(normalized_name, len(data), hashlib.sha256(data).hexdigest(), relative))
            payloads.append({"name": normalized_name, "mimeType": "application/octet-stream", "buffer": data})
        return files, payloads
    except OSError:
        raise WriteRejected("A staged upload file could not be read") from None


def submission_status(value: str) -> str:
    value = value.casefold()
    if "draft" in value:
        return "draft"
    if "no submission" in value or "no attempt" in value or "not submitted" in value:
        return "not_submitted"
    if "submitted for grading" in value:
        return "submitted"
    return "unknown"


class BrowserWriteService:
    def __init__(self, browser: BrowserDeadlineService):
        self.browser = browser
        self.settings = browser.settings
        root = self.settings.submission_root
        if self.settings.submission_enabled and root is not None:
            try:
                root.mkdir(parents=True, exist_ok=True, mode=0o700)
                if root.is_symlink() or not root.is_dir():
                    raise OSError("submission staging path is not a safe directory")
            except OSError:
                raise WriteRejected("Could not initialize the configured submission staging directory") from None
        self.plans: dict[str, Plan] = {}
        self.attempts: dict[tuple[str, str], str] = {}

    def staged_files(self, paths):
        root = self.settings.submission_root
        if root is not None and self.settings.auth_state_path.resolve().is_relative_to(root.resolve()):
            raise WriteRejected("Upload directory must not contain the authentication-state file")
        return read_uploads(root, paths)

    @property
    def timeout(self) -> int:
        return int(self.settings.timeout_seconds * 1000)

    @asynccontextmanager
    async def session(self, *, quiz: bool = False):
        if not (self.settings.quiz_enabled if quiz else self.settings.submission_enabled):
            raise SubmissionDisabledError("This browser write capability is disabled")
        async with self.browser._lock:
            await self.browser.start()
            page = self.browser._page
            assert page is not None
            await self.browser.pre_action_session_check(page)
            try:
                yield page
            except PlaywrightError:
                raise WriteRejected("Moodle interaction failed; outcome may be unknown. Inspect Moodle before retrying.") from None

    async def identity(self, page) -> str:
        await self.browser._require_authenticated_page(page)
        await self.browser._remember_account(page)
        # Do not trust a cached account ID on a write path.
        live = await page.evaluate("() => String(window.M?.cfg?.userId || '')")
        if not isinstance(live, str) or not live.isdigit() or int(live) <= 0 or live != self.browser._account_scope():
            raise WriteRejected("Authenticated Moodle account could not be verified")
        if self.browser._owns_page and self.browser._auth_state_signature() != self.browser._loaded_auth_signature:
            raise WriteRejected("Authentication changed; prepare the action again")
        return live

    async def goto(self, page, url: str, path: str):
        await self.browser._goto_academic_page(page, url)
        await self.browser._require_authenticated_page(page, expected_path=path)
        if urlsplit(page.url).scheme != "https":
            raise WriteRejected("Unexpected Moodle navigation")
        return await self.identity(page)

    async def unique(self, locator):
        # No guessing, force-clicking, or broad fallback against unknown markup.
        await locator.first.wait_for(state="visible", timeout=self.timeout)
        if await locator.count() != 1 or not await locator.is_enabled():
            raise WriteRejected("Expected one available Moodle control")
        return locator

    async def click(self, page, locator):
        control = await self.unique(locator)
        allowed = await control.evaluate("""el => {
            const f = el.form || el.closest('form');
            const url = el.getAttribute('formaction') || (f && f.action) || el.getAttribute('href');
            if (!url) return true;
            const dest = new URL(url, location.href);
            return dest.protocol === 'https:' && dest.origin === location.origin;
        }""")
        if not allowed:
            raise WriteRejected("Moodle control targets an external origin")
        await self.identity(page)
        if urlsplit(page.url).scheme != "https":
            raise WriteRejected("Unexpected Moodle origin")
        await control.click(timeout=self.timeout)

    def remember(self, kind, target, account, snapshot, payload):
        now = time.monotonic()
        self.plans = {k: p for k, p in self.plans.items() if p.expires > now}
        if len(self.plans) >= MAX_PLANS:
            raise WriteRejected("Too many pending actions; wait for expiry or restart")
        token = secrets.token_urlsafe(24)
        self.plans[token] = Plan(kind, target, account, self.browser._loaded_auth_signature,
                                 snapshot, payload, now + PLAN_TTL)
        return token

    def consume(self, token, kind, confirmed):
        if confirmed is not True:
            raise WriteRejected("Explicit user approval is required")
        plan = self.plans.pop(token, None)
        if plan is None or plan.kind != kind or plan.expires <= time.monotonic():
            raise WriteRejected("Prepared action is invalid, expired, or already used")
        if plan.auth_signature != self.browser._loaded_auth_signature:
            raise WriteRejected("Authentication changed; prepare the action again")
        return plan

    async def assignment_view(self, page, target):
        account = await self.goto(page, target, "/mod/assign/view.php")
        if canonical(self.settings.base_url, page.url, "/mod/assign/view.php") != target:
            raise WriteRejected("Moodle displayed a different assignment")
        if parse_qs(urlsplit(page.url).query).get("action", ["view"])[0] not in {"view", ""}:
            raise WriteRejected("Expected the assignment overview")
        state = await page.evaluate(r"""() => {
            const clean = s => (s || '').replace(/\s+/g, ' ').trim();
            const rows = [...document.querySelectorAll('.submissionstatustable tr')];
            const row = label => rows.find(r => clean(r.children[0]?.innerText).toLowerCase() === label);
            const files = row('file submissions');
            return {
                title: clean(document.querySelector('h1')?.innerText),
                dates: clean(document.querySelector('.activity-dates')?.innerText),
                status: clean(row('submission status')?.children[1]?.innerText),
                modified: clean(row('last modified')?.children[1]?.innerText),
                attachments: files ? [...files.querySelectorAll('a[href*="/pluginfile.php/"]')].map(a => ({
                    name: clean(a.innerText), href: a.getAttribute('href') || ''
                })).filter(a => a.name) : [],
                requirements: clean(document.querySelector('#intro, .activity-description')?.innerText).slice(0, 12000)
            };
        }""")
        if not state.get("title") or not state.get("status"):
            raise WriteRejected("Assignment identity or submission status is not visible")
        state["attachments"] = [
            {"name": normalize_filename(item["name"]), "identity": self._attachment_identity(item.get("href", ""))}
            for item in state.pop("attachments", [])
        ]
        state["files"] = [item["name"] for item in state["attachments"]]
        state["attachment_fingerprints"] = sorted(
            f"{item['name']}:{item['identity']}" for item in state["attachments"]
        )
        state["status_code"] = submission_status(state["status"])
        return account, state

    def _attachment_identity(self, href: str) -> str:
        """Fingerprint only same-origin attachment paths; never retain raw URLs in plans."""
        target = urlsplit(urljoin(self.settings.base_url + "/", href))
        origin = urlsplit(self.settings.base_url)
        if target.scheme != "https" or target.netloc != origin.netloc or not target.path.startswith("/pluginfile.php/"):
            return ""
        return hashlib.sha256(target.path.encode("utf-8")).hexdigest()

    @staticmethod
    def _public_assignment_state(state: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in state.items() if key != "attachment_fingerprints"}

    async def loaded_file_manager(self, page):
        """Wait for Moodle's own filemanager initialization before reading its draft list."""
        manager = page.locator(".filemanager.fm-loaded:visible")
        await manager.first.wait_for(state="visible", timeout=self.timeout)
        if await manager.count() != 1:
            raise WriteRejected("Expected one initialized Moodle submission file manager")
        return manager

    async def prepare_submission(self, assignment_url: str, files: list[str],
                                 mode: Literal["add", "replace", "finalize"] = "add"):
        target = canonical(self.settings.base_url, assignment_url, "/mod/assign/view.php")
        if mode not in {"add", "replace", "finalize"} or (mode == "finalize" and files):
            raise WriteRejected("Invalid submission mode")
        async with self.session() as page:
            account, state = await self.assignment_view(page, target)
            if state["status_code"] == "unknown":
                raise WriteRejected("Unknown submission status; inspect Moodle manually")
            if mode == "finalize":
                if state["status_code"] != "draft" or not state["files"]:
                    raise WriteRejected("Expected a draft with visible submitted files")
                await self.unique(self.action(page, "Submit assignment"))
                staged = []
                draft_diagnostics = None
            else:
                if state["status_code"] == "submitted" and mode != "replace":
                    raise WriteRejected("Existing submitted files require explicit replacement; Moodle must allow editing")
                if mode == "add" and state["files"]:
                    raise WriteRejected("Existing files found; use explicit replacement or Moodle manually")
                await self.click(page, self.action(page, "Edit submission" if state["status_code"] in {"draft", "submitted"} else "Add submission"))
                manager = await self.loaded_file_manager(page)
                draft_diagnostics = await self.manager_diagnostics(manager)
                draft_files = [item["name"] for item in draft_diagnostics["attachments"]]
                if mode == "add" and draft_files:
                    raise WriteRejected("Existing editable draft files found; use explicit replacement")
                staged, _ = self.staged_files(files)
            token = self.remember("assignment", target, account, state,
                                  {"mode": mode, "files": files, "staged": staged,
                                   "draft_diagnostics": draft_diagnostics,
                                   "draft_files": draft_diagnostics["normalized_filenames"] if draft_diagnostics else []})
            result = {"approval_id": token, "expires_in_seconds": PLAN_TTL,
                    "assignment_url": target, "assignment": self._public_assignment_state(state),
                    "mode": mode, "files": [vars(f) for f in staged],
                    "warning": "Save changes may submit directly for grading. Replacement removes the current editable files. Do not confirm until the user approves."}
            if draft_diagnostics is not None:
                result["draft_diagnostics"] = draft_diagnostics
            return result

    @staticmethod
    def action(page, name):
        return page.get_by_role("button", name=name, exact=True).or_(
            page.get_by_role("link", name=name, exact=True))

    async def manager_names(self, manager):
        return await manager.locator(".fp-filename").evaluate_all(
            "els => els.filter(e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden').map(e => e.innerText.trim())")

    async def _stable_manager_names(self, manager) -> list[str]:
        """Wait until Moodle's asynchronously populated visible file list settles."""
        deadline = time.monotonic() + min(5.0, self.settings.timeout_seconds)
        previous: list[str] | None = None
        stable_since: float | None = None
        while time.monotonic() < deadline:
            names = await self.manager_names(manager)
            now = time.monotonic()
            if names == previous:
                if stable_since is not None and now - stable_since >= 0.4:
                    return names
            else:
                previous = names
                stable_since = now
            await asyncio.sleep(0.1)
        raise WriteRejected("Moodle's editable file list did not stabilize; no changes were made")

    async def manager_diagnostics(self, manager) -> dict[str, Any]:
        """Read visible Moodle file-manager identity and file metadata without changing it."""
        raw = await manager.evaluate(r"""root => {
            const visible = el => !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
            const files = [...root.querySelectorAll('.fp-content .fp-file')].filter(visible).map(file => {
                const nameNode = file.querySelector('.fp-filename');
                const info = file.querySelector('.fp-fileinfo');
                const idNode = file.matches('[data-id], [data-fileid]') ? file : file.querySelector('[data-id], [data-fileid]');
                const sizeText = (info?.innerText || '').replace(/\\s+/g, ' ').trim();
                const rawSize = file.getAttribute('data-filesize') || file.getAttribute('data-size') ||
                    info?.getAttribute('data-filesize') || info?.getAttribute('data-size');
                const parsedSize = rawSize !== null && rawSize !== undefined && /^\\d+$/.test(rawSize)
                    ? Number(rawSize) : null;
                return {
                    name: (nameNode?.innerText || file.getAttribute('data-filename') || '').replace(/\\s+/g, ' ').trim(),
                    identifier: idNode?.getAttribute('data-fileid') || idNode?.getAttribute('data-id') || null,
                    size_bytes: parsedSize,
                    size_display: sizeText || null
                };
            }).filter(file => file.name);
            const rawMaxFiles = root.getAttribute('data-maxfiles') || root.getAttribute('data-max-files');
            const maxFiles = rawMaxFiles !== null && /^-?\d+$/.test(rawMaxFiles) ? Number(rawMaxFiles) : null;
            return {
                draft_id: root.getAttribute('data-draftid') || root.getAttribute('data-draft-id') || null,
                manager_id: root.getAttribute('data-clientid') || root.id || null,
                max_files: maxFiles,
                attachments: files
            };
        }""")
        attachments = []
        for item in raw.get("attachments", []):
            name = normalize_filename(str(item.get("name", "")))
            size = item.get("size_bytes")
            attachments.append({
                "name": name,
                "normalized_name": name,
                "identifier": str(item["identifier"]) if item.get("identifier") is not None else None,
                "size_bytes": int(size) if isinstance(size, (int, float)) and size >= 0 else None,
                "size_display": item.get("size_display"),
            })
        if hasattr(manager, "locator"):
            # The live file-manager list is the concurrency guard's source of
            # truth. Some Moodle themes render a visible .fp-filename without
            # the usual .fp-content .fp-file wrapper, so metadata extraction
            # alone can incorrectly report an empty draft.
            metadata_by_name: dict[str, list[dict[str, Any]]] = {}
            for item in attachments:
                metadata_by_name.setdefault(item["normalized_name"], []).append(item)
            visible_attachments = []
            for visible_name in await self._stable_manager_names(manager):
                name = normalize_filename(visible_name)
                matches = metadata_by_name.get(name, [])
                visible_attachments.append(matches.pop(0) if matches else {
                    "name": name,
                    "normalized_name": name,
                    "identifier": None,
                    "size_bytes": None,
                    "size_display": None,
                })
            attachments = visible_attachments
        return {
            "draft_id": str(raw["draft_id"]) if raw.get("draft_id") is not None else None,
            "manager_id": str(raw["manager_id"]) if raw.get("manager_id") is not None else None,
            "max_files": int(raw["max_files"]) if isinstance(raw.get("max_files"), (int, float)) else None,
            "attachments": attachments,
            "normalized_filenames": normalized_filenames([item["name"] for item in attachments]),
        }

    async def upload_one(self, page, manager, payload):
        await self.click(page, manager.locator(".fp-btn-add:visible a:visible, a.fp-btn-add:visible, button.fp-btn-add:visible, .fp-add:visible a:visible, a.fp-add:visible"))
        picker = page.locator(".file-picker:visible")
        await self.click(page, picker.get_by_text("Upload a file", exact=True))
        input_file = picker.locator('input[type="file"]')
        await input_file.first.wait_for(state="attached", timeout=self.timeout)
        if await input_file.count() != 1 or not await input_file.is_enabled():
            raise WriteRejected("Expected one enabled upload field in the Moodle file picker")
        await input_file.set_input_files(payload, timeout=self.timeout)
        await self.click(page, picker.get_by_role("button", name="Upload this file", exact=True))
        await manager.locator(".fp-filename").filter(has_text=re.compile(r"^" + re.escape(payload["name"]) + r"$")).first.wait_for(
            state="visible", timeout=self.timeout)

    async def remove_one(self, page, manager, name):
        active_step = "locating visible filename"
        confirmation_attempted = False
        filename = manager.locator(".fp-filename:visible").filter(
            has_text=re.compile(r"^" + re.escape(normalize_filename(name)) + r"$"))
        try:
            count = await filename.count()
            if count != 1:
                raise WriteRejected(f"Removal step {active_step} expected one match; count={count}")
            active_step = "selecting filename"
            await self.click(page, filename)

            active_step = "locating selected file container"
            selected = page.locator(".fp-select:visible")
            selected_count = await selected.count()
            if selected_count != 1:
                raise WriteRejected(f"Removal step {active_step} expected one visible container; count={selected_count}")

            active_step = "locating visible delete control"
            delete_selector = ".fp-select:visible .fp-file-delete:visible"
            delete_control = page.locator(delete_selector)
            delete_count = await delete_control.count()
            if delete_count != 1:
                raise WriteRejected(f"Removal step {active_step} expected one control; count={delete_count}")
            if not await delete_control.is_enabled():
                raise WriteRejected(f"Removal step {active_step} found a disabled delete control")
            active_step = "clicking delete control"
            native_confirmation_seen = False

            async def accept_native_confirmation(dialog):
                nonlocal native_confirmation_seen
                if dialog.type == "confirm":
                    native_confirmation_seen = True
                    await dialog.accept()

            page.on("dialog", accept_native_confirmation)
            try:
                await self.click(page, delete_control)
            finally:
                page.remove_listener("dialog", accept_native_confirmation)

            if native_confirmation_seen:
                active_step = "waiting for attachment to disappear"
                try:
                    await filename.first.wait_for(state="hidden", timeout=self.timeout)
                except PlaywrightError:
                    visible_after_timeout = await self.manager_names(manager)
                    if normalize_filename(name) in normalized_filenames(visible_after_timeout):
                        raise WriteRejected(
                            f"Removal step {active_step}: native Moodle confirmation accepted but filename remains visible"
                        ) from None
                active_step = "verifying refreshed attachment filenames"
                visible_names = await self.manager_names(manager)
                if normalize_filename(name) in normalized_filenames(visible_names):
                    raise WriteRejected(f"Removal step {active_step}: filename remains visible after native confirmation")
                return visible_names

            active_step = "waiting for visible confirmation dialog"
            confirm_dialog = page.locator(".fp-dlg:visible")
            await confirm_dialog.first.wait_for(state="visible", timeout=self.timeout)
            dialog_count = await confirm_dialog.count()
            if dialog_count != 1:
                raise WriteRejected(f"Removal step {active_step} expected one dialog; count={dialog_count}")

            active_step = "locating Moodle confirmation control"
            confirm_selector = ".fp-dlg:visible .fp-dlg-butconfirm:visible"
            confirm = page.locator(confirm_selector)
            confirm_count = await confirm.count()
            if confirm_count != 1:
                raise WriteRejected(f"Removal step {active_step} expected one confirmation button; count={confirm_count}")
            if not await confirm.is_enabled():
                raise WriteRejected(f"Removal step {active_step} confirmation button is disabled")

            active_step = "confirming Moodle file deletion"
            confirmation_attempted = True
            await self.click(page, confirm)
            active_step = "waiting for confirmation dialog to close"
            await confirm_dialog.first.wait_for(state="hidden", timeout=self.timeout)

            active_step = "waiting for attachment to disappear"
            try:
                await filename.first.wait_for(state="hidden", timeout=self.timeout)
            except PlaywrightError:
                visible_after_timeout = await self.manager_names(manager)
                if normalize_filename(name) in normalized_filenames(visible_after_timeout):
                    raise WriteRejected(
                        f"Removal step {active_step}: confirmed delete but filename remains visible"
                    ) from None

            active_step = "verifying refreshed attachment filenames"
            visible_names = await self.manager_names(manager)
            if normalize_filename(name) in normalized_filenames(visible_names):
                raise WriteRejected(f"Removal step {active_step}: filename remains visible after delete")
            return visible_names
        except PlaywrightError:
            outcome = ("outcome may be unknown; inspect Moodle before retrying" if confirmation_attempted
                       else "delete was not confirmed")
            raise WriteRejected(f"Removal step {active_step} failed; {outcome}") from None

    @staticmethod
    def _diagnostic_url(url: str) -> str:
        parsed = urlsplit(url)
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    @staticmethod
    def _diagnostic_page_url(url: str) -> str:
        parsed = urlsplit(url)
        sensitive = {"sesskey", "token", "access_token", "refresh_token", "password", "authorization", "cookie"}
        query = urlencode([
            (key, "[redacted]" if key.casefold() in sensitive else value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        ])
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))

    @staticmethod
    def _diagnostic_text(text: str) -> str:
        return re.sub(r"(?i)\b(sesskey|token|password|authorization|cookie)(\s*[:=]\s*)[^\s,;]+",
                      r"\1\2[redacted]", text)[:500]

    async def diagnose_submission_file_removal(self, assignment_url: str, filename: str) -> dict[str, Any]:
        """Open the Moodle delete confirmation, gather diagnostics, and stop before confirming."""
        target = canonical(self.settings.base_url, assignment_url, "/mod/assign/view.php")
        requested_name = normalize_filename(filename)
        if not requested_name:
            raise WriteRejected("Choose the exact submitted filename to inspect")
        result: dict[str, Any] = {
            "assignment_url": target,
            "visible_file_manager_filenames": [],
            "selected_filename": None,
            "selected_container_count": 0,
            "delete_control_selector": ".fp-select:visible .fp-file-delete:visible",
            "delete_control_count": 0,
            "visible_confirmation_dialog_selector": ".fp-dlg:visible",
            "confirmation_dialog_text": "",
            "visible_confirmation_buttons": [],
            "current_page_url": "",
            "console_errors": [],
            "failed_network_requests": [],
            "native_dialogs": [],
            "steps": [],
            "failed_step": None,
        }
        async with self.session() as page:
            active_step = "attaching browser diagnostics"
            seen_network: set[tuple[str, str, int | None, str | None]] = set()

            def on_console(message):
                if getattr(message, "type", "") == "error":
                    result["console_errors"].append(self._diagnostic_text(str(getattr(message, "text", ""))))

            def add_network(request, status=None, failure=None):
                method = str(getattr(request, "method", ""))
                url = self._diagnostic_url(str(getattr(request, "url", "")))
                record = (method, url, status, failure)
                if record not in seen_network:
                    seen_network.add(record)
                    result["failed_network_requests"].append({
                        "method": method, "url": url, "status": status, "failure": failure,
                    })

            def on_request_failed(request):
                failure = getattr(request, "failure", None)
                add_network(request, failure=str(failure) if failure else "request failed")

            def on_response(response):
                status = int(getattr(response, "status", 0))
                if status >= 400:
                    add_network(response.request, status=status, failure="HTTP error response")

            async def on_dialog(dialog):
                item = {"type": str(dialog.type), "message": self._diagnostic_text(str(dialog.message))}
                result["native_dialogs"].append(item)
                # The diagnostic must never accept a destructive confirmation.
                await dialog.dismiss()

            page.on("console", on_console)
            page.on("requestfailed", on_request_failed)
            page.on("response", on_response)
            page.on("dialog", on_dialog)

            def step(name: str, status: str, **details):
                result["steps"].append({"step": name, "status": status, **details})

            try:
                active_step = "opening assignment"
                account, state = await self.assignment_view(page, target)
                step(active_step, "ok", assignment_status=state["status_code"])
                if state["status_code"] not in {"submitted", "draft"}:
                    step("opening editable submission", "blocked", reason="no editable submission")
                    result["failed_step"] = "opening editable submission"
                    return result
                active_step = "opening editable submission"
                label = "Edit submission"
                await self.click(page, self.action(page, label))
                manager = await self.loaded_file_manager(page)
                active_step = "reading file-manager filenames"
                filenames = await self.manager_names(manager)
                result["visible_file_manager_filenames"] = filenames
                step(active_step, "ok", filenames=filenames)

                active_step = "locating target filename"
                target_locator = manager.locator(".fp-filename:visible").filter(
                    has_text=re.compile(r"^" + re.escape(requested_name) + r"$"))
                target_count = await target_locator.count()
                if target_count != 1:
                    step(active_step, "failed", count=target_count)
                    result["failed_step"] = active_step
                    return result
                step(active_step, "ok", count=target_count)

                active_step = "selecting target filename"
                await self.click(page, target_locator)
                selected = page.locator(".fp-select:visible")
                result["selected_container_count"] = await selected.count()
                if result["selected_container_count"] != 1:
                    step(active_step, "failed", selected_container_count=result["selected_container_count"])
                    result["failed_step"] = active_step
                    return result
                name_input = selected.locator(".fp-saveas input")
                if await name_input.count() == 1:
                    result["selected_filename"] = normalize_filename(await name_input.input_value())
                step(active_step, "ok", selected_filename=result["selected_filename"],
                     selected_container_count=result["selected_container_count"])
                if result["selected_filename"] != requested_name:
                    step("verifying selected filename", "failed", expected=requested_name,
                         observed=result["selected_filename"])
                    result["failed_step"] = "verifying selected filename"
                    return result

                active_step = "locating visible delete control"
                delete_control = page.locator(result["delete_control_selector"])
                result["delete_control_count"] = await delete_control.count()
                if result["selected_container_count"] != 1 or result["delete_control_count"] != 1:
                    step(active_step, "failed", selector=result["delete_control_selector"],
                         count=result["delete_control_count"])
                    result["failed_step"] = active_step
                    return result
                if not await delete_control.is_enabled():
                    step(active_step, "failed", selector=result["delete_control_selector"],
                         count=result["delete_control_count"], disabled=True)
                    result["failed_step"] = active_step
                    return result
                step(active_step, "ok", selector=result["delete_control_selector"], count=1, disabled=False)

                active_step = "opening delete confirmation without confirming"
                await self.click(page, delete_control)
                if result["native_dialogs"]:
                    item = result["native_dialogs"][-1]
                    step(active_step, "stopped_before_confirmation", native_dialog=item)
                    return result
                confirmation = page.locator(result["visible_confirmation_dialog_selector"])
                await confirmation.first.wait_for(state="visible", timeout=self.timeout)
                if await confirmation.count() != 1:
                    step(active_step, "failed", dialog_count=await confirmation.count())
                    result["failed_step"] = active_step
                    return result
                result["confirmation_dialog_text"] = (await confirmation.first.locator(".fp-dlg-text").inner_text()).strip()
                result["visible_confirmation_buttons"] = await confirmation.first.locator("button:visible").evaluate_all(
                    "els => els.map(el => ({text: (el.innerText || '').trim(), classes: el.className, disabled: !!el.disabled}))")
                step(active_step, "stopped_before_confirmation",
                     dialog_text=result["confirmation_dialog_text"],
                     buttons=result["visible_confirmation_buttons"])
                return result
            except (PlaywrightError, WriteRejected) as exc:
                step(active_step, "failed", error=self._diagnostic_text(str(exc)))
                result["failed_step"] = active_step
                return result
            finally:
                result["current_page_url"] = self._diagnostic_page_url(str(page.url))
                page.remove_listener("console", on_console)
                page.remove_listener("requestfailed", on_request_failed)
                page.remove_listener("response", on_response)
                page.remove_listener("dialog", on_dialog)

    async def prepare_submission_file_removal(self, assignment_url: str, filename: str):
        target = canonical(self.settings.base_url, assignment_url, "/mod/assign/view.php")
        requested_name = normalize_filename(filename)
        if not requested_name:
            raise WriteRejected("Choose the exact submitted filename to remove")
        async with self.session() as page:
            account, state = await self.assignment_view(page, target)
            if state["status_code"] not in {"draft", "submitted"}:
                raise WriteRejected("Expected an editable draft or submitted assignment")
            await self.click(page, self.action(page, "Edit submission"))
            manager = await self.loaded_file_manager(page)
            names = normalized_filenames(await self.manager_names(manager))
            if names.count(requested_name) != 1:
                raise WriteRejected("The exact filename must appear once in the editable submission")
            token = self.remember("assignment_file_removal", target, account, state,
                                  {"filename": requested_name, "draft_files": names})
            return {"approval_id": token, "expires_in_seconds": PLAN_TTL,
                    "assignment_url": target, "assignment": self._public_assignment_state(state),
                    "file": requested_name, "draft_files": names,
                    "warning": "Removing this file changes the assignment submission. Do not confirm until the user approves."}

    async def remove_submission_file(self, approval_id: str, confirmed: bool):
        progress: dict[str, str | None] = {"active_step": "starting browser session", "last_completed_step": None}
        async with self.session() as page:
            try:
                progress["active_step"] = "validating approval"
                plan = self.consume(approval_id, "assignment_file_removal", confirmed)
                account, old = await self._tracked_step(
                    progress, "revalidating assignment state", self.assignment_view(page, plan.target))
                if account != plan.account or old != plan.snapshot:
                    raise WriteRejected("Assignment, account, or existing submission changed; prepare again")
                filename = plan.payload["filename"]
                await self._tracked_step(progress, "opening Edit submission",
                                         self.click(page, self.action(page, "Edit submission")))
                await self.browser._require_authenticated_page(page, expected_path="/mod/assign/view.php")
                if canonical(self.settings.base_url, page.url, "/mod/assign/view.php") != plan.target:
                    raise WriteRejected("Unexpected assignment edit page")
                manager = await self._tracked_step(progress, "loading editable file manager", self.loaded_file_manager(page))
                before = await self._tracked_step(progress, "checking editable draft", self.manager_names(manager))
                if normalized_filenames(before) != plan.payload["draft_files"] or normalized_filenames(before).count(filename) != 1:
                    raise WriteRejected("Editable draft changed after preparation; prepare the removal again")
                await self._tracked_step(progress, f"removing attachment {filename}", self.remove_one(page, manager, filename))
                after = await self._tracked_step(progress, "verifying refreshed filenames", self.manager_names(manager))
                expected = list(plan.payload["draft_files"])
                expected.remove(filename)
                if normalized_filenames(after) != normalized_filenames(expected):
                    raise WriteRejected("Editable draft differs from the prepared removal; changes were not saved")
                await self._tracked_step(progress, "clicking Save changes",
                                         self.click(page, self.action(page, "Save changes")), "clicked Save changes")
                _, updated = await self._tracked_step(
                    progress, "verifying saved assignment state", self.assignment_view(page, plan.target))
                verified = filename not in updated["files"]
                return {"verified": verified, "status": updated["status_code"],
                        "assignment_url": plan.target, "removed_file": filename,
                        "files": updated["files"],
                        "warning": None if verified else "Outcome uncertain; inspect Moodle before any further write"}
            except PlaywrightError:
                active = progress["active_step"] or "unknown browser interaction"
                last = progress["last_completed_step"] or "none"
                raise WriteRejected(
                    f"Moodle interaction failed during {active}; last completed step: {last}. "
                    "Outcome may be unknown. Inspect Moodle before retrying."
                ) from None

    @staticmethod
    async def _tracked_step(progress: dict[str, str | None], label: str, awaitable,
                            completed_label: str | None = None):
        progress["active_step"] = label
        result = await awaitable
        progress["last_completed_step"] = completed_label or label
        progress["active_step"] = None
        return result

    async def submit_assignment(self, approval_id: str, confirmed: bool):
        progress: dict[str, str | None] = {"active_step": "starting browser session", "last_completed_step": None}
        try:
            async with self.session() as page:
                progress["active_step"] = "validating approval"
                try:
                    return await self._submit_assignment_in_session(page, approval_id, confirmed, progress)
                except PlaywrightError:
                    active = progress["active_step"] or "unknown browser interaction"
                    last = progress["last_completed_step"] or "none"
                    raise WriteRejected(
                        f"Moodle interaction failed during {active}; last completed step: {last}. "
                        "Outcome may be unknown. Inspect Moodle before retrying."
                    ) from None
        except PlaywrightError:
            active = progress["active_step"] or "browser session setup"
            last = progress["last_completed_step"] or "none"
            raise WriteRejected(
                f"Moodle interaction failed during {active}; last completed step: {last}. "
                "Outcome may be unknown. Inspect Moodle before retrying."
            ) from None

    async def _submit_assignment_in_session(self, page, approval_id: str, confirmed: bool,
                                            progress: dict[str, str | None]):
        plan = self.consume(approval_id, "assignment", confirmed)
        account, old = await self._tracked_step(
            progress, "revalidating assignment state", self.assignment_view(page, plan.target))
        if account != plan.account or old != plan.snapshot:
            raise WriteRejected("Assignment, account, or existing submission changed; prepare again")
        mode = plan.payload["mode"]
        if mode == "finalize":
            await self._tracked_step(progress, "clicking Submit assignment", self.click(page, self.action(page, "Submit assignment")))
            # Moodle may require an academic-integrity declaration. Never
            # attest on the student's behalf or click an unknown dialog.
            if await page.locator('input[type="checkbox"]:visible').count():
                raise WriteRejected("Moodle requires a declaration; finish manually. Final outcome is not verified.")
            if not await page.locator(".submissionstatustable:visible").count():
                await self._tracked_step(progress, "clicking Continue", self.click(page, self.action(page, "Continue")))
            expected = old["files"]
        else:
            staged, payloads = self.staged_files(plan.payload["files"])
            if staged != plan.payload["staged"]:
                raise WriteRejected("A staged file changed after approval")
            edit_label = "Edit submission" if old["status_code"] in {"draft", "submitted"} else "Add submission"
            await self._tracked_step(progress, f"opening {edit_label} form", self.click(page, self.action(page, edit_label)))
            await self.browser._require_authenticated_page(page, expected_path="/mod/assign/view.php")
            if canonical(self.settings.base_url, page.url, "/mod/assign/view.php") != plan.target:
                raise WriteRejected("Unexpected assignment edit page")
            if await page.locator('input[type="checkbox"]:visible').count():
                raise WriteRejected("Submission requires additional declarations; use Moodle manually")
            manager = await self._tracked_step(progress, "loading editable file manager", self.loaded_file_manager(page))
            observed_diagnostics = await self._tracked_step(
                progress, "reading editable draft baseline", self.manager_diagnostics(manager))
            current = [item["name"] for item in observed_diagnostics["attachments"]]
            prepared_diagnostics = plan.payload["draft_diagnostics"]
            comparison = {
                "fields": ["normalized_filenames"],
                "prepared": plan.payload["draft_files"],
                "observed": observed_diagnostics["normalized_filenames"],
                "matches": observed_diagnostics["normalized_filenames"] == plan.payload["draft_files"],
                "draft_id_changed": prepared_diagnostics["draft_id"] != observed_diagnostics["draft_id"],
            }
            draft_diagnostics = {
                "prepared": prepared_diagnostics,
                "observed": observed_diagnostics,
                "comparison": comparison,
            }
            if not comparison["matches"]:
                details = json.dumps(draft_diagnostics, ensure_ascii=False, separators=(",", ":"))
                raise WriteRejected("Editable submission draft changed after preparation; diagnostics=" + details)

            max_files = observed_diagnostics.get("max_files")
            if max_files is not None and max_files >= 0 and len(staged) > max_files:
                raise WriteRejected("Staged files exceed Moodle's visible attachment count limit")
            current_keys = [normalize_filename(name) for name in current]
            staged_keys = [normalize_filename(item.name) for item in staged]
            has_name_collision = bool(set(current_keys).intersection(staged_keys))
            within_visible_limit = (max_files is None or max_files < 0
                                    or len(current) + len(staged) <= max_files)
            upload_first = mode != "replace" or (within_visible_limit and not has_name_collision)
            expected_working = Counter(current_keys)

            async def upload_and_verify(payload):
                nonlocal expected_working
                before = await self._tracked_step(
                    progress, "reading editable file list before upload", self.manager_names(manager))
                if Counter(normalize_filename(name) for name in before) != expected_working:
                    raise WriteRejected("Editable draft changed before upload; existing attachments were left in place")
                await self._tracked_step(
                    progress, f"uploading staged attachment {payload['name']}",
                    self.upload_one(page, manager, payload), f"uploaded staged attachment {payload['name']}")
                after = await self._tracked_step(
                    progress, f"reading editable file list after uploading {payload['name']}",
                    self.manager_names(manager), f"read editable file list after uploading {payload['name']}")
                expected_after = expected_working.copy()
                expected_after[normalize_filename(payload["name"])] += 1
                actual_after = Counter(normalize_filename(name) for name in after)
                if actual_after != expected_after:
                    raise WriteRejected(
                        f"Uploaded attachment {payload['name']} was not independently visible; "
                        "existing attachments were left in the editable draft"
                    )
                expected_working = expected_after
                progress["last_completed_step"] = f"verified staged attachment {payload['name']}"

            async def remove_originals():
                nonlocal expected_working
                for name in current:
                    before = await self._tracked_step(
                        progress, "checking editable draft before removing original", self.manager_names(manager))
                    if Counter(normalize_filename(item) for item in before) != expected_working:
                        raise WriteRejected("Editable draft changed before original attachments could be removed")
                    await self._tracked_step(
                        progress, f"removing existing attachment {name}", self.remove_one(page, manager, name),
                        f"removed existing attachment {name}")
                    key = normalize_filename(name)
                    expected_working[key] -= 1
                    if expected_working[key] <= 0:
                        del expected_working[key]
                    after = await self._tracked_step(
                        progress, "verifying original attachment removal", self.manager_names(manager))
                    if Counter(normalize_filename(item) for item in after) != expected_working:
                        raise WriteRejected("Editable draft changed while removing original attachments")

            if mode == "replace" and not upload_first:
                await remove_originals()
            for payload in payloads:
                await upload_and_verify(payload)
            if mode == "replace" and upload_first:
                after_uploads = await self._tracked_step(
                    progress, "checking editable draft before removing originals", self.manager_names(manager),
                    "checked editable draft before removing originals")
                expected_with_uploads = Counter(normalize_filename(name) for name in current)
                expected_with_uploads.update(normalize_filename(item.name) for item in staged)
                if Counter(normalize_filename(name) for name in after_uploads) != expected_with_uploads:
                    raise WriteRejected("Editable draft changed before original attachments could be removed")
                await remove_originals()
            expected = [f.name for f in staged]
            visible_names = await self._tracked_step(progress, "checking editable draft file list", self.manager_names(manager))
            if normalized_filenames(visible_names) != normalized_filenames(expected):
                raise WriteRejected("Draft file list differs; changes were not saved")
            await self._tracked_step(progress, "clicking Save changes",
                                     self.click(page, self.action(page, "Save changes")), "clicked Save changes")
        # Fresh page read: never interpret an upload or click as a receipt.
        account, updated = await self._tracked_step(
            progress, "verifying saved assignment state", self.assignment_view(page, plan.target))
        verified = (account == plan.account and normalized_filenames(updated["files"]) == normalized_filenames(expected)
                    and updated["status_code"] in {"draft", "submitted"}
                    and (mode != "finalize" or updated["status_code"] == "submitted"))
        if mode == "replace" and normalized_filenames(old["files"]) == normalized_filenames(expected):
            # Same-name replacements require an observable modification.
            verified = verified and bool(updated["modified"]) and updated["modified"] != old["modified"]
            old_attachments = set(old.get("attachment_fingerprints", []))
            new_attachments = set(updated.get("attachment_fingerprints", []))
            if old_attachments and new_attachments:
                verified = verified and old_attachments != new_attachments
        return {"verified": verified, "status": updated["status_code"],
                "assignment_url": plan.target, "files": updated["files"],
                **({"draft_diagnostics": draft_diagnostics} if mode != "finalize" else {}),
                "verification": "Visible filenames and submission status only; server-side hashes are not verified.",
                "needs_finalization": updated["status_code"] == "draft",
                "warning": None if verified else "Outcome uncertain; inspect Moodle before any retry"}

    async def verify_submission(self, assignment_url: str):
        target = canonical(self.settings.base_url, assignment_url, "/mod/assign/view.php")
        async with self.session() as page:
            _, state = await self.assignment_view(page, target)
            return {"assignment_url": target, **self._public_assignment_state(state)}

    async def quiz_view(self, page, target):
        account = await self.goto(page, target, "/mod/quiz/view.php")
        if canonical(self.settings.base_url, page.url, "/mod/quiz/view.php") != target:
            raise WriteRejected("Moodle displayed a different quiz")
        result = await page.evaluate("""() => ({
            title: (document.querySelector('h1')?.innerText || '').trim(),
            conditions: (document.querySelector('.quizinfo')?.innerText || '').slice(0, 8000),
            dates: (document.querySelector('.activity-dates')?.innerText || '').slice(0, 2000),
            attempts: (document.querySelector('.quizattemptsummary')?.innerText || '').slice(0, 8000)
        })""")
        if not result["title"]:
            raise WriteRejected("Quiz title is not visible")
        return account, result

    async def quiz_snapshot(self, page, *, summary=False):
        path = "/mod/quiz/summary.php" if summary else "/mod/quiz/attempt.php"
        await self.browser._require_authenticated_page(page, expected_path=path)
        await self.identity(page)
        if summary:
            text = await page.locator("table.quizsummaryofattempt").inner_text(timeout=self.timeout)
            return {"summary": text[:12000], "attempt_page": canonical(self.settings.base_url, page.url, path, "attempt")}
        # Only visible question text and enabled user answer controls. No
        # hidden inputs, feedback markup, correct-answer data or arbitrary JS.
        questions = await page.evaluate(r"""() => {
            const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
            const label = e => {
                const direct = [...(e.labels || [])].filter(visible).map(l => l.innerText).join(' ');
                const referenced = (e.getAttribute('aria-labelledby') || '').split(/\s+/)
                    .map(id => document.getElementById(id)).filter(l => l && visible(l))
                    .map(l => l.innerText).join(' ');
                return (direct || referenced || e.getAttribute('aria-label') || '').slice(0, 2000);
            };
            return [...document.querySelectorAll('.que[id]')].filter(visible).slice(0,101).map(q => {
                const supportedTypes = ['radio','checkbox','text','number','textarea','select-one'];
                const unsupported = new Set();
                const answerArea = q.querySelector('.answer') || q;
                for (const e of answerArea.querySelectorAll('input, select, textarea, iframe, [contenteditable="true"], canvas, [role="slider"], .ddarea, .dropzone, .drag-and-drop, .match, object, embed')) {
                    if (!visible(e)) continue;
                    if (e.tagName === 'INPUT') {
                        const inputType = (e.type || 'text').toLowerCase();
                        if (!supportedTypes.includes(inputType) && !['hidden','button','submit','reset'].includes(inputType)) unsupported.add('input[type=' + inputType + ']');
                    } else if (e.tagName === 'SELECT' && e.multiple) unsupported.add('select[multiple]');
                    else if (e.tagName === 'TEXTAREA' && e.readOnly) unsupported.add('readonly textarea');
                    else if (e.tagName === 'IFRAME') unsupported.add('iframe');
                    else if (e.getAttribute && e.getAttribute('contenteditable') === 'true') unsupported.add('contenteditable');
                    else if (e.tagName === 'CANVAS') unsupported.add('canvas');
                    else if (e.getAttribute && e.getAttribute('role') === 'slider') unsupported.add('slider');
                    else if (e.classList && (e.classList.contains('ddarea') || e.classList.contains('dropzone') || e.classList.contains('drag-and-drop') || e.classList.contains('match'))) unsupported.add('drag-and-drop');
                    else if (e.tagName === 'OBJECT' || e.tagName === 'EMBED') unsupported.add('embedded object');
                }
                return {
                    id: q.id,
                    text: (q.querySelector('.qtext')?.innerText || '').slice(0,10000),
                    unsupported_widgets: [...unsupported].sort(),
                    controls: [...q.querySelectorAll('.answer input, .answer textarea, .answer select')]
                        .filter(e => visible(e) && !e.disabled && !e.readOnly &&
                                ['radio','checkbox','text','number','textarea','select-one'].includes(e.type))
                        .slice(0,101).map(e => ({
                            id: e.id,
                            group: e.type === "radio" ? e.name : "",
                            type: e.type,
                            label: label(e),
                            value: e.type === 'radio' || e.type === 'checkbox' ? e.checked : e.value,
                            options: e.tagName === 'SELECT' ? [...e.options].filter(o => !o.disabled).map(o => o.text).slice(0,100) : []
                        }))
                };
            });
        }""")
        if not questions or len(questions) > 100 or any(len(q["controls"]) > 100 for q in questions):
            raise WriteRejected("No supported visible quiz page or quiz page exceeds limits")
        warnings = []
        for q in questions:
            widgets = q.get("unsupported_widgets") or []
            if widgets:
                warnings.append(f"quiz question {q.get('id') or 'unknown'} uses unsupported widget(s): {', '.join(widgets)}")
        return {"questions": questions, "attempt_page": canonical(self.settings.base_url, page.url, path, "attempt"),
                "page": parse_qs(urlsplit(page.url).query).get("page", ["0"])[0],
                "warnings": warnings}

    async def attempt_page(self, page, target, *, summary=False):
        # Resume only a page reached through the normal Moodle quiz controls
        # in the same process/account. No caller-provided attempt identifiers.
        account, _ = await self.quiz_view(page, target)
        url = self.attempts.get((account, target))
        if not url:
            raise WriteRejected("Start or resume this quiz through the prepared start action first")
        required = "/mod/quiz/summary.php" if summary else "/mod/quiz/attempt.php"
        if urlsplit(url).path != required:
            raise WriteRejected("Quiz is not at the requested stage")
        await self.goto(page, url, required)
        if canonical(self.settings.base_url, page.url, required, "attempt") != canonical(self.settings.base_url, url, required, "attempt"):
            raise WriteRejected("Moodle displayed a different attempt")
        return account, await self.quiz_snapshot(page, summary=summary)

    async def read_quiz_questions(self, quiz_url: str):
        target = canonical(self.settings.base_url, quiz_url, "/mod/quiz/view.php")
        async with self.session(quiz=True) as page:
            _, snapshot = await self.attempt_page(page, target)
            return snapshot

    def validate_answers(self, snapshot, answers):
        controls = {c["id"]: c for q in snapshot["questions"] for c in q["controls"] if c["id"]}
        if not isinstance(answers, dict) or len(answers) > 100:
            raise WriteRejected("Provide at most 100 explicit answer control values")
        selected_groups = set()
        for key, value in answers.items():
            item = controls.get(key)
            if not item or not re.fullmatch(r"[A-Za-z0-9_:.\-]{1,128}", key):
                raise WriteRejected("Answer control was not visible or supported on the prepared quiz page")
            if item["type"] in {"radio", "checkbox"}:
                if not item.get("label"):
                    raise WriteRejected("This choice has no visible accessible label")
                if type(value) is not bool or (item["type"] == "radio" and value is False):
                    raise WriteRejected("Select a radio option with true, or set a checkbox to true/false")
                if item["type"] == "radio" and item.get("group"):
                    if item["group"] in selected_groups:
                        raise WriteRejected("Select only one option per radio group")
                    selected_groups.add(item["group"])
            elif not isinstance(value, str) or len(value) > 4000:
                raise WriteRejected("Expected an explicit answer string of at most 4000 characters")
            elif item["type"] == "select-one" and value not in item["options"]:
                raise WriteRejected("Select a visible option by its displayed label")
        return controls

    async def prepare_quiz_action(self, quiz_url: str,
                                  action: Literal["start", "save_next", "save_previous", "review", "finish"],
                                  answers: dict[str, Any] | None = None,
                                  assessment_authorized: bool = False):
        if assessment_authorized is not True:
            raise WriteRejected("Confirm assistance and automation are permitted for this assessment")
        if action not in {"start", "save_next", "save_previous", "review", "finish"}:
            raise WriteRejected("Unsupported quiz action")
        target = canonical(self.settings.base_url, quiz_url, "/mod/quiz/view.php")
        answers = answers or {}
        async with self.session(quiz=True) as page:
            if action == "start":
                if answers:
                    raise WriteRejected("Starting an attempt does not take answers")
                account, state = await self.quiz_view(page, target)
            else:
                account, state = await self.attempt_page(page, target, summary=action == "finish")
                if action == "finish":
                    if answers:
                        raise WriteRejected("Finalization does not take new answers")
                else:
                    self.validate_answers(state, answers)
            token = self.remember("quiz", target, account, state, {"action": action, "answers": answers})
            return {"approval_id": token, "expires_in_seconds": PLAN_TTL, "quiz_url": target,
                    "action": action, "preview": state, "answers": answers,
                    "warning": "Starting may consume an attempt and start a timer. Moodle may automatically submit timed attempts. Only finalize after explicit user approval."}

    async def execute_quiz_action(self, approval_id: str, confirmed: bool):
        async with self.session(quiz=True) as page:
            plan = self.consume(approval_id, "quiz", confirmed)
            action = plan.payload["action"]
            if action == "start":
                account, current = await self.quiz_view(page, plan.target)
            else:
                account, current = await self.attempt_page(page, plan.target, summary=action == "finish")
            if account != plan.account or current != plan.snapshot:
                raise WriteRejected("Quiz state changed; prepare again")
            if action == "start":
                # Standard Moodle labels only; do not bypass access checks,
                # special browsers, passwords, proctoring, or declarations.
                button = self.action(page, "Attempt quiz").or_(self.action(page, "Continue attempt")).or_(
                    self.action(page, "Re-attempt quiz"))
                await self.click(page, button)
                if urlsplit(page.url).path == "/mod/quiz/view.php":
                    dialog = page.locator('div[role="dialog"]:visible, .modal:visible')
                    if await dialog.locator('input[type="password"], input[type="checkbox"]').count():
                        raise WriteRejected("Quiz requires manual access confirmation")
                    await self.click(page, dialog.get_by_role("button", name="Start attempt", exact=True))
            elif action == "finish":
                await self.click(page, self.action(page, "Submit all and finish"))
                if urlsplit(page.url).path == "/mod/quiz/summary.php":
                    dialog = page.locator('div[role="dialog"]:visible, .modal:visible')
                    if await dialog.locator('input[type="checkbox"], input[type="password"]').count():
                        raise WriteRejected("Quiz requires manual declaration or authentication")
                    await self.click(page, dialog.get_by_role("button", name="Submit all and finish", exact=True))
            else:
                answers = plan.payload["answers"]
                controls = self.validate_answers(current, answers)
                # Validate all fields before touching any answer, including
                # exact containment within the quiz response form.
                form = await self.unique(page.locator("form#responseform:visible"))
                fields = {}
                for field_id in answers:
                    selector = "input[id=" + json.dumps(field_id) + "],textarea[id=" + json.dumps(field_id) + "],select[id=" + json.dumps(field_id) + "]"
                    fields[field_id] = await self.unique(form.locator(selector))
                name = {"save_next": "Next page", "save_previous": "Previous page", "review": "Finish attempt ..."}[action]
                nav = form.get_by_role("button", name=name, exact=True)
                # Prefer the normal next/previous buttons in the response form.
                await self.unique(nav)
                for field_id, value in answers.items():
                    field = fields[field_id]
                    kind = controls[field_id]["type"]
                    if kind in {"radio", "checkbox"}:
                        await field.set_checked(value, timeout=self.timeout)
                    elif kind == "select-one":
                        await field.select_option(label=value, timeout=self.timeout)
                    else:
                        await field.fill(value, timeout=self.timeout)
                await self.click(page, nav)
            if await self.identity(page) != plan.account:
                raise WriteRejected("Quiz account changed; action outcome is unknown")
            parsed = urlsplit(page.url)
            if parsed.path not in {"/mod/quiz/attempt.php", "/mod/quiz/summary.php", "/mod/quiz/review.php"}:
                raise WriteRejected("Quiz action outcome is unknown; inspect Moodle before retrying")
            attempt_url = canonical(self.settings.base_url, page.url, parsed.path, "attempt")
            # Keep the server-provided page query for navigation. Do not expose
            # or preserve unrelated query parameters or session keys.
            page_id = parse_qs(parsed.query).get("page", ["0"])
            if len(page_id) != 1 or not page_id[0].isdigit():
                raise WriteRejected("Unexpected quiz page identifier")
            if parsed.path == "/mod/quiz/attempt.php":
                attempt_url += "&page=" + page_id[0]
            previous = self.attempts.get((account, plan.target))
            if previous and action != "start":
                if parse_qs(urlsplit(previous).query)["attempt"] != parse_qs(parsed.query)["attempt"]:
                    raise WriteRejected("Quiz navigated to a different attempt")
            self.attempts[(account, plan.target)] = attempt_url
            if parsed.path == "/mod/quiz/review.php":
                # The review route alone is not proof of completion.
                rows = await page.locator("table.quizreviewsummary").inner_text(timeout=self.timeout)
                status = await page.locator("table.quizreviewsummary tr").evaluate_all(
                    """rows => rows.filter(r => ['state','status'].includes((r.children[0]?.innerText || '').trim().toLowerCase())).map(r => (r.children[1]?.innerText || '').trim())""")
                finished = len(status) == 1 and status[0].casefold() == "finished"
                return {"stage": "review", "verified_finished": finished, "summary": rows[:12000],
                        "warning": None if finished else "Completion not established; verify in Moodle"}
            return {"stage": "summary" if parsed.path.endswith("summary.php") else "attempt",
                    "verified_finished": False,
                    **(await self.quiz_snapshot(page, summary=parsed.path.endswith("summary.php"))),
                    "warning": "Previous page answer persistence is not independently verified; use the Moodle summary."}
