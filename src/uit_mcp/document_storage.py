"""Secure local storage and atomic manifests for Moodle documents."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field

from .course_models import Course, CourseModule, CourseSection, ResourceMetadata
from .errors import StorageError

_INVALID_COMPONENT = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_component(value: str, *, fallback: str = "unnamed", max_length: int = 120) -> str:
    """Make a readable, cross-platform path component without traversal."""
    value = str(value).replace("/", "_").replace("\\", "_")
    value = value.replace("..", "_")
    value = _INVALID_COMPONENT.sub("_", value).strip().rstrip(".")
    value = re.sub(r"\s+", " ", value)
    if not value or value in {".", ".."} or value.startswith("."):
        value = f"_{value}" if value else fallback
    if value.upper().split(".", 1)[0] in _RESERVED_NAMES:
        value = f"_{value}"
    return value[:max_length].rstrip(" .") or fallback


def _safe_relative(path: Path, root: Path) -> str:
    try:
        relative = path.resolve().relative_to(root.resolve())
    except ValueError:
        raise StorageError("storage path escaped the configured root") from None
    return relative.as_posix()


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    course_id: int
    section_id: int
    module_id: int
    source_file_identity: str
    original_filename: str
    local_relative_path: str
    expected_file_size: int | None = Field(default=None, ge=0)
    moodle_modified_at: datetime | None = None
    downloaded_file_sha256: str | None = None
    status: str


class DocumentManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    course_id: int
    entries: dict[str, ManifestEntry] = Field(default_factory=dict)


class DocumentStorage:
    """Manage deterministic course paths and one JSON manifest per course."""

    def __init__(self, root: Path, *, account_id: str | None = None) -> None:
        self.root = root.expanduser().resolve()
        if account_id is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account_id):
                raise StorageError("account storage identifier is invalid")
            self.root = self.root / "accounts" / account_id
        self.account_id = account_id
        self.courses_root = self.root / "courses"
        self.manifests_root = self.root / "manifests"
        self.courses_root.mkdir(parents=True, exist_ok=True)
        self.manifests_root.mkdir(parents=True, exist_ok=True)

    def with_account(self, account_id: str) -> "DocumentStorage":
        """Return an isolated storage view for one authenticated Moodle account."""
        if self.account_id is not None:
            if self.account_id != account_id:
                raise StorageError("stored documents belong to a different account scope")
            return self
        return DocumentStorage(self.root, account_id=account_id)

    def manifest_path(self, course_id: int) -> Path:
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0:
            raise ValueError("course_id must be a positive integer")
        path = self.manifests_root / f"{course_id}.json"
        _safe_relative(path, self.root)
        return path

    def load_manifest(self, course_id: int) -> DocumentManifest:
        path = self.manifest_path(course_id)
        if not path.exists():
            return DocumentManifest(course_id=course_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            manifest = DocumentManifest.model_validate(data)
        except (OSError, ValueError, TypeError):
            raise StorageError("document manifest is invalid or unreadable") from None
        if manifest.course_id != course_id:
            raise StorageError("document manifest course identifier is invalid")
        return manifest

    def save_manifest(self, manifest: DocumentManifest) -> None:
        path = self.manifest_path(manifest.course_id)
        temporary = path.with_name(f".{path.name}.tmp")
        try:
            temporary.write_text(
                json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, path)
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise StorageError("could not update document manifest") from None

    def destination_for(
        self,
        course: Course,
        section: CourseSection,
        module: CourseModule,
        resource: ResourceMetadata,
        manifest: DocumentManifest | None = None,
    ) -> Path:
        manifest = manifest or self.load_manifest(course.id)
        identity = resource.source_identity
        existing = manifest.entries.get(identity)
        if existing is not None:
            candidate = self.root / Path(existing.local_relative_path)
            _safe_relative(candidate, self.root)
            return candidate

        base = (
            self.courses_root
            / sanitize_component(course.short_name, fallback=f"course-{course.id}")
            / sanitize_component(section.name or f"section-{section.number}", fallback=f"section-{section.number}")
            / sanitize_component(module.name, fallback=f"module-{module.id}")
        )
        filename = sanitize_component(resource.filename, fallback="document", max_length=180)
        candidate = base / filename
        used_paths = {entry.local_relative_path for entry in manifest.entries.values()}
        counter = 2
        while _safe_relative(candidate, self.root) in used_paths or candidate.exists():
            candidate = base / f"{Path(filename).stem} ({counter}){Path(filename).suffix}"
            counter += 1
        _safe_relative(candidate, self.root)
        return candidate

    @staticmethod
    def sha256(path: Path) -> str:
        digest = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            raise StorageError("could not read stored document") from None
        return digest.hexdigest()

    def entry_for(
        self,
        course: Course,
        section: CourseSection,
        module: CourseModule,
        resource: ResourceMetadata,
        destination: Path,
        *,
        status: str,
        sha256: str | None = None,
    ) -> ManifestEntry:
        return ManifestEntry(
            course_id=course.id,
            section_id=section.id,
            module_id=module.id,
            source_file_identity=resource.source_identity,
            original_filename=resource.filename,
            local_relative_path=_safe_relative(destination, self.root),
            expected_file_size=resource.file_size,
            moodle_modified_at=resource.modified_at,
            downloaded_file_sha256=sha256,
            status=status,
        )

    def list_stored(self) -> list[dict[str, object]]:
        """List manifest-associated stored documents for this account scope."""
        documents: list[dict[str, object]] = []
        for path in sorted(self.manifests_root.glob("*.json")):
            try:
                course_id = int(path.stem)
                manifest = self.load_manifest(course_id)
            except (ValueError, StorageError):
                continue
            for entry in manifest.entries.values():
                if entry.status != "downloaded":
                    continue
                local = self.root / Path(entry.local_relative_path)
                try:
                    _safe_relative(local, self.root)
                except StorageError:
                    continue
                documents.append({
                    "course_id": entry.course_id,
                    "section_id": entry.section_id,
                    "module_id": entry.module_id,
                    "resource_ref": entry.source_file_identity,
                    "filename": entry.original_filename,
                    "local_path": entry.local_relative_path,
                    "size": local.stat().st_size if local.is_file() else entry.expected_file_size,
                    "sha256": entry.downloaded_file_sha256,
                    "modified_at": entry.moodle_modified_at.isoformat() if entry.moodle_modified_at else None,
                    "exists": local.is_file(),
                })
        return documents

    def is_unchanged(self, entry: ManifestEntry, resource: ResourceMetadata, path: Path) -> bool:
        """Only skip when Moodle identity metadata is sufficiently unambiguous."""
        if entry.status != "downloaded" or not path.is_file():
            return False
        if resource.modified_at is None or entry.moodle_modified_at is None:
            return False
        if resource.modified_at != entry.moodle_modified_at or resource.file_size != entry.expected_file_size:
            return False
        if entry.downloaded_file_sha256 is None:
            return False
        return self.sha256(path) == entry.downloaded_file_sha256
