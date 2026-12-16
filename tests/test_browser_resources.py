from __future__ import annotations

from pathlib import Path

import pytest
from playwright.async_api import Error as PlaywrightError

from uit_mcp.browser_deadlines import BrowserDeadlineService, BrowserExtractionError, BrowserSessionExpiredError, BrowserRenderingError
from uit_mcp.config import Settings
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
                "id": "7399",
                "number": "0",
                "name": "General",
                "link": "https://courses.example.test/course/section.php?id=7399",
                "has_sectionname": True,
                "hidden": False,
                "activity_count": 3,
                "activities": [
                    {"id": 24443, "name": "Linear Regression", "href": "https://courses.example.test/mod/resource/view.php?id=24443", "module_type": "resource"},
                    {"id": 24443, "name": "Linear Regression", "href": "https://courses.example.test/mod/resource/view.php?id=24443", "module_type": "resource"},
                    {"id": 24444, "name": "Seminar slides", "href": "https://courses.example.test/mod/resource/view.php?id=24444", "module_type": "resource"},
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
    result = await service.course_contents(1073)
    assert result["course_id"] == 1073
    sections = result["sections"]
    assert len(sections) == 1
    assert sections[0]["id"] == 7399
    assert sections[0]["number"] == 0
    assert sections[0]["name"] == "General"
    activities = sections[0]["activities"]
    assert [activity["url"] for activity in activities] == [
        "https://courses.example.test/mod/resource/view.php?id=24443",
        "https://courses.example.test/mod/resource/view.php?id=24444",
    ]
    assert [activity["id"] for activity in activities] == [24443, 24444]
    assert all(activity["activity_type"] == "resource" for activity in activities)
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_browser_assignment_extracts_structured_requirements_and_preserves_dates(tmp_path: Path) -> None:
    class _AssignmentPage(_Page):
        async def evaluate(self, _script: str) -> object:
            return {
                "title": "B?i t?p - Deadline: 10/11/2026",
                "dates": "Opened: Monday, 26 October 2026, 12:00 AM Due: Tuesday, 10 November 2026, 11:59 PM",
                "requirements": "Implement linear regression.",
                "attachmentLinks": [
                    {"name": "boston_housing.csv", "href": "https://courses.example.test/pluginfile.php/95940/mod_assign/introattachment/0/boston_housing.csv"},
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
    result = await service.assignment("https://courses.example.test/mod/assign/view.php?id=24441")
    assert result["assignment_id"] == 24441
    assert result["title"] == "B?i t?p - Deadline: 10/11/2026"
    assert "10 November 2026" in result["dates_display"]
    assert result["requirements"] == "Implement linear regression."
    assert [item["name"] for item in result["attachments"]] == ["boston_housing.csv"]
    assert result["attachments"][0]["url"].endswith("/pluginfile.php/95940/mod_assign/introattachment/0/boston_housing.csv")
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
