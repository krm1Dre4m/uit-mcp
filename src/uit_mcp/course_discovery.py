"""Read-only application service for Moodle course discovery."""

from __future__ import annotations

from typing import Any

from .course_models import Course, parse_course, parse_course_contents
from .errors import CourseUnavailableError, ResponseFormatError
from .moodle_client import MoodleRestClient


class CourseDiscoveryService:
    """Translate documented Moodle API calls into privacy-minimal course models."""

    def __init__(self, client: MoodleRestClient) -> None:
        self._client = client

    async def list_enrolled_courses(self) -> tuple[Course, ...]:
        payload = await self._client.call(
            "core_enrol_get_users_courses", {"userid": 0, "returnusercount": False}
        )
        if not isinstance(payload, list):
            raise ResponseFormatError("Moodle enrolled-courses response had an unexpected format")
        by_id: dict[int, Course] = {}
        for item in payload:
            try:
                course = parse_course(item)
            except (TypeError, ValueError):
                raise ResponseFormatError("Moodle enrolled-courses response contained an invalid course") from None
            by_id.setdefault(course.id, course)
        return tuple(by_id.values())

    async def get_course_contents(self, course_id: int) -> Course:
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0:
            raise ValueError("course_id must be a positive integer")
        courses = await self.list_enrolled_courses()
        course = next((candidate for candidate in courses if candidate.id == course_id), None)
        if course is None:
            raise CourseUnavailableError("Course is unavailable to the authenticated user")
        payload: Any = await self._client.call("core_course_get_contents", {"courseid": course_id})
        try:
            return parse_course_contents(
                course,
                payload,
                expected_base_url=getattr(self._client, "base_url", None),
            )
        except (TypeError, ValueError):
            raise ResponseFormatError("Moodle course-contents response had an unexpected format") from None
