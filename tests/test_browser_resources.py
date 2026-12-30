from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from playwright.async_api import Error as PlaywrightError

from uit_mcp.browser_deadlines import BrowserDeadlineService, BrowserExtractionError, BrowserSessionExpiredError, BrowserRenderingError
from uit_mcp.config import Settings
from uit_mcp.course_models import Course as _Course
from uit_mcp.document_storage import DocumentStorage
from uit_mcp.document_service import DocumentService
from uit_mcp.errors import DocumentError


class _Download:
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def save_as(self, path: Path) -> None:
        path.write_bytes(self.data)


class _DownloadEvent:
    def __init__(self, page: "_Page", data: bytes) -> None:
        self.page = page
        self.data = data
        self.value = self._download()

    async def _download(self) -> _Download:
        return _Download(self.data)

    async def __aenter__(self) -> "_DownloadEvent":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class _Page:
    def __init__(self, data: bytes = b"document") -> None:
        self.url = "https://courses.example.test/"
        self.data = data
        self.redirect = False

    async def goto(self, url: str, **_: object) -> None:
        self.url = "https://elsewhere.example/file" if self.redirect else url

    def expect_download(self, **_: object) -> _DownloadEvent:
        return _DownloadEvent(self, self.data)


class _DownloadStartingPage(_Page):
    async def goto(self, url: str, **_: object) -> None:
        self.url = url
        raise PlaywrightError("Download is starting")


class _ModuleLocator:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows
        self._count = 1

    @property
    def first(self) -> "_ModuleLocator":
        return self

    async def count(self) -> int:
        return self._count

    async def evaluate_all(self, _script: str) -> list[dict[str, object]]:
        return self._rows

    async def get_attribute(self, _name: str) -> str:
        return ""


class _CourseContentsPage(_Page):
    fields: dict[str, object] = {}

    def locator(self, selector: str) -> _ModuleLocator:
        if selector == "li.section":
            return _ModuleLocator([{
                "id": "7102",
                "number": "0",
                "name": "General",
                "link": "https://courses.example.test/course/section.php?id=7102",
                "has_sectionname": True,
                "hidden": False,
                "activity_count": 3,
                "activities": [
                    {"id": 71003, "name": "Linear Regression", "href": "https://courses.example.test/mod/resource/view.php?id=71003", "module_type": "resource"},
                    {"id": 71003, "name": "Linear Regression", "href": "https://courses.example.test/mod/resource/view.php?id=71003", "module_type": "resource"},
                    {"id": 71004, "name": "Seminar slides", "href": "https://courses.example.test/mod/resource/view.php?id=71004", "module_type": "resource"},
                ],
            }])
        if selector == "body":
            return _ModuleLocator([])
        if "logout" in selector:
            return _ModuleLocator([])
        return _ModuleLocator([])

    async def evaluate(self, _script: str) -> object:
        return "111"


@pytest.mark.asyncio
async def test_browser_download_uses_storage_manifest_and_sanitizes_name(tmp_path: Path) -> None:
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_Page(),
        storage=DocumentStorage(tmp_path),
    )
    result = await service.download_resource(7, "/pluginfile.php/7/a.pdf", "../Week 1: notes?.pdf")
    path = tmp_path / result["local_path"]
    assert path.is_file() and path.is_relative_to(tmp_path)
    assert ".." not in path.name and ":" not in path.name
    assert DocumentStorage(tmp_path).load_manifest(7).entries


@pytest.mark.asyncio
async def test_browser_download_identifier_reads_and_survives_service_restart(tmp_path: Path) -> None:
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_Page(b"lecture notes: linear regression and regularization"),
        storage=DocumentStorage(tmp_path),
    )
    result = await service.download_resource(7, "/pluginfile.php/7/lecture.txt", "lecture.txt")
    identifier = result["local_path"]
    assert identifier == "courses/course-7/Browser resources/lecture.txt/lecture.txt"
    assert (await service.read_resource(identifier))["text"] == "lecture notes: linear regression and regularization"

    restarted = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_Page(),
        storage=DocumentStorage(tmp_path),
    )
    assert (await restarted.read_resource(identifier))["text"] == "lecture notes: linear regression and regularization"
    with pytest.raises(DocumentError):
        await restarted.read_resource(str(tmp_path / identifier))


