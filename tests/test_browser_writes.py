"""Synthetic, offline checks for prepared browser write workflows."""
from __future__ import annotations

import asyncio
import re
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import AsyncMock
import unicodedata
from playwright.async_api import Error as PlaywrightError

from mcp.shared.memory import create_connected_server_and_client_session

from uit_mcp.browser_deadlines import BrowserDeadlineService
from uit_mcp.browser_writes import BrowserWriteService, WriteRejected, canonical, read_uploads
from uit_mcp.config import Settings
from uit_mcp.mcp_server import build_mcp_server

BASE = "https://courses.example.test"
ASSIGN = BASE + "/mod/assign/view.php?id=42"
QUIZ = BASE + "/mod/quiz/view.php?id=43"


class FakeControl:
    def __init__(self, name):
        self.name = name

    def count(self):
        return asyncio.sleep(0, result=0)


class FakePage:
    url = ASSIGN

    def locator(self, name):
        return FakeControl(name)


class MockWrites(BrowserWriteService):
    """Model only observed UI states; not a real Moodle compatibility test."""
    def __init__(self, root):
        self.settings = Settings(base_url=BASE, backend_mode="browser",
                                 submission_root=root, submission_enabled=True, quiz_enabled=True)
        self.browser = SimpleNamespace(_loaded_auth_signature="state", _require_authenticated_page=AsyncMock())
        self.plans = {}
        self.attempts = {}
        self.page = FakePage()
        self.account = "12"
        self.state = {"title": "Lab 6", "status": "No submission", "status_code": "not_submitted", "files": [],
                      "modified": "", "requirements": "Attach report", "dates": "Tomorrow"}
        self.draft = []
        self.editable_files_on_open = None
        self.draft_id = "draft-1"
        self.max_files = None
        self.preserve_attachment_fingerprint = False
        self.clicked = []
        self.snapshot = {"questions": [{"id": "question-1", "text": "Example", "controls": [
            {"id": "option-1", "type": "radio", "value": False, "label": "A", "options": []},
            {"id": "text-2", "type": "text", "value": "", "label": "", "options": []}
        ]}]}


    @asynccontextmanager
    async def session(self, *, quiz=False):
        yield self.page

    async def assignment_view(self, page, target):
        page.url = target
        return self.account, {**self.state, "files": list(self.state["files"])}

    async def quiz_view(self, page, target):
        return self.account, {"title": "Practice quiz", "conditions": "Permitted", "dates": "", "attempts": ""}

    async def attempt_page(self, page, target, *, summary=False):
        return self.account, {"summary": "Answered"} if summary else self.snapshot

    async def unique(self, locator):
        return locator

    @staticmethod
    def action(page, name):
        return FakeControl(name)

    async def click(self, page, control):
        self.clicked.append(control.name)
        if control.name in {"Edit submission", "Add submission"}:
            source = self.state["files"] if self.editable_files_on_open is None else self.editable_files_on_open
            self.draft = list(source)
        elif control.name == "Save changes":
            self.state.update(files=list(self.draft), status="Draft (not submitted)",
                              status_code="draft", modified=str(time.monotonic()))
            if self.state.get("attachment_fingerprints") and not self.preserve_attachment_fingerprint:
                self.state["attachment_fingerprints"] = [f"{name}:new-{time.monotonic()}" for name in self.draft]
        elif control.name == "Continue":
            self.state.update(status="Submitted for grading", status_code="submitted")

    async def manager_names(self, manager):
        return list(self.draft)

    async def loaded_file_manager(self, page):
        return FakeControl("filemanager")

    async def manager_diagnostics(self, _manager):
        attachments = [{
            "name": name,
            "normalized_name": name,
            "identifier": f"file-{index}",
            "size_bytes": None,
            "size_display": None,
        } for index, name in enumerate(self.draft)]
        return {
            "draft_id": self.draft_id,
            "manager_id": "mock-manager",
            "max_files": self.max_files,
            "attachments": attachments,
            "normalized_filenames": sorted(item["normalized_name"] for item in attachments),
        }

    async def upload_one(self, page, manager, payload):
        assert isinstance(payload["buffer"], bytes)
        self.draft.append(payload["name"])

    async def remove_one(self, page, manager, name):
        self.draft.remove(name)


class RemovalLocator:
    def __init__(self, writes, selector, target=None):
        self.writes = writes
        self.selector = selector
        self.name = selector
        self.target = target
        self.first = self

    def locator(self, selector):
        return RemovalLocator(self.writes, selector, self.target)

    def filter(self, *, has_text):
        target = getattr(has_text, "pattern", "").removeprefix("^").removesuffix("$")
        target = re.sub(r"\\(.)", r"\1", target)
        return RemovalLocator(self.writes, self.selector, target)

    def get_by_role(self, role, *, name, exact):
        return self.locator(f"role={role}:{name}")

    def or_(self, other):
        return RemovalLocator(self.writes, f"{self.selector}|{other.selector}", self.target)

    async def count(self):
        return self.writes.removal_count(self.selector, self.target)

    async def is_enabled(self):
        return self.writes.confirm_enabled if ".fp-dlg-butconfirm" in self.selector or "role=button:OK" in self.selector else True

    async def wait_for(self, *, state, timeout=None):
        count = await self.count()
        if (state == "visible" and count == 0) or (state == "hidden" and count != 0):
            raise PlaywrightError(f"synthetic wait for {state} failed: {self.selector}")

    async def evaluate(self, _script):
        return True

    async def inner_text(self):
        return "Are you sure you want to delete this file?"

    async def input_value(self):
        return self.writes.selected_name

    async def evaluate_all(self, _script):
        return self.writes.visible_buttons


