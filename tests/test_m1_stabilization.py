from __future__ import annotations

import os
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from uit_mcp import browser_deadlines as browser_module
from uit_mcp.browser_deadlines import (
    BrowserDeadlineService,
    BrowserExtractionError,
    BrowserRenderingError,
    BrowserSessionExpiredError,
    _validated_download_url,
)
from uit_mcp.config import Settings
from uit_mcp.document_service import DocumentService
from uit_mcp.document_storage import DocumentStorage, StorageError
from uit_mcp.errors import AuthenticationError, DocumentError
from uit_mcp.mcp_server import build_mcp_server


class _Locator:
    def __init__(self, *, count: int = 0, attr: str = "") -> None:
        self._count = count
        self._attr = attr

    async def get_attribute(self, _name: str) -> str:
        return self._attr

    async def count(self) -> int:
        return self._count


class _AccountPage:
    def __init__(self, account_id: object = "111", data: bytes = b"document") -> None:
        self.url = "https://courses.example.test/"
        self.account_id = account_id
        self.data = data
        self.goto_calls: list[str] = []
        self.context = None

    async def goto(self, url: str, **_: object) -> None:
        self.goto_calls.append(url)
        self.url = url

    async def evaluate(self, _script: str) -> object:
        return self.account_id

    def locator(self, selector: str) -> _Locator:
        if selector == "body":
            return _Locator(count=1, attr="")
        if "logout" in selector:
            return _Locator(count=1)
        return _Locator()


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        *,
        headers: dict[str, str] | None = None,
        body: bytes = b"data",
        url: str = "https://courses.example.test/pluginfile.php/7/final.pdf",
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self._body = body
        self.url = url
        self.body_calls = 0
        self.disposed = False

    async def body(self) -> bytes:
        self.body_calls += 1
        return self._body

    async def dispose(self) -> None:
        self.disposed = True


class _FakeRequest:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def get(self, url: str, **kwargs: object) -> _FakeResponse:
        self.calls.append((url, dict(kwargs)))
        return self.responses.pop(0)


class _RequestPage(_AccountPage):
    def __init__(self, responses: list[_FakeResponse]) -> None:
        super().__init__("111")
        self.request = _FakeRequest(responses)
        self.context = SimpleNamespace(request=self.request)


class _Download:
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def save_as(self, path: Path) -> None:
        path.write_bytes(self.data)


class _DownloadEvent:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.value = self._download()

    async def _download(self) -> _Download:
        return _Download(self._data)

    async def __aenter__(self) -> "_DownloadEvent":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class _LegacyDownloadPage(_AccountPage):
    def __init__(self, data: bytes = b"hello") -> None:
        super().__init__("111", data)

    def expect_download(self, **_: object) -> _DownloadEvent:
        return _DownloadEvent(self.data)


class _FailWaitLocator:
    @property
    def first(self) -> "_FailWaitLocator":
        return self

    async def wait_for(self, **_: object) -> None:
        raise PlaywrightTimeoutError("timed out")


class _DeadlineFailingPage(_AccountPage):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__("111")
        self.tmp_path = tmp_path

    def locator(self, selector: str) -> object:
        if selector == "body":
            return _Locator(count=1, attr="")
        if "logout" in selector:
            return _Locator(count=1)
        return _FailWaitLocator()

    async def screenshot(self, path: str, **_: object) -> None:
        Path(path).write_bytes(b"png")