@pytest.mark.asyncio
async def test_browser_course_contents_extracts_sections_and_deduplicated_activities(tmp_path: Path) -> None:
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_CourseContentsPage(),
    )
    result = await service.course_contents(7101)
    assert result["course_id"] == 7101
    sections = result["sections"]
    assert len(sections) == 1
    assert sections[0]["id"] == 7102
    assert sections[0]["number"] == 0
    assert sections[0]["name"] == "General"
    activities = sections[0]["activities"]
    assert [activity["url"] for activity in activities] == [
        "https://courses.example.test/mod/resource/view.php?id=71003",
        "https://courses.example.test/mod/resource/view.php?id=71004",
    ]
    assert [activity["id"] for activity in activities] == [71003, 71004]
    assert all(activity["activity_type"] == "resource" for activity in activities)
    assert result["warnings"] == ["section 0 rendered 3 activities but only 2 were extracted"]


@pytest.mark.asyncio
async def test_browser_assignment_extracts_structured_requirements_and_preserves_dates(tmp_path: Path) -> None:
    class _AssignmentPage(_Page):
        async def evaluate(self, _script: str) -> object:
            return {
                "title": "B?i t?p - Deadline: 10/11/2026",
                "dates": "Opened: Monday, 26 October 2026, 12:00 AM Due: Tuesday, 10 November 2026, 11:59 PM",
                "requirements": "Implement linear regression.",
                "attachmentLinks": [
                    {"name": "boston_housing.csv", "href": "https://courses.example.test/pluginfile.php/71006/mod_assign/introattachment/0/boston_housing.csv"},
                    {"name": "External", "href": "https://elsewhere.example/file.pdf"},
                ],
                "statusRows": [
                    {"label": "Submission status", "value": "Submitted for grading"},
                    {"label": "Grading status", "value": "Not graded"},
                    {"label": "File submissions", "value": "submission.ipynb"},
                ],
                "commentLink": "",
            }

    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_AssignmentPage(),
    )
    result = await service.assignment("https://courses.example.test/mod/assign/view.php?id=71005")
    assert result["assignment_id"] == 71005
    assert result["title"] == "B?i t?p - Deadline: 10/11/2026"
    assert "10 November 2026" in result["dates_display"]
    assert result["requirements"] == "Implement linear regression."
    assert [item["name"] for item in result["attachments"]] == ["boston_housing.csv"]
    assert result["attachments"][0]["url"].endswith("/pluginfile.php/71006/mod_assign/introattachment/0/boston_housing.csv")
    assert result["submission_status"] == "submitted"
    assert result["status_display"]["Grading status"] == "Not graded"
    assert result["submission_files"] == [{"name": "submission.ipynb"}]


@pytest.mark.asyncio
async def test_browser_download_accepts_playwright_download_navigation_error(tmp_path: Path) -> None:
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_DownloadStartingPage(),
        storage=DocumentStorage(tmp_path),
    )
    result = await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert (tmp_path / result["local_path"]).is_file()


@pytest.mark.asyncio
async def test_browser_download_rejects_external_urls_and_redirects(tmp_path: Path) -> None:
    service = BrowserDeadlineService(Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path), page=_Page())
    with pytest.raises(BrowserExtractionError):
        await service.download_resource(7, "https://elsewhere.example/file", "a.pdf")
    page = _Page()
    page.redirect = True
    service = BrowserDeadlineService(Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path), page=page)
    with pytest.raises(BrowserExtractionError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")


@pytest.mark.asyncio
async def test_browser_download_handles_expired_session_and_size_limit(tmp_path: Path) -> None:
    page = _Page(b"x" * (50 * 1024 * 1024 + 1))
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserRenderingError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    page = _Page()
    page.redirect = False
    original = page.goto
    async def login(*args: object, **kwargs: object) -> None:
        await original(*args, **kwargs)
        page.url = "https://courses.example.test/login/index.php"
    page.goto = login  # type: ignore[method-assign]
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserSessionExpiredError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")


def test_stored_document_reading_is_bounded_and_confined(tmp_path: Path) -> None:
    storage = DocumentStorage(tmp_path)
    path = storage.root / "courses" / "notes.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("hello\nworld", encoding="utf-8")
    reader = DocumentService(None, storage)  # type: ignore[arg-type]
    assert reader.read_stored("courses/notes.txt")["text"] == "hello\nworld"
    with pytest.raises(Exception):
        reader.read_stored("../notes.txt")

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("display", "expected", "warns"),
    [
        ("Submitted for grading", "submitted", False),
        ("Not submitted", "not_submitted", False),
        ("No submission", "not_submitted", False),
        ("Draft", "draft", False),
        ("", "unknown", True),
    ],
)
async def test_browser_assignment_submission_status_classification(
    tmp_path: Path, display: str, expected: str, warns: bool
) -> None:
    class _StatusPage(_Page):
        async def evaluate(self, _script: str) -> object:
            return {
                "title": "Assignment",
                "dates": "Due: Tuesday, 10 November 2026, 11:59 PM",
                "requirements": "Requirements",
                "attachmentLinks": [],
                "statusRows": [{"label": "Submission status", "value": display}] if display else [],
                "commentLink": "",
            }

    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_StatusPage(),
    )
    result = await service.assignment("https://courses.example.test/mod/assign/view.php?id=71005")
    assert result["submission_status"] == expected
    assert ("submission status row was not found" in result["warnings"]) is warns


