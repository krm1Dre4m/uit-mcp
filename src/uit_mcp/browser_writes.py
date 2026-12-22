"""Explicitly confirmed Moodle UI writes. No direct write API or arbitrary selectors.

Plans are short-lived and process-local. A caller must obtain actual user approval
before passing confirmed=True. The boolean is not independent proof of consent.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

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


def read_uploads(root: Path | None, paths: list[str]) -> tuple[list[Upload], list[dict[str, Any]]]:
    """Read only explicitly staged files, with a hard aggregate byte bound."""
    if root is None:
        raise WriteRejected("Configure UIT_MCP_SUBMISSION_ROOT to a dedicated upload directory")
    if not 1 <= len(paths) <= MAX_FILES:
        raise WriteRejected("Choose between 1 and 10 files")
    try:
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise OSError()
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
            names.add(path.name.casefold())
            files.append(Upload(path.name, len(data), hashlib.sha256(data).hexdigest(), relative))
            payloads.append({"name": path.name, "mimeType": "application/octet-stream", "buffer": data})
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
                files: files ? [...files.querySelectorAll('a[href*="/pluginfile.php/"]')].map(a => clean(a.innerText)).filter(Boolean) : [],
                requirements: clean(document.querySelector('#intro, .activity-description')?.innerText).slice(0, 12000)
            };
        }""")
        if not state.get("title") or not state.get("status"):
            raise WriteRejected("Assignment identity or submission status is not visible")
        state["status_code"] = submission_status(state["status"])
        return account, state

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
            else:
                if state["status_code"] == "submitted" and mode != "replace":
                    raise WriteRejected("Existing submitted files require explicit replacement; Moodle must allow editing")
                if mode == "add" and state["files"]:
                    raise WriteRejected("Existing files found; use explicit replacement or Moodle manually")
                await self.unique(self.action(page, "Edit submission" if state["status_code"] in {"draft", "submitted"} else "Add submission"))
                staged, _ = self.staged_files(files)
            token = self.remember("assignment", target, account, state,
                                  {"mode": mode, "files": files, "staged": staged})
            return {"approval_id": token, "expires_in_seconds": PLAN_TTL,
                    "assignment_url": target, "assignment": state,
                    "mode": mode, "files": [vars(f) for f in staged],
                    "warning": "Save changes may submit directly for grading. Replacement removes the current editable files. Do not confirm until the user approves."}

    @staticmethod
    def action(page, name):
        return page.get_by_role("button", name=name, exact=True).or_(
            page.get_by_role("link", name=name, exact=True))

    async def manager_names(self, manager):
        return await manager.locator(".fp-filename").evaluate_all(
            "els => els.filter(e => e.getClientRects().length).map(e => e.innerText.trim())")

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
        await self.click(page, manager.locator(".fp-filename").filter(has_text=re.compile(r"^" + re.escape(name) + r"$")))
        dialog = page.locator(".fp-select:visible")
        await self.click(page, dialog.locator(".fp-file-delete:visible").or_(dialog.get_by_role("button", name="Delete", exact=True)))
        confirm = page.locator(".fp-dlg:visible, .modal:visible").get_by_role("button", name="OK", exact=True)
        await self.click(page, confirm)
        await manager.locator(".fp-filename").filter(has_text=re.compile(r"^" + re.escape(name) + r"$")).wait_for(state="hidden", timeout=self.timeout)

    async def submit_assignment(self, approval_id: str, confirmed: bool):
        async with self.session() as page:
            plan = self.consume(approval_id, "assignment", confirmed)
            account, old = await self.assignment_view(page, plan.target)
            if account != plan.account or old != plan.snapshot:
                raise WriteRejected("Assignment, account, or existing submission changed; prepare again")
            mode = plan.payload["mode"]
            if mode == "finalize":
                await self.click(page, self.action(page, "Submit assignment"))
                # Moodle may require an academic-integrity declaration. Never
                # attest on the student's behalf or click an unknown dialog.
                if await page.locator('input[type="checkbox"]:visible').count():
                    raise WriteRejected("Moodle requires a declaration; finish manually. Final outcome is not verified.")
                if not await page.locator(".submissionstatustable:visible").count():
                    await self.click(page, self.action(page, "Continue"))
                expected = old["files"]
            else:
                staged, payloads = self.staged_files(plan.payload["files"])
                if staged != plan.payload["staged"]:
                    raise WriteRejected("A staged file changed after approval")
                await self.click(page, self.action(page, "Edit submission" if old["status_code"] in {"draft", "submitted"} else "Add submission"))
                await self.browser._require_authenticated_page(page, expected_path="/mod/assign/view.php")
                if canonical(self.settings.base_url, page.url, "/mod/assign/view.php") != plan.target:
                    raise WriteRejected("Unexpected assignment edit page")
                if await page.locator('input[type="checkbox"]:visible').count():
                    raise WriteRejected("Submission requires additional declarations; use Moodle manually")
                manager = await self.unique(page.locator(".filemanager:visible"))
                current = await self.manager_names(manager)
                if sorted(current) != sorted(old["files"]):
                    raise WriteRejected("Existing draft files differ from the prepared submission")
                if mode == "replace":
                    for name in current:
                        await self.remove_one(page, manager, name)
                for payload in payloads:
                    await self.upload_one(page, manager, payload)
                expected = [f.name for f in staged]
                if sorted(await self.manager_names(manager)) != sorted(expected):
                    raise WriteRejected("Draft file list differs; changes were not saved")
                await self.click(page, self.action(page, "Save changes"))
            # Fresh page read: never interpret an upload or click as a receipt.
            account, updated = await self.assignment_view(page, plan.target)
            verified = (account == plan.account and sorted(updated["files"]) == sorted(expected)
                        and updated["status_code"] in {"draft", "submitted"}
                        and (mode != "finalize" or updated["status_code"] == "submitted"))
            if mode == "replace" and sorted(old["files"]) == sorted(expected):
                # Same-name replacements require an observable modification.
                verified = verified and bool(updated["modified"]) and updated["modified"] != old["modified"]
            return {"verified": verified, "status": updated["status_code"],
                    "assignment_url": plan.target, "files": updated["files"],
                    "verification": "Visible filenames and submission status only; server-side hashes are not verified.",
                    "needs_finalization": updated["status_code"] == "draft",
                    "warning": None if verified else "Outcome uncertain; inspect Moodle before any retry"}

    async def verify_submission(self, assignment_url: str):
        target = canonical(self.settings.base_url, assignment_url, "/mod/assign/view.php")
        async with self.session() as page:
            _, state = await self.assignment_view(page, target)
            return {"assignment_url": target, **state}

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