class _LoginRedirectPage(_AccountPage):
    async def goto(self, url: str, **_: object) -> None:
        self.goto_calls.append(url)
        self.url = "https://courses.example.test/login/index.php"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("/mod/resource/view.php?id=24443&token=secret", "https://courses.example.test/mod/resource/view.php?id=24443"),
        ("/pluginfile.php/7/a%20b.pdf?token=secret&forcedownload=1", "https://courses.example.test/pluginfile.php/7/a%20b.pdf?forcedownload=1"),
        ("/webservice/pluginfile.php/7/course/a.pdf?wstoken=secret", "https://courses.example.test/webservice/pluginfile.php/7/course/a.pdf"),
    ],
)
def test_download_route_validation_preserves_safe_routes_and_drops_sensitive_query(raw: str, expected: str) -> None:
    assert _validated_download_url("https://courses.example.test", raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "https://elsewhere.example/pluginfile.php/7/a.pdf",
        "http://courses.example.test/pluginfile.php/7/a.pdf",
        "https://user:pass@courses.example.test/pluginfile.php/7/a.pdf",
        "/pluginfile.php/7/a.pdf#fragment",
        "/pluginfile.php/7/a\\b.pdf",
        "/pluginfile.php/7/a\nb.pdf",
        "//elsewhere.example/pluginfile.php/7/a.pdf",
        "/pluginfile.php/7/%2e%2e/secret.pdf",
        "/pluginfile.php/7/%2fsecret.pdf",
        "/pluginfile.php/7/%5csecret.pdf",
        "/pluginfile.php/7/%252fsecret.pdf",
        "/pluginfile.php//a.pdf",
        "/pluginfile.php/7",
        "/webservice/pluginfile.php/7",
        "/mod/resource/view.php",
        "/mod/resource/view.php?id=0",
        "/mod/resource/view.php?id=-1",
        "/mod/resource/view.php?id=1&id=2",
        "/mod/resource/view.php?id=abc",
        "/course/view.php?id=1",
    ],
)
def test_download_route_validation_rejects_unsafe_or_wrong_routes(raw: str) -> None:
    with pytest.raises(BrowserExtractionError):
        _validated_download_url("https://courses.example.test", raw)


@pytest.mark.asyncio
async def test_request_download_follows_same_origin_redirect_and_cleans_temp(tmp_path: Path) -> None:
    first = _FakeResponse(302, headers={"Location": "/pluginfile.php/7/final.pdf?token=secret"})
    second = _FakeResponse(200, headers={"Content-Length": "5"}, body=b"hello")
    page = _RequestPage([first, second])
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path),
    )
    result = await service.download_resource(7, "/pluginfile.php/7/a.pdf?token=secret", "a.pdf")
    assert result["size"] == 5
    assert "|path:/webservice/pluginfile.php/7/a.pdf|" in result["resource_ref"]
    assert result["local_path"] == "courses/course-7/Browser resources/a.pdf/a.pdf"
    assert (tmp_path / result["local_path"]).read_bytes() == b"hello"
    assert all(response.disposed for response in (first, second))
    assert len(page.request.calls) == 2
    assert "token" not in page.request.calls[0][0]
    assert page.request.calls[0][1]["headers"]["Range"].startswith("bytes=0-")
    assert not list((tmp_path / ".browser-downloads").glob("*.part")) if (tmp_path / ".browser-downloads").exists() else True


@pytest.mark.asyncio
async def test_request_download_rejects_login_redirects_external_redirects_and_html(tmp_path: Path) -> None:
    login_response = _FakeResponse(302, headers={"Location": "/login/index.php"})
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_RequestPage([login_response]),  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserSessionExpiredError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert login_response.disposed

    external_response = _FakeResponse(302, headers={"Location": "https://evil.example/login/index.php"})
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_RequestPage([external_response]),  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserExtractionError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert external_response.disposed

    html_response = _FakeResponse(200, body=b"<!DOCTYPE html><html><body class='notloggedin'>login</body></html>")
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_RequestPage([html_response]),  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserSessionExpiredError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert html_response.disposed


@pytest.mark.asyncio
async def test_request_download_enforces_size_redirect_and_route_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_module, "_DOWNLOAD_SIZE_LIMIT", 4)
    oversized_header = _FakeResponse(200, headers={"Content-Length": "5"}, body=b"x")
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_RequestPage([oversized_header]),  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserRenderingError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert oversized_header.body_calls == 0
    assert oversized_header.disposed

    oversized_body = _FakeResponse(200, body=b"12345")
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_RequestPage([oversized_body]),  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserRenderingError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert oversized_body.disposed

    monkeypatch.setattr(browser_module, "_MAX_REDIRECTS", 1)
    first = _FakeResponse(302, headers={"Location": "/pluginfile.php/7/b.pdf"})
    second = _FakeResponse(302, headers={"Location": "/pluginfile.php/7/c.pdf"})
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_RequestPage([first, second]),  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserExtractionError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert first.disposed and second.disposed

    invalid_route = _FakeResponse(200, url="https://courses.example.test/course/view.php?id=1")
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_RequestPage([invalid_route]),  # type: ignore[arg-type]
        storage=DocumentStorage(tmp_path),
    )
    with pytest.raises(BrowserExtractionError):
        await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert invalid_route.disposed