@pytest.mark.asyncio
async def test_browser_calendar_uses_course_filter_and_extracts_events(tmp_path: Path) -> None:
    class _CalendarPage(_Page):
        def __init__(self) -> None:
            super().__init__()
            self.goto_calls: list[str] = []

        async def goto(self, url: str, **_: object) -> None:
            self.goto_calls.append(url)
            self.url = url

        async def evaluate(self, script: str) -> object:
            if "event-item" in script:
                return [{
                    "title": "Linear Regression due",
                    "href": "https://courses.example.test/mod/assign/view.php?id=71005",
                    "day": "2026-11-10",
                    "component": "mod_assign",
                    "event_type": "due",
                }]
            return None

        def locator(self, selector: str) -> _ModuleLocator:
            return _ModuleLocator([])

    page = _CalendarPage()
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
    )
    result = await service.calendar_events(7101)
    assert page.goto_calls == ["https://courses.example.test/calendar/view.php?view=month&course=7101"]
    assert result["events"][0]["title"] == "Linear Regression due"
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_browser_announcements_include_bounded_post_bodies(tmp_path: Path) -> None:
    class _AnnouncementsPage(_Page):
        def __init__(self) -> None:
            super().__init__()
            self.goto_calls: list[str] = []
            self.current_forum = ""

        async def goto(self, url: str, **_: object) -> None:
            self.goto_calls.append(url)
            self.url = url
            if "/mod/forum/view.php" in url:
                self.current_forum = url

        async def evaluate(self, script: str) -> object:
            if "discussion-list" in script:
                return [{
                    "title": "Welcome announcement",
                    "href": "https://courses.example.test/mod/forum/discuss.php?d=55",
                    "author_display": "Lecturer",
                    "last_post_display": "",
                    "posted_at": "2026-12-01T08:00:00+07:00",
                    "replies": "0",
                }]
            if "post-content" in script:
                return {"posts": [{
                    "post_key": "100",
                    "title": "Welcome announcement",
                    "author_display": "Lecturer",
                    "posted_at": "2026-12-01T08:00:00+07:00",
                    "text": "Lab starts next week.",
                    "truncated": False,
                }], "total": 1}
            return None

        def locator(self, selector: str) -> _ModuleLocator:
            if 'a[href*="/mod/forum/view.php?id="]' in selector:
                return _ModuleLocator([{"dummy": "https://courses.example.test/mod/forum/view.php?id=44"}])
            return _ModuleLocator([])

    page = _AnnouncementsPage()
    # _ModuleLocator returns rows as dicts; forum URL extraction expects strings.
    class _ForumLinksLocator(_ModuleLocator):
        async def evaluate_all(self, _script: str) -> list[str]:
            return ["https://courses.example.test/mod/forum/view.php?id=44"]

    page.locator = lambda selector: (  # type: ignore[method-assign]
        _ForumLinksLocator([]) if 'a[href*="/mod/forum/view.php?id="]' in selector else _ModuleLocator([])
    )
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
    )
    result = await service.announcements(7101)
    announcement = result["announcements"][0]
    assert announcement["posts"][0]["text"] == "Lab starts next week."
    assert announcement["body"] == "Lab starts next week."
    assert result["warnings"] == []
    assert any(url.endswith("/mod/forum/discuss.php?d=55") for url in page.goto_calls)

    discussions = await service.forum_discussions(7101)
    assert discussions["discussions"][0]["body"] == "Lab starts next week."
    listed = await service.forum_discussions(7101, include_posts=False)
    assert "body" not in listed["discussions"][0]


