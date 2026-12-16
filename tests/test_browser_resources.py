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
    async def evaluate_all(self, _script: str) -> list[dict[str, object]]:
        return [
            {"id": 1, "name": "Linear Regression ", "url": "https://courses.example.test/mod/resource/view.php?id=24443", "type": "activity resource"},
            {"id": 2, "name": "Linear Regression", "url": "https://courses.example.test/mod/resource/view.php?id=24443", "type": "activity"},
            {"id": 3, "name": "Seminar slides", "url": "https://courses.example.test/mod/resource/view.php?id=24444", "type": "activity resource"},
        ]


class _CourseContentsPage(_Page):
    def locator(self, _selector: str) -> _ModuleLocator:
        return _ModuleLocator()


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
async def test_browser_course_contents_deduplicates_same_resource_url(tmp_path: Path) -> None:
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_CourseContentsPage(),
    )
    result = await service.course_contents(1073)
    modules = result["sections"][0]["modules"]  # type: ignore[index]
    assert [module["url"] for module in modules] == [
        "https://courses.example.test/mod/resource/view.php?id=24443",
        "https://courses.example.test/mod/resource/view.php?id=24444",
    ]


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