@pytest.mark.asyncio
async def test_canonical_pluginfile_identity_ignores_query_variants(tmp_path: Path) -> None:
    storage = DocumentStorage(tmp_path)
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_LegacyDownloadPage(b"same"),  # type: ignore[arg-type]
        storage=storage,
    )
    first = await service.download_resource(7, "/pluginfile.php/7/a.pdf?token=one", "a.pdf")
    second = await service.download_resource(7, "/pluginfile.php/7/a.pdf?forcedownload=1", "a.pdf")
    assert first["resource_ref"] == second["resource_ref"]
    assert "|path:/webservice/pluginfile.php/7/a.pdf|" in first["resource_ref"]
    assert first["local_path"] == second["local_path"]
    assert len(storage.load_manifest(7).entries) == 1


@pytest.mark.asyncio
async def test_default_storage_scopes_by_account_and_fails_closed_without_identity(tmp_path: Path) -> None:
    settings = Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path)
    page_a = _RequestPage([_FakeResponse(200, body=b"private-a")])
    service_a = BrowserDeadlineService(settings, page=page_a)  # type: ignore[arg-type]
    result = await service_a.download_resource(7, "/pluginfile.php/7/a.txt", "a.txt")
    assert result["local_path"].startswith("courses/")
    assert (tmp_path / "accounts" / "111" / result["local_path"]).read_bytes() == b"private-a"
    assert page_a.goto_calls == ["https://courses.example.test/my/"]
    assert (await service_a.read_resource(result["local_path"]))["text"] == "private-a"

    service_b = BrowserDeadlineService(settings, page=_AccountPage("222"))  # type: ignore[arg-type]
    with pytest.raises(DocumentError):
        await service_b.read_resource(result["local_path"])

    legacy = tmp_path / "courses" / "legacy.txt"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("legacy", encoding="utf-8")
    with pytest.raises(DocumentError):
        await service_a.read_resource("courses/legacy.txt")

    missing_service = BrowserDeadlineService(settings, page=_AccountPage(None))  # type: ignore[arg-type]
    with pytest.raises(AuthenticationError):
        await missing_service.read_resource("courses/legacy.txt")


@pytest.mark.asyncio
async def test_explicit_storage_stays_unscoped_and_account_helpers_validate(tmp_path: Path) -> None:
    storage = DocumentStorage(tmp_path)
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=_LegacyDownloadPage(b"hello"),  # type: ignore[arg-type]
        storage=storage,
    )
    assert service._account_id is None
    await service._remember_account(service._page)  # type: ignore[arg-type]
    assert service._account_id == "111"
    assert service._scoped_storage().root == storage.root
    download = await service.download_resource(7, "/pluginfile.php/7/a.pdf", "a.pdf")
    assert download["local_path"].startswith("courses/")

    with pytest.raises(BrowserExtractionError):
        service.set_account_id("../bad")
    service.set_account_id("valid_1")
    assert service._account_id == "valid_1"

    async def evaluate_bool(_script: str) -> object:
        return True

    page = _AccountPage(False)
    page.evaluate = evaluate_bool  # type: ignore[method-assign]
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path),
        page=page,  # type: ignore[arg-type]
    )
    await service._remember_account(page)  # type: ignore[arg-type]
    assert service._account_id is None

    assert storage.with_account("111").root.name == "111"
    assert storage.with_account("111").root.parent.name == "accounts"
    with pytest.raises(StorageError):
        storage.with_account("../111")
    scoped = storage.with_account("111")
    with pytest.raises(StorageError):
        scoped.with_account("222")