@pytest.mark.asyncio
async def test_browser_list_stored_resources_reports_account_scope(tmp_path: Path) -> None:
    root_storage = DocumentStorage(tmp_path)
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_Page(b"lecture notes"),
        storage=root_storage,
    )
    downloaded = await service.download_resource(7, "/pluginfile.php/7/lecture.txt", "lecture.txt")
    listed = await service.list_stored_resources()
    assert [item["local_path"] for item in listed] == [downloaded["local_path"]]
    assert listed[0]["course_id"] == 7
    assert listed[0]["exists"] is True
    assert root_storage.with_account("222").list_stored() == []

@pytest.mark.asyncio
async def test_browser_resource_discovery_and_bounded_batches(tmp_path: Path) -> None:
    class _DiscoveryService(BrowserDeadlineService):
        async def courses(self) -> list[dict[str, object]]:
            return [_Course(id=7101, full_name="CS901", short_name="CS901"), _Course(id=7, full_name="Other", short_name="Other")]

        async def course_contents(self, course_id: int) -> dict[str, object]:
            if course_id == 7:
                return {"course_id": 7, "sections": [{"id": 1, "number": 0, "name": "General", "activities": []}], "warnings": []}
            return {
                "course_id": 7101,
                "sections": [
                    {
                        "id": 1,
                        "number": 1,
                        "name": "Slides",
                        "activities": [
                            {"id": 71003, "name": "Linear Regression", "activity_type": "resource", "module_type": "resource", "url": "https://courses.example.test/mod/resource/view.php?id=71003"},
                            {"id": 71004, "name": "Gradient Descent", "activity_type": "resource", "module_type": "resource", "url": "https://courses.example.test/mod/resource/view.php?id=71004"},
                            {"id": 71007, "name": "Quiz 1", "activity_type": "quiz", "module_type": "quiz", "url": "https://courses.example.test/mod/quiz/view.php?id=71007"},
                        ],
                    }
                ],
                "warnings": [],
            }

    service = _DiscoveryService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_Page(b"document"),
        storage=DocumentStorage(tmp_path),
    )
    found = await service.find_resources(query="linear", section="slides", activity_type="resource", limit=5)
    assert [item["activity_id"] for item in found["resources"]] == [71003]
    quizzes = await service.find_resources(course_id=7101, activity_type="quiz")
    assert [item["activity_id"] for item in quizzes["resources"]] == [71007]

    batch = await service.download_resources([
        {"course_id": 7, "resource_url": "/pluginfile.php/7/lecture.txt", "filename": "lecture.txt"},
        {"course_id": 7, "resource_url": "https://elsewhere.example/file.txt", "filename": "bad.txt"},
    ])
    assert [item["status"] for item in batch["results"]] == ["downloaded", "failed"]
    path = batch["results"][0]["local_path"]
    read = await service.read_resources([path], max_chars_per_document=4, max_total_chars=10)
    assert read["documents"][0]["text"] == "docu"
    assert read["documents"][0]["truncated"] is True
    assert read["warnings"]

@pytest.mark.asyncio
async def test_browser_assignment_returns_one_entry_per_submitted_file(tmp_path: Path) -> None:
    class _MultiFilePage(_Page):
        async def evaluate(self, _script: str) -> object:
            return {
                "title": "Lab 2",
                "dates": "Due: 10 October 2026, 12:00 PM",
                "requirements": "Submit files.",
                "attachmentLinks": [],
                "statusRows": [{"label": "Submission status", "value": "Submitted for grading"}],
                "submissionFileLinks": [
                    {"name": "report.pdf", "href": "https://courses.example.test/pluginfile.php/1/assignsubmission_file/submission_files/2/report.pdf?forcedownload=1"},
                    {"name": "capture.pcapng", "href": "https://courses.example.test/pluginfile.php/1/assignsubmission_file/submission_files/2/capture.pcapng?forcedownload=1"},
                    {"name": "outside.pdf", "href": "https://elsewhere.example/outside.pdf"},
                ],
                "commentLink": "",
            }

    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_MultiFilePage(),
    )
    result = await service.assignment("https://courses.example.test/mod/assign/view.php?id=71008")
    assert [item["name"] for item in result["submission_files"]] == ["report.pdf", "capture.pcapng"]
    assert [item["path"] for item in result["submission_files"]] == [
        "/pluginfile.php/1/assignsubmission_file/submission_files/2/report.pdf",
        "/pluginfile.php/1/assignsubmission_file/submission_files/2/capture.pcapng",
    ]


