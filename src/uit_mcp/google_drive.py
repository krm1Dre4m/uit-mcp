"""Public Google Drive folder discovery and bounded document downloads."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlsplit

import httpx

from .course_models import ActivityType, Course, CourseModule, CourseSection, ResourceMetadata
from .document_storage import DocumentStorage, sanitize_component
from .errors import (
    DocumentError,
    DownloadHTTPError,
    DownloadNetworkError,
    DownloadRejectedError,
    DownloadTimeoutError,
    InvalidFileReferenceError,
    StorageError,
)

_DRIVE_HOST = "drive.google.com"
_DOWNLOAD_HOSTS = frozenset({"drive.google.com", "drive.usercontent.google.com", "docs.google.com"})
_DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_FOLDER_PATH = re.compile(r"^/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]{10,128})/?$")
_ROW = re.compile(r"<tr\b[^>]*>", re.IGNORECASE)
_ROW_CLOSE = re.compile(r"</tr\s*>", re.IGNORECASE)
_ATTR = re.compile(r"""([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_ARIA = re.compile(r"""aria-label\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_LABEL_SUFFIX = re.compile(
    r"(?i)\s+(?:PDF|Document|Spreadsheet|Presentation|Drawing|Image|Video|Audio|Archive|"
    r"Google Docs|Google Sheets|Google Slides|Microsoft Word|Microsoft Excel|Microsoft PowerPoint|"
    r"Folder|File)\s+Shared$|\s+Shared$|\s+Folder$"
)
_LOGIN_TITLE = re.compile(
    r"<title[^>]*>\s*(?:sign in(?:\s*[-\u2013]\s*google accounts)?|google drive(?:\s*[-\u2013]\s*sign in)?|"
    r"\u0111\u0103ng nh\u1eadp(?:\s*[-\u2013]\s*google accounts)?|google drive\s*[-\u2013]\s*\u0111\u0103ng nh\u1eadp)\s*</title>",
    re.IGNORECASE,
)
_LOGIN_FORM = re.compile(r"<input[^>]+id\s*=\s*[\"']identifierid[\"']", re.IGNORECASE)
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}

_MAX_FOLDER_HTML = 5 * 1024 * 1024
_MAX_FILE_SIZE = 50 * 1024 * 1024
_MAX_TOTAL_BYTES = 100 * 1024 * 1024
_MAX_REDIRECTS = 5
_MAX_DEPTH = 10
_MAX_ITEMS = 500
_MAX_DOWNLOAD_FILES = 100
_FOLDER_TIMEOUT_SECONDS = 45.0
_DOWNLOAD_TIMEOUT_SECONDS = 120.0


def _row_items(page: str) -> Iterable[tuple[str, str, str, str]]:
    """Yield ``(file_id, label, target, row_html)`` for rendered Drive rows."""
    position = 0
    while True:
        match = _ROW.search(page, position)
        if match is None:
            return
        close = _ROW_CLOSE.search(page, match.end())
        end = close.start() if close else min(len(page), match.end() + 20000)
        row_html = page[match.start():end]
        tag = match.group(0)
        attrs = {
            name.casefold(): html.unescape(value or single or "")
            for name, value, single in _ATTR.findall(tag)
        }
        label_match = _ARIA.search(row_html)
        label = html.unescape((label_match.group(1) or label_match.group(2) or "") if label_match else "").strip()
        yield attrs.get("data-id", ""), label, attrs.get("data-target", "").casefold(), row_html
        position = close.end() if close else end


def _filename_from_label(label: str) -> str:
    return _LABEL_SUFFIX.sub("", label).strip()

def _row_mime(row_html: str) -> str:
    """Decode the compact Drive row metadata for its MIME type."""
    match = re.search(r'jslog="([^"]*)"', row_html)
    if match is None:
        return ""
    encoded = re.search(r"o2HKfe:([^;\\\"]+)", match.group(1))
    if encoded is None:
        return ""
    try:
        payload = json.loads(base64.b64decode(encoded.group(1), validate=True))
    except (ValueError, TypeError):
        return ""
    return payload[10] if isinstance(payload, list) and len(payload) > 10 and isinstance(payload[10], str) else ""

def parse_drive_folder_html(page: str) -> list[dict[str, Any]]:
    """Parse public folder rows, enriching names and MIME types from row markup."""
    if not isinstance(page, str):
        raise DocumentError("Google Drive folder page is invalid")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for file_id, label, target, row_html in _row_items(page):
        if not _DRIVE_ID.fullmatch(file_id) or file_id in seen or not label:
            continue
        filename = _filename_from_label(label)
        if not filename:
            continue
        meta_mime = _row_mime(row_html)
        is_folder = (
            target in {"folder", "dir"}
            or meta_mime == "application/vnd.google-apps.folder"
            or (not target and bool(_LABEL_SUFFIX.search(label)) and label.casefold().endswith(("folder", "folder shared")))
        )
        seen.add(file_id)
        items.append({
            "file_id": file_id,
            "filename": filename,
            "mime_type": "application/vnd.google-apps.folder" if is_folder else meta_mime or None,
            "is_folder": is_folder,
        })
    return items


def _url_host_is_allowed(url: str, hosts: frozenset[str]) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname is not None
        and parsed.hostname.casefold() in hosts
        and parsed.port in {None, 443}
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
    )


class GoogleDriveService:
    """Discover and download public Google Drive folders without Moodle credentials."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = _FOLDER_TIMEOUT_SECONDS,
        download_timeout_seconds: float = _DOWNLOAD_TIMEOUT_SECONDS,
        max_file_size: int = _MAX_FILE_SIZE,
        max_total_bytes: int = _MAX_TOTAL_BYTES,
        max_items: int = _MAX_ITEMS,
        max_depth: int = _MAX_DEPTH,
    ) -> None:
        if (
            not isinstance(max_file_size, int)
            or isinstance(max_file_size, bool)
            or max_file_size <= 0
            or max_file_size > 500 * 1024 * 1024
        ):
            raise ValueError("max_file_size must be a positive bounded integer")
        if (
            not isinstance(max_total_bytes, int)
            or isinstance(max_total_bytes, bool)
            or max_total_bytes <= 0
            or max_total_bytes > 1024 * 1024 * 1024
        ):
            raise ValueError("max_total_bytes must be a positive bounded integer")
        if not isinstance(max_items, int) or isinstance(max_items, bool) or not 1 <= max_items <= 5000:
            raise ValueError("max_items must be between 1 and 5000")
        if not isinstance(max_depth, int) or isinstance(max_depth, bool) or not 0 <= max_depth <= 32:
            raise ValueError("max_depth must be between 0 and 32")
        if timeout_seconds <= 0 or download_timeout_seconds <= 0:
            raise ValueError("timeouts must be positive")
        self.max_file_size = max_file_size
        self.max_total_bytes = max_total_bytes
        self.max_items = max_items
        self.max_depth = max_depth
        self._owns_client = transport is None
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(timeout_seconds, connect=20.0),
            follow_redirects=False,
            # Deliberately no cookies, auth, headers, or Moodle client state.
        )
        self._header_timeout = httpx.Timeout(timeout_seconds, connect=20.0)
        self._download_timeout = httpx.Timeout(download_timeout_seconds, connect=20.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "GoogleDriveService":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    @staticmethod
    def folder_id_from_url(folder_url: str) -> str:
        if (
            not isinstance(folder_url, str)
            or not folder_url
            or folder_url != folder_url.strip()
            or len(folder_url) > 2048
            or folder_url.startswith("//")
            or "\\" in folder_url
            or any(ord(char) < 32 or ord(char) == 127 for char in folder_url)
        ):
            raise InvalidFileReferenceError("Google Drive folder URL is invalid")
        parsed = urlsplit(folder_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname is None
            or parsed.hostname.casefold() != _DRIVE_HOST
            or parsed.port not in {None, 443}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise InvalidFileReferenceError("only public Google Drive folder URLs are supported")
        match = _FOLDER_PATH.fullmatch(parsed.path)
        if match is None:
            raise InvalidFileReferenceError("Google Drive folder URL path is invalid")
        return match.group(1)

    def _check_page(self, response: httpx.Response, body: bytes) -> str:
        if response.status_code != 200:
            raise DownloadHTTPError(response.status_code)
        content_type = response.headers.get("content-type", "").casefold()
        if "text/html" not in content_type and "application/xhtml" not in content_type:
            raise DownloadRejectedError("Google Drive returned an unexpected folder response type")
        if len(body) > _MAX_FOLDER_HTML:
            raise DownloadRejectedError("Google Drive folder page exceeded the HTML size limit")
        try:
            page = body.decode("utf-8")
        except UnicodeDecodeError:
            page = body.decode("utf-8", errors="replace")
        # Public Drive pages include dormant ServiceLogin links; reject only explicit sign-in pages.
        if _LOGIN_TITLE.search(page) or _LOGIN_FORM.search(page):
            raise DocumentError("Google Drive folder requires authentication and is not public")
        return page

    async def _fetch_folder(self, folder_id: str) -> list[dict[str, Any]]:
        url = f"https://{_DRIVE_HOST}/drive/folders/{folder_id}"
        try:
            async with self._client.stream(
                "GET",
                url,
                headers={"Accept": "text/html,application/xhtml+xml", "Accept-Encoding": "identity"},
                follow_redirects=False,
                timeout=self._header_timeout,
            ) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    raise DocumentError("Google Drive folder requires authentication or is unavailable")
                if response.status_code != 200:
                    raise DownloadHTTPError(response.status_code)
                content_type = response.headers.get("content-type", "").casefold()
                if "text/html" not in content_type and "application/xhtml" not in content_type:
                    raise DownloadRejectedError("Google Drive returned an unexpected folder response type")
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > _MAX_FOLDER_HTML:
                        raise DownloadRejectedError("Google Drive folder page exceeded the HTML size limit")
                page = self._check_page(response, bytes(chunks))
        except DocumentError:
            raise
        except httpx.TimeoutException:
            raise DownloadTimeoutError("Google Drive folder discovery timed out") from None
        except httpx.RequestError:
            raise DownloadNetworkError("could not connect to Google Drive") from None
        return parse_drive_folder_html(page)

    @staticmethod
    def _safe_name(name: str) -> str | None:
        if not isinstance(name, str) or not name.strip():
            return None
        if name in {".", ".."} or any(char in name for char in ("/", "\\", "\x00", "\n", "\r")):
            return None
        if len(name) > 255:
            return None
        return name.strip()

    async def discover_folder(
        self,
        folder_url: str,
        *,
        max_depth: int | None = None,
        max_items: int | None = None,
    ) -> dict[str, Any]:
        """Discover files recursively in a public Drive folder, bounded by depth and item count."""
        root_id = self.folder_id_from_url(folder_url)
        depth_limit = self.max_depth if max_depth is None else max_depth
        item_limit = self.max_items if max_items is None else max_items
        if not isinstance(depth_limit, int) or isinstance(depth_limit, bool) or not 0 <= depth_limit <= 32:
            raise ValueError("max_depth must be between 0 and 32")
        if not isinstance(item_limit, int) or isinstance(item_limit, bool) or not 1 <= item_limit <= 5000:
            raise ValueError("max_items must be between 1 and 5000")
        files: list[dict[str, Any]] = []
        warnings: list[str] = []
        seen_files: set[str] = set()
        visited_folders: set[str] = {root_id}
        queue: deque[tuple[str, tuple[str, ...], int]] = deque([(root_id, (), 0)])
        truncated = False
        while queue:
            folder_id, path_parts, depth = queue.popleft()
            try:
                items = await self._fetch_folder(folder_id)
            except DocumentError as error:
                if depth == 0:
                    raise
                warnings.append("a nested Google Drive folder could not be read: " + str(error))
                continue
            for item in items:
                name = self._safe_name(str(item.get("filename", "")))
                if name is None:
                    warnings.append("Google Drive item with an unsafe or missing filename was skipped")
                    continue
                if item.get("is_folder"):
                    if depth >= depth_limit:
                        warnings.append(f"nested folder '{name}' was skipped at the depth limit")
                        continue
                    child_id = item["file_id"]
                    if child_id in visited_folders:
                        warnings.append(f"already visited nested folder '{name}' was skipped")
                        continue
                    visited_folders.add(child_id)
                    queue.append((child_id, (*path_parts, name), depth + 1))
                    continue
                if item["file_id"] in seen_files:
                    continue
                if len(files) >= item_limit:
                    truncated = True
                    warnings.append(f"Google Drive discovery stopped at the {item_limit}-item limit")
                    break
                seen_files.add(item["file_id"])
                relative_parts = (*path_parts, name)
                files.append({
                    "file_id": item["file_id"],
                    "filename": name,
                    "relative_path": "/".join(relative_parts),
                    "folder_path": "/".join(path_parts),
                    "mime_type": item.get("mime_type"),
                    "url": f"https://drive.google.com/file/d/{item['file_id']}/view",
                })
            if truncated:
                queue.clear()
        return {
            "folder_id": root_id,
            "files": files,
            "warnings": list(dict.fromkeys(warnings)),
            "truncated": truncated,
        }

    @staticmethod
    def _validate_redirect_location(current_url: str, raw: str) -> str:
        if (
            not isinstance(raw, str)
            or not raw.strip()
            or raw.strip().startswith("//")
            or "\\" in raw
            or any(ord(char) < 32 or ord(char) == 127 for char in raw)
        ):
            raise DownloadRejectedError("Google Drive redirect location is invalid")
        target = urljoin(current_url, raw.strip())
        parsed = urlsplit(target)
        path = parsed.path.casefold()
        login_path = path.startswith(("/accounts.", "/accounts/", "/servicelogin", "/signin", "/v3/signin"))
        if parsed.hostname.casefold() == "accounts.google.com" or login_path:
            raise DocumentError("Google Drive file requires authentication and is not public")
        if not _url_host_is_allowed(target, _DOWNLOAD_HOSTS):
            raise DownloadRejectedError("Google Drive redirected to an untrusted host")
        return target

    async def _download_file(self, file_id: str, temporary: Path) -> tuple[int, str]:
        if not _DRIVE_ID.fullmatch(file_id):
            raise InvalidFileReferenceError("Google Drive file identifier is invalid")
        current = f"https://{_DRIVE_HOST}/uc?export=download&id={file_id}"
        digest = hashlib.sha256()
        for attempt in range(_MAX_REDIRECTS + 1):
            if not _url_host_is_allowed(current, _DOWNLOAD_HOSTS):
                raise DownloadRejectedError("Google Drive download URL is invalid")
            try:
                async with self._client.stream(
                    "GET",
                    current,
                    headers={"Accept": "*/*", "Accept-Encoding": "identity"},
                    follow_redirects=False,
                    timeout=self._download_timeout,
                ) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        if attempt >= _MAX_REDIRECTS:
                            raise DownloadRejectedError("Google Drive download exceeded the redirect limit")
                        location = response.headers.get("location", "")
                        current = self._validate_redirect_location(current, location)
                        continue
                    if response.status_code not in {200, 206}:
                        raise DownloadHTTPError(response.status_code)
                    content_type = response.headers.get("content-type", "").casefold()
                    if "text/html" in content_type or "application/xhtml" in content_type:
                        raise DownloadRejectedError("Google Drive returned an unexpected HTML response")
                    content_length = response.headers.get("content-length")
                    declared: int | None = None
                    if content_length is not None:
                        if not content_length.isdigit():
                            raise DownloadRejectedError("Google Drive returned an invalid content length")
                        declared = int(content_length)
                        if declared > self.max_file_size:
                            raise DownloadRejectedError("Google Drive file exceeds the configured size limit")
                    digest = hashlib.sha256()
                    total = 0
                    first = bytearray()
                    with temporary.open("wb") as handle:
                        async for chunk in response.aiter_bytes():
                            if not chunk:
                                continue
                            if len(first) < 512:
                                first.extend(chunk[: 512 - len(first)])
                            total += len(chunk)
                            if total > self.max_file_size:
                                raise DownloadRejectedError("Google Drive file exceeds the configured size limit")
                            digest.update(chunk)
                            handle.write(chunk)
                    sample = bytes(first).lstrip().lower()
                    if sample.startswith((b"<!doctype html", b"<html")) or (
                        b"<body" in sample[:512] and b"login" in sample[:512]
                    ):
                        raise DownloadRejectedError("Google Drive returned an unexpected HTML response")
                    if declared is not None and total != declared:
                        raise DownloadRejectedError("downloaded file size differs from content length")
                    return total, digest.hexdigest()
            except DocumentError:
                raise
            except httpx.TimeoutException:
                raise DownloadTimeoutError("Google Drive document download timed out") from None
            except httpx.RequestError:
                raise DownloadNetworkError("could not connect to Google Drive") from None
            except OSError:
                raise StorageError("could not write the Google Drive document locally") from None
        raise DownloadRejectedError("Google Drive download exceeded the redirect limit")

    @staticmethod
    def _module_id(course_id: int, folder_name: str, folder_path: str, filename: str, file_id: str) -> int:
        seed = f"google-drive|course:{course_id}|folder:{folder_name}|path:{folder_path}|file:{filename}|id:{file_id}"
        return int.from_bytes(hashlib.sha256(seed.encode("utf-8")).digest()[:8], "big") & 0x7FFFFFFFFFFFFFFF or 1

    async def download_folder(
        self,
        folder_url: str,
        *,
        course_id: int,
        folder_name: str = "lý thuyết",
        storage: DocumentStorage,
        max_files: int = _MAX_DOWNLOAD_FILES,
    ) -> dict[str, Any]:
        """Download discovered public Drive files into existing account-scoped document storage."""
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0:
            raise ValueError("course_id must be a positive integer")
        if not isinstance(folder_name, str) or not folder_name.strip():
            raise ValueError("folder_name must be non-empty")
        if not isinstance(storage, DocumentStorage):
            raise ValueError("storage must be a DocumentStorage instance")
        if not isinstance(max_files, int) or isinstance(max_files, bool) or not 1 <= max_files <= _MAX_DOWNLOAD_FILES:
            raise ValueError(f"max_files must be between 1 and {_MAX_DOWNLOAD_FILES}")
        listing = await self.discover_folder(folder_url)
        warnings = list(listing["warnings"])
        files = listing["files"]
        if len(files) > max_files:
            warnings.append(f"Google Drive download limited to the first {max_files} files")
            files = files[:max_files]
        course = Course(id=course_id, full_name=f"course-{course_id}", short_name=f"course-{course_id}")
        section = CourseSection(id=course_id, number=1, name="Google Drive")
        manifest = storage.load_manifest(course_id)
        results: list[dict[str, Any]] = []
        total_bytes = 0
        reserved = {entry.local_relative_path for entry in manifest.entries.values()}

        for item in files:
            filename = item["filename"]
            folder_path = item["folder_path"]
            module_id = self._module_id(course_id, folder_name, folder_path, filename, item["file_id"])
            resource = ResourceMetadata(
                filename=filename,
                filepath=f"/{folder_path}/" if folder_path else "/",
                mime_type=item.get("mime_type"),
                file_size=None,
                modified_at=None,
                resource_type="google_drive",
                source_module_id=module_id,
                download_reference=None,
            )
            module_label = "/".join(part for part in (folder_name, folder_path) if part) or folder_name
            module = CourseModule(
                id=module_id,
                name=module_label,
                module_type="google_drive",
                activity_type=ActivityType.OTHER,
            )
            existing = manifest.entries.get(resource.source_identity)
            destination = storage.destination_for(course, section, module, resource, manifest)
            relative = destination.relative_to(storage.root).as_posix()
            if existing is None:
                if relative in reserved:
                    stem, suffix = destination.stem, destination.suffix
                    index = 2
                    while relative in reserved or destination.exists():
                        destination = destination.with_name(f"{stem} ({index}){suffix}")
                        relative = destination.relative_to(storage.root).as_posix()
                        index += 1
                reserved.add(relative)
            mime = str(item.get("mime_type") or "").casefold()
            if mime.startswith("application/vnd.google-apps."):
                results.append({
                    "status": "rejected",
                    "file_id": item["file_id"],
                    "filename": filename,
                    "detail": "Google Workspace native files are not directly downloadable",
                })
                continue
            if existing is not None and existing.status == "downloaded" and destination.is_file():
                try:
                    # shortcut: unchanged means the local file still matches the manifest hash, not remote Drive contents; upgrade if Drive exposes change metadata.
                    if existing.downloaded_file_sha256 and storage.sha256(destination) == existing.downloaded_file_sha256:
                        results.append({
                            "status": "skipped_unchanged",
                            "file_id": item["file_id"],
                            "filename": filename,
                            "local_path": existing.local_relative_path,
                        })
                        continue
                except StorageError:
                    pass

            temporary: Path | None = None
            try:
                if total_bytes >= self.max_total_bytes:
                    raise DownloadRejectedError("Google Drive batch exceeded the configured total byte limit")
                temporary_parent = storage.root / ".google-drive-downloads"
                temporary_parent.mkdir(parents=True, exist_ok=True)
                temporary = temporary_parent / f"{uuid.uuid4().hex}.part"
                size, digest = await self._download_file(item["file_id"], temporary)
                if total_bytes + size > self.max_total_bytes:
                    raise DownloadRejectedError("Google Drive batch exceeded the configured total byte limit")
                if destination.exists():
                    expected = existing.downloaded_file_sha256 if existing is not None else None
                    if not expected or storage.sha256(destination) != expected:
                        raise DownloadRejectedError(
                            "destination already exists; refusing to overwrite an unrelated or modified file"
                        )
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temporary, destination)
                temporary = None
                entry = storage.entry_for(
                    course, section, module, resource, destination,
                    status="downloaded",
                    sha256=digest,
                )
                manifest.entries[resource.source_identity] = entry
                storage.save_manifest(manifest)
                total_bytes += size
                results.append({
                    "status": "downloaded",
                    "file_id": item["file_id"],
                    "filename": filename,
                    "local_path": entry.local_relative_path,
                    "size": size,
                    "sha256": digest,
                })
            except (DocumentError, OSError) as error:
                if isinstance(error, OSError):
                    error = StorageError("could not write the Google Drive document locally")
                try:
                    entry = storage.entry_for(course, section, module, resource, destination, status="failed")
                    manifest.entries[resource.source_identity] = entry
                    storage.save_manifest(manifest)
                except (DocumentError, OSError):
                    pass
                rejected = isinstance(error, (InvalidFileReferenceError, DownloadRejectedError))
                results.append({
                    "status": "rejected" if rejected else "failed",
                    "file_id": item["file_id"],
                    "filename": filename,
                    "detail": str(error),
                })
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
        return {
            "course_id": course_id,
            "folder_id": listing["folder_id"],
            "folder_name": folder_name,
            "downloaded": sum(result["status"] == "downloaded" for result in results),
            "skipped_unchanged": sum(result["status"] == "skipped_unchanged" for result in results),
            "failed": sum(result["status"] == "failed" for result in results),
            "rejected": sum(result["status"] == "rejected" for result in results),
            "results": results,
            "warnings": list(dict.fromkeys(warnings)),
            "truncated": bool(listing["truncated"]),
        }