def test_document_reading_limits_normalization_and_corruption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = DocumentStorage(tmp_path)
    reader = DocumentService(None, storage)  # type: ignore[arg-type]
    text_path = tmp_path / "courses" / "notes.txt"
    text_path.parent.mkdir(parents=True, exist_ok=True)
    text_path.write_bytes(b"hello\r\nworld")
    assert reader.read_stored("courses/notes.txt")["text"] == "hello\nworld"

    monkeypatch.setattr(DocumentService, "_MAX_READ_CHARS", 5)
    truncated = reader.read_stored("courses/notes.txt")
    assert truncated["text"] == "hello"
    assert truncated["truncated"] is True

    corrupt_pdf = tmp_path / "courses" / "broken.pdf"
    corrupt_pdf.write_bytes(b"not a pdf")
    with pytest.raises(DocumentError):
        reader.read_stored("courses/broken.pdf")

    corrupt_docx = tmp_path / "courses" / "broken.docx"
    corrupt_docx.write_bytes(b"not a zip")
    with pytest.raises(DocumentError):
        reader.read_stored("courses/broken.docx")

    valid_docx = tmp_path / "courses" / "valid.docx"
    with zipfile.ZipFile(valid_docx, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", '<w:document xmlns:w="urn:w"><w:body><w:p><w:t>Hello</w:t></w:p></w:body></w:document>')
    monkeypatch.setattr(DocumentService, "_MAX_READ_CHARS", 200_000)
    assert "Hello" in reader.read_stored("courses/valid.docx")["text"]

    doctype_docx = tmp_path / "courses" / "doctype.docx"
    with zipfile.ZipFile(doctype_docx, "w") as archive:
        archive.writestr("word/document.xml", '<!DOCTYPE x [<!ENTITY y "z">]><w:document/>')
    with pytest.raises(DocumentError):
        reader.read_stored("courses/doctype.docx")


def test_pdf_page_limit_and_office_archive_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdf

    class _FakePage:
        def __init__(self, text: str) -> None:
            self.text = text

        def extract_text(self) -> str:
            return self.text

    class _FakeReader:
        pages = [_FakePage("first"), _FakePage("second")]

    monkeypatch.setattr(pypdf, "PdfReader", lambda _path: _FakeReader())
    monkeypatch.setattr(DocumentService, "_MAX_PDF_PAGES", 1)
    storage = DocumentStorage(tmp_path)
    reader = DocumentService(None, storage)  # type: ignore[arg-type]
    pdf_path = tmp_path / "courses" / "two.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"fake")
    result = reader.read_stored("courses/two.pdf")
    assert result["text"] == "first"
    assert result["truncated"] is True

    docx_path = tmp_path / "courses" / "many.docx"
    with zipfile.ZipFile(docx_path, "w") as archive:
        archive.writestr("word/document.xml", "<w:document><w:t>one</w:t></w:document>")
        archive.writestr("word/other.xml", "<x/>")
    monkeypatch.setattr(DocumentService, "_MAX_ARCHIVE_MEMBERS", 1)
    with pytest.raises(DocumentError):
        reader.read_stored("courses/many.docx")


@pytest.mark.asyncio
async def test_deadlines_failure_does_not_write_private_screenshot_and_login_redirect_is_session_expired(tmp_path: Path) -> None:
    settings = Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path)
    service = BrowserDeadlineService(settings, page=_DeadlineFailingPage(tmp_path))  # type: ignore[arg-type]
    with pytest.raises(BrowserRenderingError):
        await service.deadlines()
    assert not (tmp_path / "browser-deadline-failure.png").exists()

    login_service = BrowserDeadlineService(settings, page=_LoginRedirectPage())  # type: ignore[arg-type]
    with pytest.raises(BrowserSessionExpiredError):
        await login_service.deadlines()


@pytest.mark.asyncio
async def test_mcp_registry_runtime_identity_and_async_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from uit_mcp import mcp_server as mcp_module

    calls = 0
    original = mcp_module._source_fingerprint

    def counted() -> str:
        nonlocal calls
        calls += 1
        return original()

    monkeypatch.setattr(mcp_module, "_source_fingerprint", counted)
    storage = DocumentStorage(tmp_path)
    note = tmp_path / "courses" / "note.txt"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("stored note", encoding="utf-8")
    settings = Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path)
    service = BrowserDeadlineService(settings, page=_AccountPage("111"), storage=storage)  # type: ignore[arg-type]
    server = build_mcp_server(settings=settings, browser_deadlines=service)
    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert len(names) == 26
        assert {"prepare_submission", "submit_assignment", "verify_submission"}.isdisjoint(names)
        assert "get_submission_status" in names
        assert {"list_stored_resources", "find_resources", "download_resources", "read_resources"} <= names
        status_result = await session.call_tool("get_server_status", {})
        read_result = await session.call_tool("read_resource", {"relative_path": "courses/note.txt"})
    assert status_result.isError is False, status_result.content
    assert read_result.isError is False, read_result.content
    status = status_result.structuredContent["result"] if "result" in status_result.structuredContent else status_result.structuredContent
    assert calls == 1
    assert status["pid"] == os.getpid()
    assert status["backend"] == "browser"
    assert datetime.fromisoformat(status["started_at"]).tzinfo is not None
    assert len(status["source_fingerprint"]) == 64
    assert len(status["tool_schema_fingerprint"]) == 64
    assert isinstance(status["auth_state_present"], bool)
    assert isinstance(status["storage_available"], bool)
    read_payload = read_result.structuredContent["result"] if "result" in read_result.structuredContent else read_result.structuredContent
    assert read_payload["text"] == "stored note"
