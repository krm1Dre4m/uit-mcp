from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from uit_mcp.browser_deadlines import BrowserDeadlineService
from uit_mcp.config import Settings
from uit_mcp.document_storage import DocumentStorage
from uit_mcp.errors import DocumentError, DownloadRejectedError, InvalidFileReferenceError
from uit_mcp.google_drive import GoogleDriveService, parse_drive_folder_html
from uit_mcp.mcp_server import build_mcp_server

ROOT_URL = "https://drive.google.com/drive/folders/synthetic_folder_000001?usp=drive_link"
ROOT_ID = "synthetic_folder_000001"


def _row(file_id: str, label: str, mime: str = "application/pdf", target: str = "doc") -> str:
    jslog = base64.b64encode(json.dumps([None] * 10 + [mime]).encode()).decode()
    return (
        f'<tr data-id="{file_id}" data-target="{target}" jslog="o2HKfe:{jslog};x;">'
        f'<td aria-label="{label}"></td></tr>'
    )


def _page(*rows: str, title: str = "l? thuy?t - Google Drive") -> bytes:
    return f"<html><head><title>{title}</title></head><body>{''.join(rows)}<a href='https://accounts.google.com/ServiceLogin'>x</a></body></html>".encode()


def test_parse_rows_enriches_mime_detects_folders_and_ignores_bad_rows() -> None:
    page = _page(
        _row("file_00000001", "Sample - Chapter 1.pdf PDF Shared"),
        _row("folder_000001", "Nested material Folder Shared", "application/vnd.google-apps.folder", "folder"),
        _row("file_00000001", "duplicate.pdf PDF Shared"),
        _row("../bad", "bad.pdf PDF Shared"),
    )
    assert parse_drive_folder_html(page.decode()) == [
        {"file_id": "file_00000001", "filename": "Sample - Chapter 1.pdf", "mime_type": "application/pdf", "is_folder": False},
        {"file_id": "folder_000001", "filename": "Nested material", "mime_type": "application/vnd.google-apps.folder", "is_folder": True},
    ]


def test_folder_url_requires_https_drive_folder_path() -> None:
    assert GoogleDriveService.folder_id_from_url(ROOT_URL) == ROOT_ID
    assert GoogleDriveService.folder_id_from_url(f"https://drive.google.com/drive/u/0/folders/{ROOT_ID}") == ROOT_ID
    for url in (
        f"http://drive.google.com/drive/folders/{ROOT_ID}",
        f"https://evil.example/drive/folders/{ROOT_ID}",
        f"https://user:pass@drive.google.com/drive/folders/{ROOT_ID}",
        f"https://drive.google.com/drive/folders/{ROOT_ID}#fragment",
        "https://drive.google.com/file/d/synthetic_folder_000001/view",
    ):
        with pytest.raises(InvalidFileReferenceError):
            GoogleDriveService.folder_id_from_url(url)


@pytest.mark.asyncio
async def test_recursive_discovery_dedupes_and_bounds_depth_items_and_visited() -> None:
    pages = {
        ROOT_ID: _page(_row("file_00000001", "root.pdf PDF Shared"), _row("folder_000001", "Sub Folder Shared", "application/vnd.google-apps.folder", "folder")),
        "folder_000001": _page(
            _row("file_00000002", "nested.pdf PDF Shared"),
            _row("file_00000001", "same.pdf PDF Shared"),
            _row(ROOT_ID, "loop Folder Shared", "application/vnd.google-apps.folder", "folder"),
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        folder_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, request=request, headers={"content-type": "text/html"}, content=pages.get(folder_id, _page()))

    async with GoogleDriveService(transport=httpx.MockTransport(handler)) as service:
        listing = await service.discover_folder(ROOT_URL)
        shallow = await service.discover_folder(ROOT_URL, max_depth=0)
        limited = await service.discover_folder(ROOT_URL, max_items=1)
    assert [item["relative_path"] for item in listing["files"]] == ["root.pdf", "Sub/nested.pdf"]
    assert any("already visited" in warning for warning in listing["warnings"])
    assert [item["filename"] for item in shallow["files"]] == ["root.pdf"]
    assert any("depth limit" in warning for warning in shallow["warnings"])
    assert limited["truncated"] is True and len(limited["files"]) == 1


@pytest.mark.asyncio
async def test_discovery_rejects_login_page_but_allows_dormant_service_login_link() -> None:
    login_pages = [
        b"<html><head><title>Sign in - Google Accounts</title></head></html>",
        b"<html><body><input id='identifierId' type='email'></body></html>",
    ]

    async def run(body: bytes) -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, request=request, headers={"content-type": "text/html"}, content=body))
        async with GoogleDriveService(transport=transport) as service:
            with pytest.raises(DocumentError, match="not public"):
                await service.discover_folder(ROOT_URL)

    for body in login_pages:
        await run(body)


