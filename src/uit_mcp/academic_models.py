from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from .config import redact_text


def _safe_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    return redact_text(value)


def _timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        numeric = int(value)
        return datetime.fromtimestamp(numeric, tz=UTC) if numeric > 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _positive_id(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _course_id(raw: dict[str, Any], fallback: int | None = None) -> int:
    for key in ("courseid", "course_id", "course"):
        value = raw.get(key)
        if isinstance(value, dict):
            value = value.get("id")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    if fallback is not None:
        return _positive_id(fallback, "course_id")
    raise ValueError("response item is missing a course identifier")


def _items(payload: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        raw_items = next((payload[key] for key in keys if isinstance(payload.get(key), list)), None)
        if raw_items is None:
            raise ValueError("response has no recognized item collection")
    else:
        raise ValueError("response must be an object or list")
    if not all(isinstance(item, dict) for item in raw_items):
        raise ValueError("response contains a malformed item")
    return raw_items


class AssignmentModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: int
    course_id: int
    name: str
    intro: str | None = None
    due_at: datetime | None = None
    cutoff_at: datetime | None = None
    no_submissions: bool | None = None
    grading_due_at: datetime | None = None

    @field_validator("name", "intro", mode="before")
    @classmethod
    def sanitize_text(cls, value: Any) -> Any:
        return _safe_text(value)

    @field_validator("due_at", "cutoff_at", mode="before")
    @classmethod
    def parse_dates(cls, value: Any) -> Any:
        return _timestamp(value)


class DeadlineModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    event_id: int
    course_module_id: int | None = None
    course_id: int
    name: str
    due_at: datetime | None = None
    cutoff_at: datetime | None = None

    @field_validator("name", mode="before")
    @classmethod
    def sanitize_name(cls, value: Any) -> Any:
        return _safe_text(value)

    @field_validator("due_at", "cutoff_at", mode="before")
    @classmethod
    def parse_dates(cls, value: Any) -> Any:
        return _timestamp(value)


class AnnouncementModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    id: int
    course_id: int
    forum_id: int
    subject: str
    created_at: datetime | None = None
    modified_at: datetime | None = None

    @field_validator("subject", mode="before")
    @classmethod
    def sanitize_subject(cls, value: Any) -> Any:
        return _safe_text(value)

    @field_validator("created_at", "modified_at", mode="before")
    @classmethod
    def parse_dates(cls, value: Any) -> Any:
        return _timestamp(value)


class GradeModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    course_id: int
    item_id: int | None = None
    item_name: str
    grade: str | None = None
    grade_raw: float | None = None
    grade_max: float | None = None
    feedback: str | None = None
    graded_at: datetime | None = None

    @field_validator("item_name", "grade", "feedback", mode="before")
    @classmethod
    def sanitize_text(cls, value: Any) -> Any:
        return _safe_text(value)

    @field_validator("graded_at", mode="before")
    @classmethod
    def parse_date(cls, value: Any) -> Any:
        return _timestamp(value)


def parse_assignments(payload: Any, *, course_id: int | None = None) -> tuple[AssignmentModel, ...]:
    """Parse the documented courses -> assignments response shape."""
    if not isinstance(payload, dict) or not isinstance(payload.get("courses"), list):
        raise ValueError("assignment response must contain courses")
    result: list[AssignmentModel] = []
    for raw_course in payload["courses"]:
        if not isinstance(raw_course, dict):
            raise ValueError("assignment course wrapper is malformed")
        course = _positive_id(raw_course.get("id", course_id), "course_id")
        assignments = raw_course.get("assignments")
        if not isinstance(assignments, list):
            raise ValueError("assignment collection is malformed")
        for raw in assignments:
            if not isinstance(raw, dict):
                raise ValueError("assignment item is malformed")
            name = raw.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("assignment is missing a name")
            result.append(AssignmentModel(
                id=_positive_id(raw.get("id"), "assignment_id"),
                course_id=course,
                name=name,
                intro=raw.get("intro"),
                due_at=raw.get("duedate"),
                cutoff_at=raw.get("cutoffdate"),
                no_submissions=bool(raw["nosubmissions"]) if isinstance(raw.get("nosubmissions"), (bool, int)) else None,
                grading_due_at=raw.get("gradingduedate"),
            ))
    return _dedupe(result, key=lambda item: (item.course_id, item.id))


def parse_deadlines(payload: Any, *, course_id: int) -> tuple[DeadlineModel, ...]:
    """Normalize course calendar events; only assignment due events are deadlines."""
    result: list[DeadlineModel] = []
    for raw in _items(payload, ("events",)):
        component = raw.get("component")
        event_type = raw.get("eventtype")
        module_name = raw.get("modulename")
        if component != "mod_assign" or event_type != "due" or module_name != "assign":
            continue
        event_course = _course_id(raw, course_id)
        if event_course != course_id:
            continue
        name = raw.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("deadline is missing a name")
        instance = raw.get("instance")
        result.append(DeadlineModel(
            event_id=_positive_id(raw.get("id"), "event_id"),
            course_module_id=instance if isinstance(instance, int) and not isinstance(instance, bool) and instance > 0 else None,
            course_id=event_course,
            name=name,
            due_at=raw.get("timestart"),
            cutoff_at=None,
        ))
    return _dedupe(result, key=lambda item: item.event_id)


def parse_announcements(
    payload: Any,
    *,
    course_id: int,
    forum_id: int,
) -> tuple[AnnouncementModel, ...]:
    """Parse documented discussions wrapper; never include author/user data or bodies."""
    if not isinstance(payload, dict):
        raise ValueError("forum discussion response must be an object")
    for warning in payload.get("warnings", []):
        if isinstance(warning, dict) and warning.get("warningcode"):
            raise ValueError("forum discussion response contains a warning")
    result: list[AnnouncementModel] = []
    for raw in _items(payload, ("discussions",)):
        event_course = _course_id(raw, course_id)
        if event_course != course_id:
            continue
        subject = raw.get("name")
        if not isinstance(subject, str) or not subject:
            raise ValueError("announcement is missing a subject")
        result.append(AnnouncementModel(
            id=_positive_id(raw.get("id"), "announcement_id"),
            course_id=event_course,
            forum_id=_positive_id(raw.get("forum"), "forum_id") if isinstance(raw.get("forum"), int) else forum_id,
            subject=subject,
            created_at=raw.get("timestart"),
            modified_at=raw.get("timemodified"),
        ))
    return _dedupe(result, key=lambda item: (item.forum_id, item.id))


def parse_grades(payload: Any, *, course_id: int) -> tuple[GradeModel, ...]:
    """Parse the usergrades -> gradeitems contract for the authenticated user."""
    if not isinstance(payload, dict):
        raise ValueError("grade response must be an object")
    result: list[GradeModel] = []
    for user_grade in _items(payload, ("usergrades",)):
        returned_course_id = _course_id(user_grade, course_id)
        if returned_course_id != course_id:
            continue
        for raw in _items(user_grade, ("gradeitems",)):
            name = raw.get("itemname")
            if not isinstance(name, str) or not name:
                raise ValueError("grade item is missing a name")
            raw_grade = raw.get("graderaw")
            grade_max = raw.get("grademax")
            result.append(GradeModel(
                course_id=course_id,
                item_id=raw.get("id") if isinstance(raw.get("id"), int) and not isinstance(raw.get("id"), bool) else None,
                item_name=name,
                grade=raw.get("gradeformatted"),
                grade_raw=float(raw_grade) if isinstance(raw_grade, (int, float)) and not isinstance(raw_grade, bool) else None,
                grade_max=float(grade_max) if isinstance(grade_max, (int, float)) and not isinstance(grade_max, bool) else None,
                feedback=raw.get("feedback"),
                graded_at=raw.get("gradedategraded"),
            ))
    return _dedupe(result, key=lambda item: item.item_id or item.item_name)


def _dedupe(items: list[Any], *, key: Any) -> tuple[Any, ...]:
    result: list[Any] = []
    seen: set[Any] = set()
    for item in items:
        identifier = key(item)
        if identifier not in seen:
            seen.add(identifier)
            result.append(item)
    return tuple(result)