@pytest.mark.asyncio
async def test_browser_grades_overview_lists_course_totals(tmp_path: Path) -> None:
    class _OverviewPage(_Page):
        def __init__(self) -> None:
            super().__init__()
            self.evaluate_calls = 0

        async def evaluate(self, _script: str) -> object:
            self.evaluate_calls += 1
            return {
                "found": True,
                "headers": ["Course name", "Grade"],
                "items": [{"course_id": 7101, "course_name": "CS901", "grade": "19.00"}],
            }

    page = _OverviewPage()
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
    )
    result = await service.grades(None)
    assert result["report"] == "overview"
    assert result["items"] == [{"course_id": 7101, "course_name": "CS901", "grade": "19.00"}]
    assert page.url == "https://courses.example.test/grade/report/overview/index.php"


@pytest.mark.asyncio
async def test_browser_quiz_info_includes_attempts_and_review_links(tmp_path: Path) -> None:
    class _QuizPage(_Page):
        async def evaluate(self, script: str) -> object:
            return {
                "title": "Midterm",
                "dates": "Opened: 10 November 2026",
                "info": {"Attempts allowed": "1"},
                "summary": {"Status": "Finished", "Grade": "10.00 out of 10.00 (100%)"},
                "attempts": [{
                    "label": "Attempt 1",
                    "summary": {"Status": "Finished", "Grade": "10.00 out of 10.00 (100%)"},
                    "review_url": "https://courses.example.test/mod/quiz/review.php?attempt=710009&cmid=71010",
                }],
                "reviewLinks": [{
                    "name": "Review",
                    "href": "https://courses.example.test/mod/quiz/review.php?attempt=710009&cmid=71010",
                }],
                "finalGrade": "Your final grade for this quiz is 10.00/10.00.",
            }

    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_QuizPage(),
    )
    result = await service.quiz_info("https://courses.example.test/mod/quiz/view.php?id=71010")
    assert result["attempts"][0]["label"] == "Attempt 1"
    assert result["attempts"][0]["review_url"].endswith("/mod/quiz/review.php?attempt=710009&cmid=71010")
    assert result["review_url"].endswith("/mod/quiz/review.php?attempt=710009&cmid=71010")
    assert "final grade" in result["final_grade"]


@pytest.mark.asyncio
async def test_browser_forum_discovery_lists_all_forums_and_prefers_announcements(tmp_path: Path) -> None:
    class _ForumCoursePage(_Page):
        def __init__(self) -> None:
            super().__init__()
            self.current = ""
            self.forum_links = [
                {"name": "General chat", "href": "https://courses.example.test/mod/forum/view.php?id=10"},
                {"name": "C\u00e1c th\u00f4ng b\u00e1o", "href": "https://courses.example.test/mod/forum/view.php?id=11"},
            ]
            self.forum_urls_visited: list[str] = []

        async def goto(self, url: str, **_: object) -> None:
            self.url = url
            if "/mod/forum/view.php" in url:
                self.forum_urls_visited.append(url)
                self.current = url

        async def evaluate(self, script: str) -> object:
            if "discussion-list" in script:
                return [{
                    "title": "Top notice",
                    "href": "https://courses.example.test/mod/forum/discuss.php?d=9",
                    "author_display": "Teacher",
                    "last_post_display": "",
                    "posted_at": "",
                    "replies": "0",
                }]
            return {"posts": [], "total": 0}

        def locator(self, selector: str) -> _ModuleLocator:
            class _Links(_ModuleLocator):
                async def evaluate_all(self, _script: str) -> list[dict[str, str]]:
                    return self_rows
            if 'a[href*="/mod/forum/view.php?id="]' in selector:
                self_rows = self.forum_links
                return _Links([])
            return _ModuleLocator([])

    page = _ForumCoursePage()
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
    )
    forums = await service.list_forums(718)
    assert [item["url"].rsplit("=", 1)[1] for item in forums["forums"]] == ["10", "11"]
    discussions = await service.forum_discussions(718, include_posts=False)
    assert page.forum_urls_visited == ["https://courses.example.test/mod/forum/view.php?id=11"]
    assert discussions["forum_url"].endswith("id=11")

