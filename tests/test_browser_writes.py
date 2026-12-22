"""Synthetic, offline checks for prepared browser write workflows."""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import AsyncMock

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
            self.draft = list(self.state["files"])
        elif control.name == "Save changes":
            self.state.update(files=list(self.draft), status="Draft (not submitted)",
                              status_code="draft", modified=str(time.monotonic()))
        elif control.name == "Continue":
            self.state.update(status="Submitted for grading", status_code="submitted")

    async def manager_names(self, manager):
        return list(self.draft)

    async def upload_one(self, page, manager, payload):
        assert isinstance(payload["buffer"], bytes)
        self.draft.append(payload["name"])

    async def remove_one(self, page, manager, name):
        self.draft.remove(name)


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
        self.assertEqual(self.w.clicked, [])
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
                self.assertEqual(w.clicked, [])

    async def test_expired_plan(self):
        plan = await self.w.prepare_submission(ASSIGN, ["report.pdf"])
        self.w.plans[plan["approval_id"]].expires = time.monotonic() - 1
        with self.assertRaises(WriteRejected):
            await self.w.submit_assignment(plan["approval_id"], True)
        self.assertEqual(self.w.clicked, [])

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
                                 {"submit_assignment", "execute_quiz_action"} if enabled else set())
                status = (await session.call_tool("get_capabilities", {})).structuredContent
                self.assertEqual(status["read_only"], not enabled)


if __name__ == "__main__":
    unittest.main()

