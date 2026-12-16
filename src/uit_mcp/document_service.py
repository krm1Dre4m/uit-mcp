"""Read-only document orchestration, deduplication, and summaries."""

from __future__ import annotations

import asyncio
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .course_models import Course, CourseModule, CourseSection, ResourceMetadata
from .document_downloader import MoodleDocumentDownloader
from .document_storage import DocumentManifest, DocumentStorage
from .errors import AuthenticationError, DocumentError


DownloadStatus = Literal["downloaded", "skipped_unchanged", "failed", "rejected"]


@dataclass(frozen=True)
class ResourceResult:
    status: DownloadStatus
    filename: str
    local_path: str | None = None
    detail: str | None = None


@dataclass
class DownloadSummary:
    course_id: int
    results: list[ResourceResult] = field(default_factory=list)

    @property
    def downloaded(self) -> int:
        return sum(result.status == "downloaded" for result in self.results)

    @property
    def skipped_unchanged(self) -> int:
        return sum(result.status == "skipped_unchanged" for result in self.results)

    @property
    def failed(self) -> int:
        return sum(result.status == "failed" for result in self.results)

    @property
    def rejected(self) -> int:
        return sum(result.status == "rejected" for result in self.results)


class DocumentService:
    """Download file entries already discovered by the authenticated user."""

    def __init__(
        self,
        downloader: MoodleDocumentDownloader,
        storage: DocumentStorage,
        *,
        concurrency: int = 2,
    ) -> None:
        if not isinstance(concurrency, int) or isinstance(concurrency, bool) or not 1 <= concurrency <= 8:
            raise ValueError("concurrency must be between 1 and 8")
        self.downloader = downloader
        self.storage = storage
        self.concurrency = concurrency

    _MAX_READ_CHARS = 200_000
    _MAX_ARCHIVE_MEMBERS = 512
    _MAX_ARCHIVE_MEMBER_BYTES = 20 * 1024 * 1024
    _MAX_ARCHIVE_TOTAL_BYTES = 50 * 1024 * 1024
    _MAX_XML_NODES = 200_000
    _MAX_PDF_PAGES = 200

    def _bounded_text(self, path: Path, limit: int) -> tuple[str, bool]:
        # UTF-8 uses at most four bytes per code point; reading one extra byte detects truncation.
        byte_limit = limit * 4 + 1
        with path.open("rb") as handle:
            raw = handle.read(byte_limit)
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        return text[:limit], len(text) > limit or path.stat().st_size > len(raw)

    def _bounded_office_text(self, path: Path, limit: int) -> tuple[str, bool]:
        try:
            with zipfile.ZipFile(path) as archive:
                members = archive.infolist()
                if len(members) > self._MAX_ARCHIVE_MEMBERS:
                    raise DocumentError("stored office document contains too many archive members")
                if any(member.flag_bits & 1 for member in members):
                    raise DocumentError("encrypted office documents are unsupported")
                total = 0
                for member in members:
                    if member.file_size > self._MAX_ARCHIVE_MEMBER_BYTES:
                        raise DocumentError("stored office document member exceeds the processing size limit")
                    total += member.file_size
                    if total > self._MAX_ARCHIVE_TOTAL_BYTES:
                        raise DocumentError("stored office document exceeds the uncompressed processing limit")
                names = [
                    name for name in archive.namelist()
                    if name.endswith(".xml") and ("document" in name or "slide" in name)
                ]
                chunks: list[str] = []
                size = 0
                nodes = 0
                for name in names:
                    raw = archive.read(name)
                    if b"<!doctype" in raw[:4096].lower() or b"<!entity" in raw[:4096].lower():
                        raise DocumentError("stored office document contains unsupported XML declarations")
                    root = ET.fromstring(raw)
                    for item in root.iter():
                        nodes += 1
                        if nodes > self._MAX_XML_NODES:
                            raise DocumentError("stored office document exceeds the XML node processing limit")
                        if item.text:
                            chunks.append(item.text)
                            size += len(item.text) + 1
                            if size > limit:
                                return "\n".join(chunks)[:limit], True
                text = "\n".join(chunks)
                return text[:limit], len(text) > limit
        except DocumentError:
            raise
        except (zipfile.BadZipFile, zipfile.LargeZipFile, KeyError, RuntimeError, OSError, ET.ParseError):
            raise DocumentError("office document text extraction failed") from None

    def _bounded_pdf_text(self, path: Path, limit: int) -> tuple[str, bool]:
        try:
            from pypdf import PdfReader
        except ImportError:
            raise DocumentError("PDF text extraction requires the optional pypdf dependency") from None
        try:
            reader = PdfReader(str(path))
            total_pages = len(reader.pages)
            pages = min(total_pages, self._MAX_PDF_PAGES)
            chunks: list[str] = []
            size = 0
            for index in range(pages):
                extracted = reader.pages[index].extract_text() or ""
                chunks.append(extracted)
                size += len(extracted) + 1
                if size > limit:
                    return "\n".join(chunks)[:limit], True
            text = "\n".join(chunks)
            return text[:limit], total_pages > pages or len(text) > limit
        except Exception:
            raise DocumentError("PDF text extraction failed") from None

    def read_stored(self, relative_path: str, *, max_chars: int = 200_000) -> dict[str, object]:
        """Read bounded text from a previously stored document."""
        if (
            not isinstance(relative_path, str)
            or not relative_path
            or relative_path.startswith(("/", "\\"))
            or "\\" in relative_path
            or ":" in relative_path
            or any(part in {"", ".", ".."} for part in relative_path.split("/"))
        ):
            raise DocumentError("stored resource path is invalid")
        root = self.storage.root.resolve()
        path = (root / relative_path).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            raise DocumentError("stored resource path escaped storage root") from None
        if not path.is_file():
            raise DocumentError("stored resource was not found")
        if path.stat().st_size > 50 * 1024 * 1024:
            raise DocumentError("stored resource exceeds the reading size limit")
        limit = max_chars if isinstance(max_chars, int) and not isinstance(max_chars, bool) and max_chars > 0 else self._MAX_READ_CHARS
        limit = min(limit, self._MAX_READ_CHARS)
        suffix = path.suffix.casefold()
        try:
            if suffix in {".txt", ".md", ".csv", ".json", ".xml", ".html", ".log"}:
                text, truncated = self._bounded_text(path, limit)
            elif suffix in {".docx", ".pptx"}:
                text, truncated = self._bounded_office_text(path, limit)
            elif suffix == ".pdf":
                text, truncated = self._bounded_pdf_text(path, limit)
            else:
                raise DocumentError(f"text extraction is unsupported for {suffix or 'this file type'}")
        except DocumentError:
            raise
        except OSError:
            raise DocumentError("stored resource could not be read") from None
        return {"path": relative_path, "mime_type": suffix, "text": text, "truncated": truncated}

    async def download_resource(
        self,
        course: Course,
        section: CourseSection,
        module: CourseModule,
        resource: ResourceMetadata,
    ) -> ResourceResult:
        summary = await self._download_entries(course, [(section, module, resource)])
        return summary.results[0]

    async def download_module(self, course: Course, section: CourseSection, module: CourseModule) -> DownloadSummary:
        return await self._download_entries(course, [(section, module, resource) for resource in module.resources])

    async def download_course(self, course: Course) -> DownloadSummary:
        entries = [
            (section, module, resource)
            for section in course.sections
            for module in section.modules
            for resource in module.resources
        ]
        return await self._download_entries(course, entries)

    async def _download_entries(
        self,
        course: Course,
        items: list[tuple[CourseSection, CourseModule, ResourceMetadata]],
    ) -> DownloadSummary:
        summary = DownloadSummary(course_id=course.id)
        if not items:
            return summary
        manifest = self.storage.load_manifest(course.id)
        prepared: list[tuple[CourseSection, CourseModule, ResourceMetadata, Path]] = []
        reserved: set[str] = {entry.local_relative_path for entry in manifest.entries.values()}
        for section, module, resource in items:
            if resource.download_reference is None:
                summary.results.append(ResourceResult("rejected", resource.filename, detail="no validated Moodle file reference"))
                continue
            existing = manifest.entries.get(resource.source_identity)
            destination = self.storage.destination_for(course, section, module, resource, manifest)
            relative = destination.relative_to(self.storage.root).as_posix()
            if existing is None:
                # Reserve collision candidates before concurrent tasks start.
                if relative in reserved:
                    stem, suffix = destination.stem, destination.suffix
                    index = 2
                    while relative in reserved or destination.exists():
                        destination = destination.with_name(f"{stem} ({index}){suffix}")
                        relative = destination.relative_to(self.storage.root).as_posix()
                        index += 1
                reserved.add(relative)
            prepared.append((section, module, resource, destination))

        semaphore = asyncio.Semaphore(self.concurrency)
        manifest_lock = asyncio.Lock()

        async def process(section: CourseSection, module: CourseModule, resource: ResourceMetadata, destination: Path) -> ResourceResult:
            path = destination
            async with semaphore:
                previous = manifest.entries.get(resource.source_identity)
                if previous is not None and self.storage.is_unchanged(previous, resource, path):
                    return ResourceResult("skipped_unchanged", resource.filename, previous.local_relative_path)
                try:
                    downloaded = await self.downloader.download(
                        resource.download_reference,
                        path,
                        expected_size=resource.file_size,
                        replace_existing=previous is not None,
                    )
                    entry = self.storage.entry_for(
                        course, section, module, resource, path,
                        status="downloaded", sha256=downloaded.sha256,
                    )
                    async with manifest_lock:
                        manifest.entries[resource.source_identity] = entry
                        self.storage.save_manifest(manifest)
                    return ResourceResult("downloaded", resource.filename, entry.local_relative_path)
                except (DocumentError, AuthenticationError) as error:
                    entry = self.storage.entry_for(course, section, module, resource, path, status="failed")
                    async with manifest_lock:
                        manifest.entries[resource.source_identity] = entry
                        self.storage.save_manifest(manifest)
                    status: DownloadStatus = "rejected" if error.__class__.__name__ in {"InvalidFileReferenceError", "DownloadRejectedError"} else "failed"
                    return ResourceResult(status, resource.filename, detail=str(error))

        results = await asyncio.gather(*(process(*item) for item in prepared))
        summary.results.extend(results)
        return summary