@pytest.mark.asyncio
async def test_browser_assignment_extracts_structured_feedback_rubric_and_online_text(tmp_path: Path) -> None:
    class _FeedbackPage(_Page):
        async def evaluate(self, _script: str) -> object:
            return {
                "title": "Lab 6",
                "dates": "Due: 10 October 2026",
                "requirements": "Submit report.",
                "attachmentLinks": [],
                "statusRows": [
                    {"label": "Submission status", "value": "Submitted for grading"},
                    {"label": "Grading status", "value": "Graded"},
                    {"label": "Online text", "value": "My reflection text"},
                ],
                "feedbackNodes": ["Well argued."],
                "rubricCriteria": [{
                    "criterion": "Analysis",
                    "level": "Excellent",
                    "points": "4/4",
                    "feedback": "Clear reasoning",
                }],
                "commentNodes": ["Teacher: Nice work"],
                "onlineText": "",
            }
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_FeedbackPage(),
    )
    result = await service.assignment("https://courses.example.test/mod/assign/view.php?id=71011")
    assert result["feedback"]["grading_status"] == "Graded"
    assert result["feedback"]["text"] == "Well argued."
    assert result["rubric"]["present"] is True
    assert result["rubric"]["criteria"][0]["criterion"] == "Analysis"
    assert result["comments"] == ["Teacher: Nice work"]
    assert result["online_text"]["present"] is True
    assert result["online_text"]["text"] == "My reflection text"


@pytest.mark.asyncio
async def test_browser_quiz_review_extracts_questions_and_rejects_foreign_urls(tmp_path: Path) -> None:
    class _ReviewPage(_Page):
        async def evaluate(self, _script: str) -> object:
            return {
                "title": "Midterm review",
                "summary": {"Grade": "10.00 out of 10.00"},
                "questions": [{
                    "id": "question-1-24",
                    "number": "24",
                    "type": "multichoice",
                    "text": "How many sides does a triangle have?",
                    "answers": [
                        {"text": "Ba cạnh.", "selected": True, "correct": True},
                        {"text": "Four sides", "selected": False, "correct": False},
                    ],
                    "right_answer": "The correct answer is: Ba cạnh.",
                    "feedback": "Well done.",
                    "general_feedback": "",
                    "state": "Correct",
                    "grade": "Mark 0.40 out of 0.40",
                    "unsupported": [],
                }],
            }
    page = _ReviewPage()
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
    )
    result = await service.quiz_review("https://courses.example.test/mod/quiz/review.php?attempt=710009&cmid=71010")
    assert page.url.endswith("/mod/quiz/review.php?attempt=710009&cmid=71010")
    assert result["summary"]["Grade"] == "10.00 out of 10.00"
    question = result["questions"][0]
    assert question["type"] == "multichoice"
    assert question["selected_answers"] == ["Ba cạnh."]
    assert question["correct_answers"] == ["Ba cạnh."]
    assert question["grade"] == "Mark 0.40 out of 0.40"
    assert question["feedback"] == "Well done."
    with pytest.raises(BrowserExtractionError):
        await service.quiz_review("https://elsewhere.example/mod/quiz/review.php?attempt=1")
    with pytest.raises(BrowserExtractionError):
        await service.quiz_review("https://courses.example.test/mod/quiz/review.php?attempt=0")


@pytest.mark.asyncio
async def test_browser_resource_content_extracts_page_folder_and_external_url_metadata(tmp_path: Path) -> None:
    class _ContentPage(_Page):
        def __init__(self, payload: dict[str, object]) -> None:
            super().__init__()
            self.payload = payload
        async def evaluate(self, _script: str) -> object:
            return self.payload

    page = _ContentPage({
        "title": "T?i li?u l? thuy?t",
        "intro": "Lecture materials",
        "body": "Read the folder.",
        "links": [{"name": "Google Drive folder", "href": "https://drive.google.com/drive/folders/abc?usp=drive_link"}],
        "urlTarget": "https://drive.google.com/drive/folders/abc?usp=drive_link",
        "files": [],
        "chapters": [],
    })
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
    )
    result = await service.resource_content("https://courses.example.test/mod/url/view.php?id=71012")
    assert result["activity_type"] == "url"
    assert result["external_targets"][0]["url"].startswith("https://drive.google.com/")
    assert result["external_targets"][0]["metadata_only"] is True
    assert result["warnings"] == []

    folder_page = _ContentPage({
        "title": "Lab 5",
        "intro": "",
        "body": "Files",
        "links": [],
        "urlTarget": "",
        "files": [
            {"name": "Lab 5.pdf", "href": "https://courses.example.test/pluginfile.php/71013/mod_folder/content/0/Lab%205/Lab%205.pdf?forcedownload=1"},
            {"name": "Outside", "href": "https://elsewhere.example/file.pdf"},
        ],
        "chapters": [],
    })
    folder_service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=folder_page,
    )
    folder = await folder_service.resource_content("https://courses.example.test/mod/folder/view.php?id=71014")
    assert folder["activity_type"] == "folder"
    assert [item["name"] for item in folder["files"]] == ["Lab 5.pdf"]
    assert any("omitted" in warning for warning in folder["warnings"])

    with pytest.raises(BrowserExtractionError):
        await service.resource_content("https://courses.example.test/mod/quiz/view.php?id=1")


