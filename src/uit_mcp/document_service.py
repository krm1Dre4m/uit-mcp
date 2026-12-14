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

    def read_stored(self, relative_path: str, *, max_chars: int = 200_000) -> dict[str, object]:
        """Read bounded text from a previously stored document."""
        if not isinstance(relative_path, str) or not relative_path or "\\" in relative_path:
            raise DocumentError("stored resource path is invalid")
        path = (self.storage.root / relative_path).resolve()
        try:
            path.relative_to(self.storage.root.resolve())
        except ValueError:
            raise DocumentError("stored resource path escaped storage root") from None
        if not path.is_file():
            raise DocumentError("stored resource was not found")
        if path.stat().st_size > 50 * 1024 * 1024:
            raise DocumentError("stored resource exceeds the reading size limit")
        suffix = path.suffix.casefold()
        if suffix in {".txt", ".md", ".csv", ".json", ".xml", ".html", ".log"}:
            text = path.read_text(encoding="utf-8", errors="replace")
        elif suffix in {".docx", ".pptx"}:
            with zipfile.ZipFile(path) as archive:
                names = [name for name in archive.namelist() if name.endswith(".xml") and ("document" in name or "slide" in name)]
                chunks: list[str] = []
                for name in names:
                    root = ET.fromstring(archive.read(name))
                    chunks.extend(item.text for item in root.iter() if item.text)
                text = "\n".join(chunks)
        elif suffix == ".pdf":
            try:
                from pypdf import PdfReader
                text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
            except ImportError:
                raise DocumentError("PDF text extraction requires the optional pypdf dependency") from None
            except Exception:
                raise DocumentError("PDF text extraction failed") from None
        else:
            raise DocumentError(f"text extraction is unsupported for {suffix or 'this file type'}")
        return {"path": relative_path, "mime_type": suffix, "text": text[:max_chars], "truncated": len(text) > max_chars}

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