class RemovalPage(FakePage):
    def __init__(self, writes):
        self.writes = writes
        self.url = ASSIGN
        self.handlers = {}

    def locator(self, selector):
        return RemovalLocator(self.writes, selector)

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self.handlers[event].remove(handler)


class RemovalManager:
    def __init__(self, writes):
        self.writes = writes

    def locator(self, selector):
        return RemovalLocator(self.writes, selector)


class RemovalWrites(MockWrites):
    def __init__(self, root):
        super().__init__(root)
        self.page = RemovalPage(self)
        self.manager = RemovalManager(self)
        self.selected_name = None
        self.dialog_open = False
        self.delete_control_present = True
        self.confirm_present = True
        self.confirm_enabled = True
        self.keep_file = False
        self.visible_buttons = [
            {"text": "OK", "classes": "fp-dlg-butconfirm", "disabled": False},
            {"text": "Cancel", "classes": "fp-dlg-butcancel", "disabled": False},
        ]
        self.click_steps = []
        self.emit_diagnostics = False
        self.native_confirmation = False

    async def remove_one(self, page, manager, name):
        return await BrowserWriteService.remove_one(self, page, manager, name)

    def removal_count(self, selector, target=None):
        if ".fp-file-delete:visible" in selector:
            return int(self.delete_control_present and self.selected_name is not None)
        if ".fp-dlg-butconfirm:visible" in selector or "role=button:OK" in selector:
            return int(self.dialog_open and self.confirm_present)
        if ".fp-filename:visible" in selector:
            return int(target in self.draft) if target else len(self.draft)
        if ".fp-select:visible" in selector:
            return int(self.selected_name is not None)
        if ".fp-dlg:visible" in selector:
            return int(self.dialog_open)
        if ".fp-dlg-butcancel:visible" in selector:
            return int(self.dialog_open)
        if "role=button:Delete" in selector:
            return int(self.delete_control_present and self.selected_name is not None)
        if "role=button:OK" in selector:
            return int(self.dialog_open and self.confirm_present)
        return 1

    async def identity(self, _page):
        return self.account

    async def click(self, _page, control):
        selector = getattr(control, "selector", control.name)
        self.click_steps.append(selector)
        if control.name in {"Edit submission", "Add submission"}:
            source = self.state["files"] if self.editable_files_on_open is None else self.editable_files_on_open
            self.draft = list(source)
            self.page.url = ASSIGN + "&action=editsubmission"
        elif control.name == "Save changes":
            self.state.update(files=list(self.draft), status="Draft (not submitted)",
                              status_code="draft", modified=str(time.monotonic()))
        elif ".fp-filename:visible" in selector:
            self.selected_name = control.target or (self.draft[0] if self.draft else None)
        elif ".fp-file-delete:visible" in selector or "role=button:Delete" in selector:
            if self.native_confirmation:
                dialog = SimpleNamespace(type="confirm", message="Delete this file?", dismissed=False, accepted=False)

                async def accept():
                    dialog.accepted = True
                    if self.selected_name in self.draft:
                        self.draft.remove(self.selected_name)

                async def dismiss():
                    dialog.dismissed = True

                dialog.accept = accept
                dialog.dismiss = dismiss
                for handler in list(self.page.handlers.get("dialog", [])):
                    await handler(dialog)
            else:
                self.dialog_open = True
            if self.emit_diagnostics:
                request = SimpleNamespace(method="POST", url=BASE + "/repository/draftfiles_ajax.php?sesskey=secret", failure="net::ERR_CONNECTION_RESET")
                for handler in list(self.page.handlers.get("console", [])):
                    handler(SimpleNamespace(type="error", text="console failure"))
                for handler in list(self.page.handlers.get("requestfailed", [])):
                    handler(request)
        elif ".fp-dlg-butconfirm:visible" in selector or "role=button:OK" in selector:
            if not self.keep_file and self.selected_name in self.draft:
                self.draft.remove(self.selected_name)
            self.dialog_open = False

    async def manager_names(self, _manager):
        return list(self.draft)

    async def loaded_file_manager(self, _page):
        return self.manager

    async def manager_diagnostics(self, _manager):
        return {"normalized_filenames": sorted(self.draft), "attachments": []}

    async def assignment_view(self, page, target):
        page.url = target
        return self.account, {**self.state, "files": list(self.state["files"])}


class QuizControl(FakeControl):
    def __init__(self, name):
        super().__init__(name)
        self.set_checked = AsyncMock()
        self.fill = AsyncMock()
        self.select_option = AsyncMock()

    def or_(self, other):
        return self

    def get_by_role(self, role, *, name, exact):
        return QuizControl(name)

    def locator(self, selector):
        field = QuizControl(selector)
        quiz_fields.append(field)
        return field

    async def inner_text(self, **kwargs):
        return "State Finished"

    async def evaluate_all(self, script):
        return ["Finished"]


quiz_fields = []


class QuizPage(FakePage):
    def locator(self, name):
        return QuizControl(name)