@pytest.mark.asyncio
async def test_browser_notifications_and_messages_are_bounded_read_only(tmp_path: Path) -> None:
    class _NotificationsPage(_Page):
        async def evaluate(self, _script: str) -> object:
            return {
                "count": "2",
                "items": [
                    {"id": "1", "unread": True, "message": "New grade", "timestamp": "now", "href": "https://courses.example.test/grade/"},
                    {"id": "2", "unread": False, "message": "Reminder", "timestamp": "yesterday", "href": "https://elsewhere.example/x"},
                ],
            }
    page = _NotificationsPage()
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
    )
    result = await service.notifications()
    assert result["count_display"] == "2"
    assert result["unread_count"] == 2
    assert result["notifications"][0]["message"] == "New grade"
    assert result["notifications"][1]["url"] == ""
    assert page.url.endswith("/message/output/popup/notifications.php")

    class _MessagesPage(_Page):
        async def evaluate(self, _script: str) -> object:
            return {
                "total": "3",
                "conversations": [{"conversation_id": "719", "user_id": "71019", "name": "Teacher", "preview": "Hello", "unread": True}],
                "messages": [],
            }
    message_page = _MessagesPage()
    message_service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=message_page,
    )
    messages = await message_service.messages()
    assert messages["total_display"] == "3"
    assert messages["conversations"][0]["conversation_id"] == "719"
    assert any("not rendered" in warning for warning in messages["warnings"])

@pytest.mark.asyncio
async def test_browser_resource_content_reports_direct_download_metadata(tmp_path: Path) -> None:
    class _DirectDownloadPage(_Page):
        def __init__(self) -> None:
            super().__init__()
            self.handlers: dict[str, object] = {}
            self.removed: list[str] = []

        def on(self, event: str, handler: object) -> None:
            self.handlers[event] = handler

        def remove_listener(self, event: str, handler: object) -> None:
            self.removed.append(event)

        async def goto(self, url: str, **_: object) -> None:
            download = type("_DownloadMeta", (), {
                "url": "https://courses.example.test/pluginfile.php/71015/mod_resource/content/4/template.docx",
                "suggested_filename": "template.docx",
            })()
            asyncio.get_running_loop().call_later(0.01, self.handlers["download"], download)
            raise PlaywrightError("Download is starting")

    page = _DirectDownloadPage()
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,
    )
    result = await service.resource_content("https://courses.example.test/mod/resource/view.php?id=71016")
    assert result["title"] == "template.docx"
    assert result["files"][0]["name"] == "template.docx"
    assert result["files"][0]["path"] == "/pluginfile.php/71015/mod_resource/content/4/template.docx"
    assert any("directly to a download" in warning for warning in result["warnings"])
    assert page.removed == ["download"]
    assert not any(path.suffix == ".docx" for path in tmp_path.rglob("*"))


def test_browser_inline_scripts_do_not_double_escape_regexes() -> None:
    source = (Path(__file__).resolve().parents[1] / "src" / "uit_mcp" / "browser_deadlines.py").read_text(encoding="utf-8")
    for token in (r"/\\b", r"/\\d", r"/\\s", r"/\\w"):
        assert token not in source
    assert "folderTree.closest('[data-activityname]" in source
    assert "contentRoot.querySelectorAll('a[href" in source
    assert "node.querySelector('strong')" in source
    assert "node.querySelector('[data-region=\"unread-count\"]')" in source

@pytest.mark.asyncio
async def test_browser_download_refuses_to_overwrite_unrelated_existing_file(tmp_path: Path) -> None:
    url = "/pluginfile.php/7/lecture.txt"
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_Page(b"new content"),
        storage=DocumentStorage(tmp_path),
    )
    first = await service.download_resource(7, url, "lecture.txt")
    target = tmp_path / first["local_path"]
    target.write_bytes(b"hand-edited notes")

    with pytest.raises(DocumentError, match="refusing to overwrite"):
        await service.download_resource(7, url, "lecture.txt")

    assert target.read_bytes() == b"hand-edited notes"