@pytest.mark.asyncio
async def test_download_uses_existing_storage_manifest_dedupes_and_preserves_unrelated_files(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == f"/drive/folders/{ROOT_ID}":
            return httpx.Response(200, request=request, headers={"content-type": "text/html"}, content=_page(
                _row("file_00000001", "root.pdf PDF Shared"),
                _row("folder_000001", "Sub Folder Shared", "application/vnd.google-apps.folder", "folder"),
            ))
        if request.url.path == "/drive/folders/folder_000001":
            return httpx.Response(200, request=request, headers={"content-type": "text/html"}, content=_page(_row("file_00000002", "nested.pdf PDF Shared")))
        file_id = request.url.params["id"]
        body = b"%PDF-1.7 root" if file_id == "file_00000001" else b"%PDF-1.7 nested"
        return httpx.Response(200, request=request, headers={"content-type": "application/pdf", "content-length": str(len(body))}, content=body)

    storage = DocumentStorage(tmp_path / "storage", account_id="71019")
    unrelated = storage.root / "courses/course-7102/Browser resources/Existing.pdf/Existing.pdf"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b"keep")
    async with GoogleDriveService(transport=httpx.MockTransport(handler)) as service:
        first = await service.download_folder(ROOT_URL, course_id=7102, folder_name="l\u00fd thuy\u1ebft", storage=storage)
        second = await service.download_folder(ROOT_URL, course_id=7102, folder_name="l\u00fd thuy\u1ebft", storage=storage)
    assert first["downloaded"] == 2 and first["failed"] == first["rejected"] == 0
    assert second["skipped_unchanged"] == 2 and second["downloaded"] == 0
    assert unrelated.read_bytes() == b"keep"
    manifest = storage.load_manifest(7102)
    assert len(manifest.entries) == 2
    for entry in manifest.entries.values():
        assert entry.status == "downloaded"
        assert "/Google Drive/l\u00fd thuy\u1ebft" in entry.local_relative_path
        assert entry.local_relative_path.endswith("/" + entry.original_filename)
        assert storage.sha256(storage.root / entry.local_relative_path) == entry.downloaded_file_sha256
    assert all("cookie" not in request.headers and "authorization" not in request.headers for request in requests)
    assert not list(storage.root.glob("**/*.part"))

    downloaded = [storage.root / entry.local_relative_path for entry in manifest.entries.values()]
    modified = next(path for path in downloaded if path.read_bytes() == b"%PDF-1.7 root")
    modified.write_bytes(b"hand-edited notes")
    async with GoogleDriveService(transport=httpx.MockTransport(handler)) as service:
        third = await service.download_folder(ROOT_URL, course_id=7102, folder_name="l\u00fd thuy\u1ebft", storage=storage)
    assert third["skipped_unchanged"] == 1
    assert third["rejected"] == 1
    assert modified.read_bytes() == b"hand-edited notes"