class MockQuiz(MockWrites):
    def __init__(self, root):
        super().__init__(root)
        self.page = QuizPage()

    @staticmethod
    def action(page, name):
        return QuizControl(name)

    async def identity(self, page):
        return self.account

    async def quiz_snapshot(self, page, *, summary=False):
        return {"summary": "Answered"} if summary else self.snapshot

    async def click(self, page, control):
        self.clicked.append(control.name)
        if control.name == "Attempt quiz":
            page.url = BASE + "/mod/quiz/attempt.php?attempt=77&page=0"
        elif control.name == "Next page":
            page.url = BASE + "/mod/quiz/attempt.php?attempt=77&page=1"
        elif control.name == "Finish attempt ...":
            page.url = BASE + "/mod/quiz/summary.php?attempt=77"
        elif control.name == "Submit all and finish":
            page.url = BASE + "/mod/quiz/review.php?attempt=77"


class BrowserWriteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "report.pdf").write_bytes(b"synthetic report")
        (self.root / "code.zip").write_bytes(b"synthetic archive")
        self.w = MockWrites(self.root)

    async def test_remove_one_reports_missing_delete_control(self):
        w = RemovalWrites(self.root)
        w.draft = ["old.pptx"]
        w.delete_control_present = False
        with self.assertRaisesRegex(WriteRejected, "delete control.*count=0"):
            await w.remove_one(w.page, w.manager, "old.pptx")
        self.assertEqual(w.draft, ["old.pptx"])
        self.assertFalse(w.dialog_open)

    async def test_remove_one_reports_missing_confirmation_button(self):
        w = RemovalWrites(self.root)
        w.draft = ["old.pptx"]
        w.confirm_present = False
        with self.assertRaisesRegex(WriteRejected, "confirmation button.*count=0"):
            await w.remove_one(w.page, w.manager, "old.pptx")
        self.assertEqual(w.draft, ["old.pptx"])
        self.assertTrue(w.dialog_open)

    async def test_remove_one_rejects_disabled_confirmation_button(self):
        w = RemovalWrites(self.root)
        w.draft = ["old.pptx"]
        w.confirm_enabled = False
        with self.assertRaisesRegex(WriteRejected, "confirmation button.*disabled"):
            await w.remove_one(w.page, w.manager, "old.pptx")
        self.assertEqual(w.draft, ["old.pptx"])

    async def test_remove_one_opens_confirmation_and_uses_stable_moodle_selector(self):
        w = RemovalWrites(self.root)
        w.draft = ["old.pptx"]
        result = await w.remove_one(w.page, w.manager, "old.pptx")
        self.assertTrue(any(".fp-dlg-butconfirm:visible" in selector for selector in w.click_steps))
        self.assertEqual(result, [])
        self.assertFalse(w.dialog_open)

    async def test_remove_one_verifies_filename_disappeared(self):
        w = RemovalWrites(self.root)
        w.draft = ["old.pptx"]
        result = await w.remove_one(w.page, w.manager, "old.pptx")
        self.assertNotIn("old.pptx", result)
        self.assertNotIn("old.pptx", await w.manager_names(w.manager))

    async def test_remove_one_reports_filename_still_visible_after_confirmation(self):
        w = RemovalWrites(self.root)
        w.draft = ["old.pptx"]
        w.keep_file = True
        with self.assertRaisesRegex(WriteRejected, "confirmed delete.*filename remains visible"):
            await w.remove_one(w.page, w.manager, "old.pptx")

    async def test_removal_step_error_is_preserved_inside_session_wrapper(self):
        class SessionWrappedRemoval(RemovalWrites):
            @asynccontextmanager
            async def session(self, *, quiz=False):
                try:
                    yield self.page
                except PlaywrightError:
                    raise WriteRejected("Moodle interaction failed; outcome may be unknown") from None

            async def remove_one(self, page, manager, name):
                raise PlaywrightError("synthetic delete-control timeout")

        w = SessionWrappedRemoval(self.root)
        w.state.update(status="Submitted for grading", status_code="submitted",
                       files=["old.pptx"], modified="before")
        approval_id = w.remember("assignment_file_removal", ASSIGN, w.account,
                                 {**w.state, "files": ["old.pptx"]},
                                 {"filename": "old.pptx", "draft_files": ["old.pptx"]})
        with self.assertRaisesRegex(WriteRejected, "during removing attachment old.pptx") as caught:
            await w.remove_submission_file(approval_id, True)
        self.assertNotIn("outcome may be unknown", str(caught.exception))

    async def test_diagnostic_returns_ui_details_without_confirming(self):
        w = RemovalWrites(self.root)
        w.state.update(status="Submitted for grading", status_code="submitted",
                       files=["old.pptx"], modified="before")
        w.editable_files_on_open = ["old.pptx"]
        result = await w.diagnose_submission_file_removal(ASSIGN, "old.pptx")
        self.assertEqual(result["assignment_url"], ASSIGN)
        self.assertEqual(result["visible_file_manager_filenames"], ["old.pptx"])
        self.assertEqual(result["selected_filename"], "old.pptx")
        self.assertEqual(result["selected_container_count"], 1)
        self.assertEqual(result["delete_control_count"], 1)
        self.assertIn("Are you sure", result["confirmation_dialog_text"])
        self.assertEqual(result["visible_confirmation_buttons"][0]["classes"], "fp-dlg-butconfirm")
        self.assertEqual(result["current_page_url"], ASSIGN + "&action=editsubmission")
        self.assertTrue(result["steps"][-1]["status"] == "stopped_before_confirmation")
        self.assertEqual(w.draft, ["old.pptx"])
        self.assertTrue(w.dialog_open)

    async def test_diagnostic_collects_console_and_failed_request_without_sensitive_query(self):
        w = RemovalWrites(self.root)
        w.state.update(status="Submitted for grading", status_code="submitted",
                       files=["old.pptx"], modified="before")
        w.editable_files_on_open = ["old.pptx"]
        w.emit_diagnostics = True
        result = await w.diagnose_submission_file_removal(ASSIGN, "old.pptx")
        self.assertEqual(result["console_errors"], ["console failure"])
        self.assertEqual(result["failed_network_requests"][0]["failure"], "net::ERR_CONNECTION_RESET")
        self.assertNotIn("sesskey", result["failed_network_requests"][0]["url"])

    async def test_diagnostic_captures_and_dismisses_native_confirmation(self):
        w = RemovalWrites(self.root)
        w.native_confirmation = True
        w.state.update(status="Submitted for grading", status_code="submitted",
                       files=["old.pptx"], modified="before")
        w.editable_files_on_open = ["old.pptx"]
        result = await w.diagnose_submission_file_removal(ASSIGN, "old.pptx")
        self.assertEqual(result["native_dialogs"], [{"type": "confirm", "message": "Delete this file?"}])
        self.assertEqual(result["steps"][-1]["status"], "stopped_before_confirmation")
        self.assertEqual(w.draft, ["old.pptx"])

    async def test_remove_one_accepts_native_moodle_confirmation_after_approval(self):
        w = RemovalWrites(self.root)
        w.native_confirmation = True
        w.draft = ["old.pptx"]
        self.assertEqual(await w.remove_one(w.page, w.manager, "old.pptx"), [])
        self.assertEqual(w.draft, [])

    async def test_pre_action_check_runs_once_and_does_not_recover_mid_write(self):
        from asyncio import Lock
        from uit_mcp.browser_writes import PlaywrightError as BrowserPlaywrightError

        class Browser:
            def __init__(self):
                self.settings = Settings(base_url=BASE, backend_mode="browser", submission_enabled=True)
                self._lock = Lock()
                self._page = FakePage()
                self.checks = 0

            async def start(self):
                return None

            async def pre_action_session_check(self, _page):
                self.checks += 1

        browser = Browser()
        writes = BrowserWriteService(browser)
        with self.assertRaisesRegex(WriteRejected, "outcome may be unknown"):
            async with writes.session():
                self.assertEqual(browser.checks, 1)
                raise BrowserPlaywrightError("session expired after action began")
        self.assertEqual(browser.checks, 1)

    async def test_prepare_no_writes_and_confirmed_file_roundtrip(self):
        prepared = await self.w.prepare_submission(ASSIGN, ["report.pdf", "code.zip"])
        self.assertEqual(self.w.clicked, ["Add submission"])
        with self.assertRaisesRegex(WriteRejected, "approval"):
            await self.w.submit_assignment(prepared["approval_id"], False)
        result = await self.w.submit_assignment(prepared["approval_id"], True)
        self.assertTrue(result["verified"])
        self.assertEqual(result["status"], "draft")
        self.assertTrue(result["needs_finalization"])
        self.assertEqual(result["files"], ["report.pdf", "code.zip"])
        with self.assertRaises(WriteRejected):
            await self.w.submit_assignment(prepared["approval_id"], True)
        receipt = await self.w.verify_submission(ASSIGN)
        self.assertEqual(receipt["files"], result["files"])
        plan = await self.w.prepare_submission(ASSIGN, [], "finalize")
        result = await self.w.submit_assignment(plan["approval_id"], True)
        self.assertEqual(result["status"], "submitted")
        self.assertTrue(result["verified"])

    async def test_explicit_replacement(self):
        self.w.state.update(status="Draft (not submitted)", status_code="draft", files=["old.pdf"], modified="before")
        with self.assertRaisesRegex(WriteRejected, "Existing files"):
            await self.w.prepare_submission(ASSIGN, ["report.pdf"])
        prepared = await self.w.prepare_submission(ASSIGN, ["report.pdf"], "replace")
        result = await self.w.submit_assignment(prepared["approval_id"], True)
        self.assertEqual(result["files"], ["report.pdf"])
        self.assertTrue(result["verified"])
        self.w.state.update(status_code="submitted")
        with self.assertRaisesRegex(WriteRejected, "explicit replacement"):
            await self.w.prepare_submission(ASSIGN, ["code.zip"])

    async def test_replace_uses_editable_draft_baseline_not_saved_attachment_names(self):
        # Moodle can show a submitted attachment on the overview while its edit
        # form starts from an empty draft file area. These are distinct states.
        self.w.state.update(status="Submitted for grading", status_code="submitted",
                            files=["omml-equations-fixture.pptx"], modified="submitted")
        self.w.editable_files_on_open = []
        prepared = await self.w.prepare_submission(ASSIGN, ["report.pdf"], "replace")
        result = await self.w.submit_assignment(prepared["approval_id"], True)
        self.assertTrue(result["verified"])
        self.assertEqual(result["files"], ["report.pdf"])
        self.assertNotIn("omml-equations-fixture.pptx", result["files"])

    async def test_replace_rejects_concurrent_edit_to_the_editable_draft(self):
        self.w.state.update(status="Submitted for grading", status_code="submitted",
                            files=["saved.pdf"], modified="submitted")
        self.w.editable_files_on_open = ["draft-baseline.pdf"]
        prepared = await self.w.prepare_submission(ASSIGN, ["report.pdf"], "replace")
        self.w.editable_files_on_open = ["concurrent-edit.pdf"]
        with self.assertRaisesRegex(WriteRejected, "draft changed"):
            await self.w.submit_assignment(prepared["approval_id"], True)
        self.assertNotIn("Save changes", self.w.clicked)
        self.assertEqual(self.w.draft, ["concurrent-edit.pdf"])

    async def test_replacement_uploads_and_verifies_new_file_before_removing_old(self):
        class OrderedWrites(MockWrites):
            def __init__(self, root):
                super().__init__(root)
                self.operations = []

            async def upload_one(self, page, manager, payload):
                self.operations.append(f"upload:{payload['name']}")
                await super().upload_one(page, manager, payload)

            async def manager_names(self, manager):
                names = await super().manager_names(manager)
                if "report.pdf" in names:
                    self.operations.append("verify:report.pdf")
                return names

            async def remove_one(self, page, manager, name):
                if "verify:report.pdf" not in self.operations:
                    raise AssertionError("old attachment was removed before replacement verification")
                self.assert_new_file_visible(name)
                self.operations.append(f"remove:{name}")
                await super().remove_one(page, manager, name)

            def assert_new_file_visible(self, old_name):
                if old_name == "old.pptx" and "report.pdf" not in self.draft:
                    raise AssertionError("old attachment was removed before replacement was visible")

        w = OrderedWrites(self.root)
        w.state.update(status="Submitted for grading", status_code="submitted",
                       files=["old.pptx"], modified="submitted")
        w.editable_files_on_open = ["old.pptx"]
        prepared = await w.prepare_submission(ASSIGN, ["report.pdf"], "replace")

        result = await w.submit_assignment(prepared["approval_id"], True)

        self.assertTrue(result["verified"])
        self.assertEqual(w.operations, ["upload:report.pdf", "verify:report.pdf",
                                        "verify:report.pdf", "verify:report.pdf",
                                        "remove:old.pptx", "verify:report.pdf",
                                        "verify:report.pdf"])

    async def test_upload_failure_keeps_original_editable_attachment_and_skips_save(self):
        class UploadTimeoutWrites(MockWrites):
            async def upload_one(self, page, manager, payload):
                raise PlaywrightError("synthetic timeout with potentially sensitive browser details")

        w = UploadTimeoutWrites(self.root)
        w.state.update(status="Submitted for grading", status_code="submitted",
                       files=["old.pptx"], modified="submitted")
        w.editable_files_on_open = ["old.pptx"]
        prepared = await w.prepare_submission(ASSIGN, ["report.pdf"], "replace")

        with self.assertRaises(WriteRejected) as caught:
            await w.submit_assignment(prepared["approval_id"], True)

        self.assertIn("during uploading staged attachment report.pdf", str(caught.exception))
        self.assertIn("last completed step: reading editable file list before upload", str(caught.exception))
        self.assertNotIn("synthetic timeout", str(caught.exception))
        self.assertEqual(w.draft, ["old.pptx"])
        self.assertNotIn("Save changes", w.clicked)

    async def test_unverified_upload_does_not_remove_original_or_save(self):
        class MissingUploadWrites(MockWrites):
            async def upload_one(self, page, manager, payload):
                return None

        w = MissingUploadWrites(self.root)
        w.state.update(status="Submitted for grading", status_code="submitted",
                       files=["old.pptx"], modified="submitted")
        w.editable_files_on_open = ["old.pptx"]
        prepared = await w.prepare_submission(ASSIGN, ["report.pdf"], "replace")

        with self.assertRaisesRegex(WriteRejected, "not independently visible"):
            await w.submit_assignment(prepared["approval_id"], True)

        self.assertEqual(w.draft, ["old.pptx"])
        self.assertNotIn("Save changes", w.clicked)

    async def test_explicit_moodle_file_count_limit_uses_remove_first_fallback(self):
        class OrderedWrites(MockWrites):
            def __init__(self, root):
                super().__init__(root)
                self.operations = []

            async def upload_one(self, page, manager, payload):
                self.operations.append(f"upload:{payload['name']}")
                await super().upload_one(page, manager, payload)

            async def remove_one(self, page, manager, name):
                self.operations.append(f"remove:{name}")
                await super().remove_one(page, manager, name)

        w = OrderedWrites(self.root)
        w.state.update(status="Submitted for grading", status_code="submitted",
                       files=["old.pptx"], modified="submitted")
        w.editable_files_on_open = ["old.pptx"]
        w.max_files = 1
        prepared = await w.prepare_submission(ASSIGN, ["report.pdf"], "replace")

        result = await w.submit_assignment(prepared["approval_id"], True)

        self.assertTrue(result["verified"])
        self.assertEqual(w.operations, ["remove:old.pptx", "upload:report.pdf"])

    async def test_draft_mismatch_error_contains_prepared_observed_and_exact_comparison_fields(self):
        self.w.state.update(status="Submitted for grading", status_code="submitted",
                            files=["omml-equations-fixture.pptx"], modified="submitted")
        self.w.editable_files_on_open = ["omml-equations-fixture.pptx"]
        prepared = await self.w.prepare_submission(ASSIGN, ["report.pdf"], "replace")
        self.w.editable_files_on_open = ["concurrently-added.pdf"]
        with self.assertRaises(WriteRejected) as caught:
            await self.w.submit_assignment(prepared["approval_id"], True)
        message = str(caught.exception)
        self.assertIn('"fields":["normalized_filenames"]', message)
        self.assertIn('"prepared":["omml-equations-fixture.pptx"]', message)
        self.assertIn('"observed":["concurrently-added.pdf"]', message)
        self.assertIn('"identifier":"file-0"', message)

    async def test_manager_diagnostics_include_draft_and_file_identity_and_size(self):
        class Manager:
            async def evaluate(self, _script):
                return {
                    "draft_id": "73051",
                    "manager_id": "filemanager-1",
                    "max_files": 4,
                    "attachments": [{
                        "name": " cafe\u0301.pptx ",
                        "identifier": "file-991",
                        "size_bytes": 16373768,
                        "size_display": "15.6 MB",
                    }],
                }

        result = await BrowserWriteService.manager_diagnostics(self.w, Manager())
        self.assertEqual(result["draft_id"], "73051")
        self.assertEqual(result["attachments"], [{
            "name": "café.pptx", "normalized_name": "café.pptx",
            "identifier": "file-991", "size_bytes": 16373768,
            "size_display": "15.6 MB",
        }])
        self.assertEqual(result["max_files"], 4)
        self.assertEqual(result["normalized_filenames"], ["café.pptx"])

    async def test_manager_diagnostics_include_visible_filenames_without_fp_file_wrapper(self):
        class FilenameLocator:
            async def evaluate_all(self, _script):
                return ["RL and RefCons — reorganized lecture.pptx"]

        class Manager:
            def locator(self, _selector):
                return FilenameLocator()

            async def evaluate(self, _script):
                return {
                    "draft_id": None,
                    "manager_id": "filemanager-1",
                    "max_files": None,
                    "attachments": [],
                }

        service = BrowserWriteService(SimpleNamespace(settings=Settings(
            base_url=BASE, backend_mode="browser", submission_enabled=False,
        )))
        result = await service.manager_diagnostics(Manager())

        self.assertEqual(result["normalized_filenames"], ["RL and RefCons — reorganized lecture.pptx"])
        self.assertEqual(result["attachments"][0]["size_bytes"], None)

    async def test_stable_manager_names_wait_for_delayed_moodle_file_list(self):
        class DelayedWrites(BrowserWriteService):
            def __init__(self):
                self.settings = Settings(base_url=BASE, backend_mode="browser", timeout_seconds=2)
                self.polls = 0

            async def manager_names(self, _manager):
                self.polls += 1
                return [] if self.polls < 3 else ["RL and RefCons — reorganized lecture.pptx"]

        service = DelayedWrites()

        names = await service._stable_manager_names(object())

        self.assertEqual(names, ["RL and RefCons — reorganized lecture.pptx"])
        self.assertGreaterEqual(service.polls, 7)

    async def test_reopened_form_draft_id_regeneration_is_reported_but_not_a_file_conflict(self):
        class RegeneratingDraftManager(MockWrites):
            def __init__(self, root):
                super().__init__(root)
                self.manager_open_count = 0

            async def manager_diagnostics(self, _manager):
                self.manager_open_count += 1
                draft_id = "73051" if self.manager_open_count == 1 else "88420"
                return {
                    "draft_id": draft_id,
                    "manager_id": "submission-files",
                    "attachments": [{
                        "name": "existing.pptx", "normalized_name": "existing.pptx",
                        "identifier": "file-991", "size_bytes": 16373768,
                        "size_display": "15.6 MB",
                    }],
                    "normalized_filenames": ["existing.pptx"],
                }

        self.w = RegeneratingDraftManager(self.root)
        self.w.state.update(status="Submitted for grading", status_code="submitted",
                            files=["existing.pptx"], modified="submitted")
        self.w.editable_files_on_open = ["existing.pptx"]
        prepared = await self.w.prepare_submission(ASSIGN, ["report.pdf"], "replace")
        result = await self.w.submit_assignment(prepared["approval_id"], True)
        self.assertTrue(result["verified"])
        self.assertEqual(prepared["draft_diagnostics"]["draft_id"], "73051")
        self.assertEqual(result["draft_diagnostics"]["observed"]["draft_id"], "88420")
        self.assertNotEqual(prepared["draft_diagnostics"]["draft_id"], result["draft_diagnostics"]["observed"]["draft_id"])
        self.assertEqual(result["draft_diagnostics"]["comparison"]["fields"], ["normalized_filenames"])

    async def test_same_name_attachment_identity_change_invalidates_prepared_approval(self):
        self.w.state.update(status="Submitted for grading", status_code="submitted",
                            files=["lecture.pptx"], attachment_fingerprints=["lecture.pptx:old"])
        self.w.editable_files_on_open = ["lecture.pptx"]
        prepared = await self.w.prepare_submission(ASSIGN, ["report.pdf"], "replace")
        self.w.state["attachment_fingerprints"] = ["lecture.pptx:concurrent"]
        with self.assertRaisesRegex(WriteRejected, "changed"):
            await self.w.submit_assignment(prepared["approval_id"], True)
        self.assertNotIn("Save changes", self.w.clicked)

    async def test_same_name_replace_requires_new_saved_attachment_identity(self):
        self.w.state.update(status="Draft (not submitted)", status_code="draft",
                            files=["report.pdf"], modified="before",
                            attachment_fingerprints=["report.pdf:old"])
        self.w.editable_files_on_open = ["report.pdf"]
        prepared = await self.w.prepare_submission(ASSIGN, ["report.pdf"], "replace")
        result = await self.w.submit_assignment(prepared["approval_id"], True)
        self.assertTrue(result["verified"])

        stale = MockWrites(self.root)
        stale.state.update(status="Draft (not submitted)", status_code="draft",
                           files=["report.pdf"], modified="before",
                           attachment_fingerprints=["report.pdf:old"])
        stale.editable_files_on_open = ["report.pdf"]
        stale.preserve_attachment_fingerprint = True
        plan = await stale.prepare_submission(ASSIGN, ["report.pdf"], "replace")
        result = await stale.submit_assignment(plan["approval_id"], True)
        self.assertFalse(result["verified"])

    def test_upload_filename_normalization_rejects_unicode_equivalent_duplicates(self):
        composed = "caf\u00e9.pdf"
        decomposed = unicodedata.normalize("NFD", composed)
        (self.root / composed).write_bytes(b"a")
        (self.root / decomposed).write_bytes(b"b")
        with self.assertRaisesRegex(WriteRejected, "duplicate basename"):
            read_uploads(self.root, [composed, decomposed])

    def test_upload_filename_is_normalized_in_prepared_payload(self):
        decomposed = unicodedata.normalize("NFD", "café.pptx")
        (self.root / decomposed).write_bytes(b"valid fixture")
        files, payloads = read_uploads(self.root, [decomposed])
        self.assertEqual(files[0].name, "café.pptx")
        self.assertEqual(payloads[0]["name"], "café.pptx")

    def test_attachment_path_fingerprint_changes_for_same_name_replacement(self):
        identity = self.w._attachment_identity
        first = identity("/pluginfile.php/102110/assignsubmission_file/submission_files/100/file.pptx")
        second = identity("/pluginfile.php/102110/assignsubmission_file/submission_files/101/file.pptx")
        self.assertNotEqual(first, second)
        self.assertEqual(first, identity("https://courses.example.test/pluginfile.php/102110/assignsubmission_file/submission_files/100/file.pptx?forcedownload=1"))

    async def test_manager_filename_normalization_ignores_unicode_composition_only(self):
        from uit_mcp.browser_writes import normalize_filename
        self.assertEqual(normalize_filename("cafe\u0301.pptx"), "caf\u00e9.pptx")

    def test_browser_write_service_initializes_missing_staging_root(self):
        from uit_mcp.browser_writes import BrowserWriteService
        root = self.root / "new-submit-root"
        BrowserWriteService(SimpleNamespace(settings=Settings(
            base_url=BASE, backend_mode="browser", submission_root=root,
        )))
        self.assertTrue(root.is_dir())

    async def test_changed_file_or_assignment_or_account_prevents_writes(self):
        for change in ("file", "account", "state", "auth"):
            with self.subTest(change=change):
                w = MockWrites(self.root)
                plan = await w.prepare_submission(ASSIGN, ["report.pdf"])
                if change == "file":
                    (self.root / "report.pdf").write_bytes(b"new content")
                elif change == "account":
                    w.account = "999"
                elif change == "state":
                    w.state["modified"] = "changed"
                else:
                    w.browser._loaded_auth_signature = "replaced"
                with self.assertRaises(WriteRejected):
                    await w.submit_assignment(plan["approval_id"], True)
                self.assertEqual(w.clicked, ["Add submission"])

    async def test_expired_plan(self):
        plan = await self.w.prepare_submission(ASSIGN, ["report.pdf"])
        self.w.plans[plan["approval_id"]].expires = time.monotonic() - 1
        with self.assertRaises(WriteRejected):
            await self.w.submit_assignment(plan["approval_id"], True)
        self.assertEqual(self.w.clicked, ["Add submission"])

    async def test_quiz_authorization_and_explicit_answer_validation(self):
        with self.assertRaisesRegex(WriteRejected, "permitted"):
            await self.w.prepare_quiz_action(QUIZ, "start")
        plan = await self.w.prepare_quiz_action(QUIZ, "save_next", {"option-1": True}, True)
        self.assertEqual(plan["answers"], {"option-1": True})
        self.assertEqual(self.w.clicked, [])
        for invalid in ({"hidden": "secret"}, {"option-1": False}, {"option-1": "A"}, {"text-2": True}):
            with self.assertRaises(WriteRejected):
                await self.w.prepare_quiz_action(QUIZ, "save_next", invalid, True)
        with self.assertRaises(WriteRejected):
            await self.w.prepare_quiz_action(QUIZ, "finish", {"text-2": "x"}, True)

    async def test_quiz_start_save_review_and_finish(self):
        w = MockQuiz(self.root)
        prep = await w.prepare_quiz_action(QUIZ, "start", assessment_authorized=True)
        with self.assertRaises(WriteRejected):
            await w.execute_quiz_action(prep["approval_id"], False)
        self.assertEqual(w.clicked, [])
        started = await w.execute_quiz_action(prep["approval_id"], True)
        self.assertEqual(started["stage"], "attempt")
        quiz_fields.clear()
        prep = await w.prepare_quiz_action(QUIZ, "save_next", {"option-1": True, "text-2": "answer"}, True)
        saved = await w.execute_quiz_action(prep["approval_id"], True)
        self.assertEqual(saved["stage"], "attempt")
        quiz_fields[0].set_checked.assert_awaited_once_with(True, timeout=20000)
        quiz_fields[1].fill.assert_awaited_once_with("answer", timeout=20000)
        self.assertNotIn("Submit all and finish", w.clicked)
        prep = await w.prepare_quiz_action(QUIZ, "review", assessment_authorized=True)
        reviewed = await w.execute_quiz_action(prep["approval_id"], True)
        self.assertEqual(reviewed["stage"], "summary")
        self.assertFalse(reviewed["verified_finished"])
        prep = await w.prepare_quiz_action(QUIZ, "finish", assessment_authorized=True)
        completed = await w.execute_quiz_action(prep["approval_id"], True)
        self.assertTrue(completed["verified_finished"])

    async def test_quiz_snapshot_warns_on_unsupported_widgets(self):
        class _SnapshotPage:
            url = BASE + "/mod/quiz/attempt.php?attempt=77&page=0"
            async def evaluate(self, script):
                return [{
                    "id": "question-1",
                    "text": "Drag the labels",
                    "unsupported_widgets": ["drag-and-drop"],
                    "controls": [{"id": "option-1", "group": "q1", "type": "radio", "label": "A", "value": False, "options": []}],
                }]
        writes = BrowserWriteService(SimpleNamespace(
            settings=Settings(base_url=BASE, backend_mode="browser", quiz_enabled=True),
            _require_authenticated_page=AsyncMock(),
            _account_scope=lambda: "12",
            _owns_page=False,
            _auth_state_signature=lambda: "state",
            _loaded_auth_signature="state",
        ))
        page = _SnapshotPage()
        with patch.object(writes, "identity", AsyncMock(return_value="12")):
            snapshot = await writes.quiz_snapshot(page)
        self.assertEqual(snapshot["questions"][0]["unsupported_widgets"], ["drag-and-drop"])
        self.assertTrue(any("unsupported widget" in warning for warning in snapshot["warnings"]))
        self.assertEqual(writes.validate_answers(snapshot, {"option-1": True})["option-1"]["type"], "radio")

    def test_upload_confinement_and_caps(self):
        for paths in ([], ["../outside"], ["C:/outside"], ["\\\\host\\outside"], ["report.pdf", "report.pdf"], ["missing"], ["report.pdf:other"]):
            with self.subTest(paths=paths), self.assertRaises(WriteRejected):
                read_uploads(self.root, paths)
        (self.root / ".env").write_text("synthetic")
        with self.assertRaises(WriteRejected):
            read_uploads(self.root, [".env"])
        with (self.root / "huge.bin").open("wb") as stream:
            stream.truncate(50 * 1024 * 1024 + 1)
        with self.assertRaises(WriteRejected):
            read_uploads(self.root, ["huge.bin"])
        with self.assertRaisesRegex(WriteRejected, "staging directory does not exist"):
            read_uploads(self.root / "missing-staging-root", ["report.pdf"])
        if hasattr(Path, "symlink_to"):
            try:
                (self.root / "link.pdf").symlink_to(self.root / "report.pdf")
            except OSError:
                pass
            else:
                with self.assertRaises(WriteRejected):
                    read_uploads(self.root, ["link.pdf"])

    def test_canonical_routes(self):
        self.assertEqual(canonical(BASE, "/mod/assign/view.php?id=42", "/mod/assign/view.php"), ASSIGN)
        for url in ["http://courses.example.test/mod/assign/view.php?id=42",
                    "https://other.example/mod/assign/view.php?id=42",
                    ASSIGN + "&id=43", ASSIGN + "#fragment", ASSIGN.replace("id=42", "id=0"),
                    BASE + "/mod/quiz/view.php?id=42"]:
            with self.assertRaises(WriteRejected):
                canonical(BASE, url, "/mod/assign/view.php")

    async def test_disabled_service_refuses_before_browser_start(self):
        service = BrowserDeadlineService(Settings(base_url=BASE, backend_mode="browser", submission_enabled=False, quiz_enabled=False))
        service.start = AsyncMock()
        writes = BrowserWriteService(service)
        with self.assertRaises(Exception):
            await writes.prepare_submission(ASSIGN, ["report.pdf"])
        service.start.assert_not_awaited()

    def test_settings_default_enabled_and_local_submission_root(self):
        from unittest.mock import patch
        with patch.dict("os.environ", {"UIT_MCP_DATA_DIR": str(self.root)}, clear=True):
            for settings in (Settings(), Settings.from_env()):
                self.assertTrue(settings.submission_enabled)
                self.assertTrue(settings.quiz_enabled)
                self.assertEqual(settings.submission_root, self.root / "submit")
        with patch.dict("os.environ", {
            "UIT_MCP_DATA_DIR": str(self.root),
            "UIT_MCP_ENABLE_SUBMISSIONS": "false",
            "UIT_MCP_ENABLE_QUIZ_WRITES": "false",
            "UIT_MCP_SUBMISSION_ROOT": str(self.root / "custom"),
        }, clear=True):
            settings = Settings.from_env()
            self.assertFalse(settings.submission_enabled)
            self.assertFalse(settings.quiz_enabled)
            self.assertEqual(settings.submission_root, self.root / "custom")

    async def test_registry_default_and_opt_out(self):
        expected = {"prepare_submission", "submit_assignment", "verify_submission",
                    "diagnose_submission_file_removal", "prepare_submission_file_removal", "remove_submission_file",
                    "prepare_quiz_action", "execute_quiz_action", "get_quiz_questions"}
        baseline_names = None
        for enabled in (False, True):
            server = build_mcp_server(settings=Settings(base_url=BASE, backend_mode="browser",
                                      storage_root=self.root, **({} if enabled else {"submission_enabled": False, "quiz_enabled": False})))
            async with create_connected_server_and_client_session(server) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                names = {tool.name for tool in tools}
                self.assertTrue({"discover_google_drive_folder", "download_google_drive_folder"} <= names)
                if not enabled:
                    baseline_names = names
                else:
                    self.assertEqual(names, baseline_names | expected)
                self.assertEqual(names & expected, expected if enabled else set())
                self.assertEqual({t.name for t in tools if not t.annotations.readOnlyHint},
                                 {"convert_resource", "submit_assignment", "remove_submission_file", "execute_quiz_action"}
                                 if enabled else {"convert_resource"})
                status = (await session.call_tool("get_capabilities", {})).structuredContent
                self.assertEqual(status["read_only"], not enabled)


if __name__ == "__main__":
    unittest.main()