@pytest.mark.asyncio
async def test_browser_course_contents_normalizes_inline_folder_url_to_folder_view(tmp_path: Path) -> None:
    class _InlineFolderPage(_Page):
        def locator(self, selector: str) -> _ModuleLocator:
            if selector == "li.section":
                return _ModuleLocator([{
                    "id": "10206",
                    "number": "3",
                    "name": "THỰC HÀNH",
                    "link": "",
                    "has_sectionname": True,
                    "hidden": False,
                    "activity_count": 3,
                    "activities": [
                        {
                            "id": 21246,
                            "name": "TÀI LIỆU THỰC HÀNH",
                            "href": "https://courses.example.test/pluginfile.php/89756/mod_folder/content/0/Lab%205/Lab%205.pdf?forcedownload=1",
                            "module_type": "folder",
                        },
                        {
                            "id": 21247,
                            "name": "Empty inline folder",
                            "href": "",
                            "module_type": "folder",
                        },
                        {
                            "id": 21248,
                            "name": "Lecture PDF",
                            "href": "https://courses.example.test/mod/resource/view.php?id=21248",
                            "module_type": "resource",
                        },
                    ],
                }])
            return _ModuleLocator([])

        async def evaluate(self, _script: str) -> object:
            return "111"

    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_InlineFolderPage(),
    )
    result = await service.course_contents(1229)
    activities = result["sections"][0]["activities"]
    assert [(item["id"], item["activity_type"], item["url"]) for item in activities] == [
        (21246, "folder", "https://courses.example.test/mod/folder/view.php?id=21246"),
        (21247, "folder", "https://courses.example.test/mod/folder/view.php?id=21247"),
        (21248, "resource", "https://courses.example.test/mod/resource/view.php?id=21248"),
    ]
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_browser_find_resources_allows_none_and_all_activity_types(tmp_path: Path) -> None:
    from mcp.shared.memory import create_connected_server_and_client_session
    from uit_mcp.mcp_server import build_mcp_server

    class _MixedDiscoveryService(BrowserDeadlineService):
        async def course_contents(self, course_id: int) -> dict[str, object]:
            return {
                "course_id": course_id,
                "sections": [{
                    "id": 1,
                    "number": 1,
                    "name": "Unit 1",
                    "activities": [
                        {"id": 1, "name": "Slides", "activity_type": "resource", "module_type": "resource", "url": "https://courses.example.test/mod/resource/view.php?id=1"},
                        {"id": 2, "name": "Folder", "activity_type": "folder", "module_type": "folder", "url": "https://courses.example.test/mod/folder/view.php?id=2"},
                        {"id": 3, "name": "Drive Link", "activity_type": "url", "module_type": "url", "url": "https://courses.example.test/mod/url/view.php?id=3"},
                        {"id": 4, "name": "Quiz 1", "activity_type": "quiz", "module_type": "quiz", "url": "https://courses.example.test/mod/quiz/view.php?id=4"},
                    ],
                }],
                "warnings": [],
            }

    settings = Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path)
    service = _MixedDiscoveryService(settings, page=_Page(), storage=DocumentStorage(tmp_path))

    default_res = await service.find_resources(course_id=7101)
    assert [item["activity_id"] for item in default_res["resources"]] == [1]

    none_res = await service.find_resources(course_id=7101, activity_type=None)
    assert [item["activity_id"] for item in none_res["resources"]] == [1, 2, 3, 4]

    empty_res = await service.find_resources(course_id=7101, activity_type="")
    assert [item["activity_id"] for item in empty_res["resources"]] == [1, 2, 3, 4]

    all_res = await service.find_resources(course_id=7101, activity_type="all")
    assert [item["activity_id"] for item in all_res["resources"]] == [1, 2, 3, 4]

    folder_res = await service.find_resources(course_id=7101, activity_type="folder")
    assert [item["activity_id"] for item in folder_res["resources"]] == [2]

    server = build_mcp_server(settings=settings, browser_deadlines=service)
    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        tool_result = await session.call_tool("find_resources", {"course_id": 7101, "activity_type": None})
    assert tool_result.isError is False, tool_result.content
    payload = tool_result.structuredContent["result"] if "result" in tool_result.structuredContent else tool_result.structuredContent
    assert [item["activity_type"] for item in payload["resources"]] == ["resource", "folder", "url", "quiz"]