@pytest.mark.asyncio
async def test_workspace_native_file_is_rejected_without_download(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, request=request, headers={"content-type": "text/html"}, content=_page(
            _row("doc_00000001", "Notes Google Docs Shared", "application/vnd.google-apps.document")
        ))

    async with GoogleDriveService(transport=httpx.MockTransport(handler)) as service:
        result = await service.download_folder(ROOT_URL, course_id=7102, folder_name="l\u00fd thuy\u1ebft", storage=DocumentStorage(tmp_path / "storage"))
    assert result["rejected"] == 1 and result["downloaded"] == 0 and calls == 1


@pytest.mark.asyncio
async def test_download_follows_allowed_redirect_without_sending_credentials(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "drive.google.com":
            return httpx.Response(302, request=request, headers={"location": "https://drive.usercontent.google.com/download?id=file_00000001"})
        return httpx.Response(200, request=request, headers={"content-type": "application/pdf", "content-length": "8"}, content=b"%PDF-1.7")

    async with GoogleDriveService(transport=httpx.MockTransport(handler)) as service:
        size, digest = await service._download_file("file_00000001", tmp_path / "file.part")
    assert size == 8 and digest == hashlib.sha256(b"%PDF-1.7").hexdigest()
    assert [request.url.host for request in seen] == ["drive.google.com", "drive.usercontent.google.com"]
    assert all(set(request.headers).isdisjoint({"cookie", "authorization"}) for request in seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("response, match", [
    (httpx.Response(302, headers={"location": "https://evil.example/file"}), "untrusted host"),
    (httpx.Response(302, headers={"location": "https://drive.google.com/accounts/ServiceLogin"}), "not public"),
    (httpx.Response(404), "HTTP 404"),
    (httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>login</html>"), "HTML"),
    (httpx.Response(200, headers={"content-type": "application/pdf", "content-length": "50"}), "size limit"),
    (httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"x" * 20), "size limit"),
])
async def test_download_rejects_bad_responses(tmp_path: Path, response: httpx.Response, match: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response

    async with GoogleDriveService(transport=httpx.MockTransport(handler), max_file_size=10) as service:
        with pytest.raises(DocumentError, match=match):
            await service._download_file("file_00000001", tmp_path / "file.part")


@pytest.mark.asyncio
async def test_download_rejects_content_length_mismatch(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, headers={"content-type": "application/pdf", "content-length": "8"}, content=b"%PDF")

    async with GoogleDriveService(transport=httpx.MockTransport(handler)) as service:
        with pytest.raises(DocumentError, match="content length"):
            await service._download_file("file_00000001", tmp_path / "file.part")

@pytest.mark.asyncio
async def test_real_mcp_registry_exposes_drive_tools_and_uses_account_storage(tmp_path: Path) -> None:
    settings = Settings(base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path)
    storage = DocumentStorage(tmp_path, account_id="71019")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/drive/folders/"):
            return httpx.Response(200, request=request, headers={"content-type": "text/html"}, content=_page(
                _row("file_00000001", "lecture.pdf PDF Shared")
            ))
        return httpx.Response(200, request=request, headers={"content-type": "application/pdf", "content-length": "8"}, content=b"%PDF-1.7")

    service = BrowserDeadlineService(settings, storage=storage)
    drive = GoogleDriveService(transport=httpx.MockTransport(handler))
    server = build_mcp_server(settings=settings, browser_deadlines=service, google_drive=drive)
    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert {"discover_google_drive_folder", "download_google_drive_folder"} <= tools.keys()
        assert tools["download_google_drive_folder"].annotations.readOnlyHint is True
        assert {"list_courses", "download_resource", "get_assignment_feedback", "list_quizzes"} <= tools.keys()
        result = await session.call_tool("download_google_drive_folder", {"folder_url": ROOT_URL, "course_id": 7102})
    assert result.isError is False, result.content
    payload = result.structuredContent["result"] if "result" in result.structuredContent else result.structuredContent
    assert payload["downloaded"] == 1
    assert "/Google Drive/l\u00fd thuy\u1ebft/lecture.pdf" in payload["results"][0]["local_path"]
    assert (storage.root / payload["results"][0]["local_path"]).read_bytes() == b"%PDF-1.7"
