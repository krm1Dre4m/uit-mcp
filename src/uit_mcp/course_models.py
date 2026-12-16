"""Normalized, privacy-minimal models for Moodle course discovery responses."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import redact_text

_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"']+")
_SENSITIVE_QUERY_RE = re.compile(r"(?i)([?&](?:token|wstoken|sesskey|session|cookie|authorization|key)=)[^&#\s]+")


def _safe_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = redact_text(value)
    value = _SENSITIVE_QUERY_RE.sub(r"\1<redacted>", value)
    return _URL_RE.sub("[URL omitted]", value)


def _timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        numeric = int(value)
        if numeric <= 0:
            return None
        return datetime.fromtimestamp(numeric, tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _origin(url: str) -> tuple[str, str, int | None] | None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    return (parsed.scheme.casefold(), parsed.hostname.casefold(), parsed.port)


class ActivityType(StrEnum):
    RESOURCE = "resource"
    FOLDER = "folder"
    ASSIGNMENT = "assignment"
    URL = "url"
    PAGE = "page"
    FORUM = "forum"
    QUIZ = "quiz"
    FILE_ACTIVITY = "file_activity"
    OTHER = "other"


class DownloadReference(BaseModel):
    """Token-free path for Moodle's web-service file endpoint.

    The origin is intentionally not retained. A downloader combines this path
    with its configured Moodle origin and adds the token only for one request.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=len("/webservice/pluginfile.php/"))

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if not value.startswith("/webservice/pluginfile.php/"):
            raise ValueError("download reference must use the Moodle web-service file endpoint")
        if "?" in value or "#" in value or "\\" in value:
            raise ValueError("download reference must not contain query, fragment, or backslash data")
        parts = value.split("/")
        if any(part in {"", ".", ".."} for part in parts[3:]):
            raise ValueError("download reference contains an unsafe path")
        return value

    @classmethod
    def from_file_url(cls, file_url: Any, *, expected_base_url: str | None = None) -> "DownloadReference | None":
        """Normalize a Moodle ``fileurl`` without retaining its origin/query.

        Moodle commonly returns ``/pluginfile.php`` URLs even though tokenized
        web-service downloads use ``/webservice/pluginfile.php``. The path is
        converted to the dedicated endpoint; all query parameters, including
        any token, are discarded.
        """
        if not isinstance(file_url, str) or not file_url.strip():
            return None
        parsed = urlparse(file_url.strip())
        actual_origin = _origin(file_url.strip())
        if actual_origin is None:
            return None
        if expected_base_url is not None:
            expected = _origin(expected_base_url)
            if expected is None or actual_origin != expected:
                return None
        path = parsed.path
        if path.startswith("/pluginfile.php/"):
            path = "/webservice" + path
        elif not path.startswith("/webservice/pluginfile.php/"):
            return None
        decoded_parts = [unquote(part) for part in path.split("/")]
        if any(part in {"", ".", ".."} or "/" in part or "\\\\" in part for part in decoded_parts[3:]):
            return None
        try:
            return cls(path=path)
        except ValueError:
            return None


