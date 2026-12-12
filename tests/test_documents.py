from __future__ import annotations

import hashlib
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from uit_mcp.auth_providers import TokenAuthProvider
from uit_mcp.course_models import DownloadReference, parse_course, parse_course_contents
from uit_mcp.document_downloader import MoodleDocumentDownloader
from uit_mcp.document_service import DocumentService
from uit_mcp.document_storage import DocumentStorage, sanitize_component
from uit_mcp.errors import DownloadRejectedError, DownloadTimeoutError, InvalidFileReferenceError


def make_ref(path: str = "/webservice/pluginfile.php/1/course/file.pdf") -> DownloadReference:
    return DownloadReference(path=path)


def course_with_resource(tmp_path: Path, *, filename: str = "file.pdf", size: int | None = 4):
    course = parse_course({"id": 101, "fullname": "Course", "shortname": "CS"})
    content = [{"id": 1, "section": 0, "name": "Week", "modules": [{
        "id": 2, "name": "Reading", "modname": "resource", "contents": [{
            "type": "file", "filename": filename, "filepath": "/", "filesize": size,
            "timemodified": 100, "mimetype": "application/pdf",
            "fileurl": "https://courses.example.test/pluginfile.php/1/file.pdf?token=secret",
        }],
    }]}]
    return parse_course_contents(course, content, expected_base_url="https://courses.example.test")


@pytest.mark.parametrize("url, expected", [
    ("https://courses.example.test/pluginfile.php/1/a.pdf?token=secret", "/webservice/pluginfile.php/1/a.pdf"),
    ("https://courses.example.test/webservice/pluginfile.php/1/a.pdf?wstoken=secret", "/webservice/pluginfile.php/1/a.pdf"),
])
def test_file_url_becomes_origin_bound_token_free_reference(url: str, expected: str) -> None:
    reference = DownloadReference.from_file_url(url, expected_base_url="https://courses.example.test")
    assert reference is not None
    assert reference.path == expected
    assert "token" not in repr(reference)


def test_external_or_unexpected_file_url_is_rejected() -> None:
    assert DownloadReference.from_file_url(
        "https://external.example/pluginfile.php/1/a.pdf", expected_base_url="https://courses.example.test"
    ) is None
    assert DownloadReference.from_file_url(
        "https://courses.example.test/mod/resource/view.php?id=2", expected_base_url="https://courses.example.test"
    ) is None
    with pytest.raises(ValueError):
        DownloadReference(path="/webservice/pluginfile.php/1/../secret")


@pytest.mark.asyncio
async def test_streaming_binary_download_is_atomic_and_token_is_request_only(tmp_path: Path) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, request=request, headers={"content-length": "4", "content-type": "application/pdf"}, content=b"DATA")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    destination = tmp_path / "nested" / "file.pdf"
    async with MoodleDocumentDownloader(
        "https://courses.example.test", TokenAuthProvider("secret-token"), client=http, max_file_size=10
    ) as downloader:
        result = await downloader.download(make_ref(), destination, expected_size=4)
    assert destination.read_bytes() == b"DATA"
    assert result.sha256 == hashlib.sha256(b"DATA").hexdigest()
    assert captured[0].url.path == "/webservice/pluginfile.php/1/course/file.pdf"
    assert parse_qs(captured[0].url.query.decode())["token"] == ["secret-token"]


@pytest.mark.asyncio
async def test_download_rejects_html_and_cleans_partial_file(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, headers={"content-type": "text/html"}, content=b"<html>login</html>")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    destination = tmp_path / "file.pdf"
    async with MoodleDocumentDownloader("https://courses.example.test", TokenAuthProvider("secret"), client=http) as downloader:
        with pytest.raises(DownloadRejectedError):
            await downloader.download(make_ref(), destination)
    assert not destination.exists()
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.asyncio
async def test_download_rejects_size_mismatch_and_redirect(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("file.pdf"):
            return httpx.Response(302, request=request, headers={"location": "https://external.example/file"})
        return httpx.Response(200, request=request, headers={"content-length": "3"}, content=b"abc")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with MoodleDocumentDownloader("https://courses.example.test", TokenAuthProvider("secret"), client=http) as downloader:
        with pytest.raises(DownloadRejectedError):
            await downloader.download(make_ref(), tmp_path / "file.pdf", expected_size=4)


@pytest.mark.asyncio
async def test_timeout_is_safe(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("token=secret")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with MoodleDocumentDownloader("https://courses.example.test", TokenAuthProvider("secret"), client=http) as downloader:
        with pytest.raises(DownloadTimeoutError) as caught:
            await downloader.download(make_ref(), tmp_path / "file.pdf")
    assert "secret" not in str(caught.value)


def test_storage_sanitizes_windows_names_and_traversal() -> None:
    assert sanitize_component("..\\CON.txt") == "__CON.txt"
    assert ".." not in sanitize_component("../outside")
    assert sanitize_component("report?.pdf") == "report_.pdf"


@pytest.mark.asyncio
async def test_document_service_manifest_skip_and_changed_redownload(tmp_path: Path) -> None:
    course = course_with_resource(tmp_path)
    resource = course.sections[0].modules[0].resources[0]
    payloads = [b"DATA", b"NEW!"]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        payload = payloads[min(calls, len(payloads) - 1)]
        calls += 1
        return httpx.Response(200, request=request, headers={"content-length": str(len(payload))}, content=payload)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    storage = DocumentStorage(tmp_path / "storage")
    async with MoodleDocumentDownloader("https://courses.example.test", TokenAuthProvider("secret"), client=http) as downloader:
        service = DocumentService(downloader, storage)
        first = await service.download_course(course)
        second = await service.download_course(course)
        changed = course.model_copy(update={
            "sections": (course.sections[0].model_copy(update={
                "modules": (course.sections[0].modules[0].model_copy(update={
                    "resources": (resource.model_copy(update={"modified_at": resource.modified_at.replace(second=1)}),),
                }),),
            }),),
        })
        third = await service.download_course(changed)
    assert first.downloaded == 1
    assert second.skipped_unchanged == 1
    assert third.downloaded == 1
    assert calls == 2
    manifest = storage.load_manifest(101)
    assert manifest.entries[resource.source_identity].downloaded_file_sha256 == hashlib.sha256(b"NEW!").hexdigest()


def test_storage_paths_are_under_root_and_manifest_is_json(tmp_path: Path) -> None:
    storage = DocumentStorage(tmp_path / "storage")
    course = course_with_resource(tmp_path)
    section = course.sections[0]
    module = section.modules[0]
    resource = module.resources[0]
    path = storage.destination_for(course, section, module, resource)
    assert path.is_relative_to(storage.root)
    manifest = storage.load_manifest(course.id)
    entry = storage.entry_for(course, section, module, resource, path, status="failed")
    manifest.entries[resource.source_identity] = entry
    storage.save_manifest(manifest)
    assert '"status": "failed"' in storage.manifest_path(101).read_text(encoding="utf-8")



@pytest.mark.asyncio
async def test_concurrent_downloads_do_not_share_temporary_path(tmp_path: Path) -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, headers={"content-length": "4"}, content=b"DATA")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    destination = tmp_path / "same.pdf"
    async with MoodleDocumentDownloader(
        "https://courses.example.test", TokenAuthProvider("synthetic"), client=http
    ) as downloader:
        results = await asyncio.gather(
            downloader.download(make_ref(), destination),
            downloader.download(make_ref(), destination),
            return_exceptions=True,
        )
    assert sum(not isinstance(item, Exception) for item in results) == 1
    assert destination.read_bytes() == b"DATA"
    assert not list(tmp_path.glob("*.part"))