class ResourceMetadata(BaseModel):
    """One file-like item embedded in a Moodle module response."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    filename: str
    filepath: str | None = None
    mime_type: str | None = None
    file_size: int | None = Field(default=None, ge=0)
    modified_at: datetime | None = None
    resource_type: str
    source_module_id: int
    download_reference: DownloadReference | None = None

    @field_validator("filename", "filepath", "mime_type", "resource_type", mode="before")
    @classmethod
    def sanitize_strings(cls, value: Any) -> Any:
        return _safe_text(value) if isinstance(value, str) else value

    @field_validator("file_size", mode="before")
    @classmethod
    def parse_size(cls, value: Any) -> Any:
        return value if value is None else int(value)

    @field_validator("modified_at", mode="before")
    @classmethod
    def parse_modified_at(cls, value: Any) -> Any:
        if isinstance(value, datetime) or value is None:
            return value
        return _timestamp(value)

    @property
    def source_identity(self) -> str:
        reference = self.download_reference.path if self.download_reference else ""
        return f"module:{self.source_module_id}|path:{reference}|filename:{self.filename}"


class CourseModule(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: int
    name: str
    module_type: str
    activity_type: ActivityType
    instance_id: int | None = None
    visible: bool | None = None
    availability: str | None = None
    resources: tuple[ResourceMetadata, ...] = ()

    @field_validator("name", "module_type", mode="before")
    @classmethod
    def sanitize_strings(cls, value: Any) -> Any:
        return _safe_text(value) if isinstance(value, str) else value


class CourseSection(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: int
    number: int
    name: str = ""
    visible: bool | None = None
    summary: str | None = None
    modules: tuple[CourseModule, ...] = ()

    @field_validator("name", "summary", mode="before")
    @classmethod
    def sanitize_strings(cls, value: Any) -> Any:
        return _safe_text(value) if isinstance(value, str) else value


class Course(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: int
    full_name: str
    short_name: str
    visible: bool | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    summary: str | None = None
    sections: tuple[CourseSection, ...] = ()

    @field_validator("full_name", "short_name", "summary", mode="before")
    @classmethod
    def sanitize_strings(cls, value: Any) -> Any:
        return _safe_text(value) if isinstance(value, str) else value

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def parse_dates(cls, value: Any) -> Any:
        if isinstance(value, datetime) or value is None:
            return value
        return _timestamp(value)


def classify_activity(module_type: str) -> ActivityType:
    normalized = module_type.casefold()
    known = {
        "resource": ActivityType.RESOURCE,
        "folder": ActivityType.FOLDER,
        "assign": ActivityType.ASSIGNMENT,
        "assignment": ActivityType.ASSIGNMENT,
        "url": ActivityType.URL,
        "page": ActivityType.PAGE,
        "forum": ActivityType.FORUM,
        "quiz": ActivityType.QUIZ,
    }
    if normalized in known:
        return known[normalized]
    if normalized in {"book", "workshop", "lesson", "scorm", "h5pactivity", "imscp"}:
        return ActivityType.FILE_ACTIVITY
    return ActivityType.OTHER


def parse_course(raw: Any) -> Course:
    """Validate and normalize the Moodle core_enrol_get_users_courses result item."""
    if not isinstance(raw, dict):
        raise ValueError("course item must be an object")
    if not isinstance(raw.get("id"), int) or isinstance(raw.get("id"), bool) or raw["id"] <= 0:
        raise ValueError("course item has an invalid id")
    full_name = raw.get("fullname")
    short_name = raw.get("shortname")
    if not isinstance(full_name, str) or not isinstance(short_name, str):
        raise ValueError("course item is missing required names")
    if len(full_name) > 1024 or len(short_name) > 255:
        raise ValueError("course item names exceed expected limits")
    normalized: dict[str, Any] = {"id": raw["id"], "full_name": full_name, "short_name": short_name}
    if isinstance(raw.get("visible"), (bool, int)):
        normalized["visible"] = bool(raw["visible"])
    for source, target in (("startdate", "start_date"), ("enddate", "end_date")):
        if source in raw:
            normalized[target] = raw[source]
    if isinstance(raw.get("summary"), str):
        normalized["summary"] = raw["summary"]
    return Course.model_validate(normalized)


def parse_course_contents(course: Course, raw: Any, *, expected_base_url: str | None = None) -> Course:
    """Normalize sections/modules/files from core_course_get_contents."""
    if not isinstance(raw, list):
        raise ValueError("course contents must be a list")
    sections: list[CourseSection] = []
    for section in raw:
        if not isinstance(section, dict):
            raise ValueError("section item must be an object")
        section_id = section.get("id")
        number = section.get("section")
        if not isinstance(section_id, int) or isinstance(section_id, bool) or not isinstance(number, int) or isinstance(number, bool):
            raise ValueError("section item has invalid identifiers")
        if section_id < 0 or number < 0:
            raise ValueError("section item has invalid identifiers")
        modules_raw = section.get("modules", [])
        if modules_raw is None:
            modules_raw = []
        if not isinstance(modules_raw, list):
            raise ValueError("section modules must be a list")
        modules = [_parse_module(module, expected_base_url=expected_base_url) for module in modules_raw]
        visible = section.get("visible")
        sections.append(CourseSection(
            id=section_id,
            number=number,
            name=section.get("name") if isinstance(section.get("name"), str) else "",
            visible=bool(visible) if isinstance(visible, (bool, int)) else None,
            summary=section.get("summary") if isinstance(section.get("summary"), str) else None,
            modules=tuple(modules),
        ))
    return course.model_copy(update={"sections": tuple(sections)})


def _parse_module(raw: Any, *, expected_base_url: str | None = None) -> CourseModule:
    if not isinstance(raw, dict):
        raise ValueError("module item must be an object")
    module_id = raw.get("id")
    module_name = raw.get("name")
    module_type = raw.get("modname")
    if not isinstance(module_id, int) or isinstance(module_id, bool) or module_id <= 0:
        raise ValueError("module item has an invalid id")
    if not isinstance(module_name, str) or not isinstance(module_type, str) or not module_type:
        raise ValueError("module item is missing required name or type")
    instance_id = raw.get("instance")
    if not isinstance(instance_id, int) or isinstance(instance_id, bool) or instance_id <= 0:
        instance_id = None
    visible_raw = raw.get("visible")
    visible = bool(visible_raw) if isinstance(visible_raw, (int, bool)) else None
    availability_raw = raw.get("availability")
    if isinstance(availability_raw, str):
        availability = _safe_text(availability_raw)
    elif isinstance(availability_raw, dict):
        availability = _safe_text(json.dumps(availability_raw, ensure_ascii=False, sort_keys=True))
    else:
        availability = None
    resources: list[ResourceMetadata] = []
    contents = raw.get("contents", [])
    if contents is not None and not isinstance(contents, list):
        raise ValueError("module contents must be a list")
    for content in contents or []:
        if not isinstance(content, dict):
            raise ValueError("module content item must be an object")
        if content.get("type") != "file":
            continue
        filename = content.get("filename")
        if not isinstance(filename, str) or not filename:
            continue
        if len(filename) > 1024:
            raise ValueError("module filename exceeds expected limits")
        resource_type = content.get("type")
        if not isinstance(resource_type, str) or not resource_type:
            resource_type = classify_activity(module_type).value
        resources.append(ResourceMetadata(
            filename=filename,
            filepath=content.get("filepath") if isinstance(content.get("filepath"), str) else None,
            mime_type=content.get("mimetype") if isinstance(content.get("mimetype"), str) else None,
            file_size=content.get("filesize") if content.get("filesize") is not None else None,
            modified_at=content.get("timemodified"),
            resource_type=resource_type,
            source_module_id=module_id,
            download_reference=DownloadReference.from_file_url(
                content.get("fileurl"), expected_base_url=expected_base_url
            ),
        ))
    return CourseModule(
        id=module_id,
        name=module_name,
        module_type=module_type,
        activity_type=classify_activity(module_type),
        instance_id=instance_id,
        visible=visible,
        availability=availability,
        resources=tuple(resources),
    )
