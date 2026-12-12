"""Read-only M4 academic activity retrieval using explicit Moodle functions."""

from __future__ import annotations

from .academic_models import (
    AnnouncementModel,
    AssignmentModel,
    DeadlineModel,
    GradeModel,
    parse_announcements,
    parse_assignments,
    parse_deadlines,
    parse_grades,
)
from .course_discovery import CourseDiscoveryService
from .errors import CourseUnavailableError, ResponseFormatError
from .moodle_client import MoodleRestClient

M4_READ_ONLY_FUNCTIONS = frozenset({
    "mod_assign_get_assignments",
    "core_calendar_get_action_events_by_course",
    "mod_forum_get_forums_by_courses",
    "mod_forum_get_forum_discussions",
    "gradereport_user_get_grade_items",
})


class AcademicActivityService:
    """Normalize assignments, deadlines, news-forum announcements, and grades."""

    def __init__(self, client: MoodleRestClient, discovery: CourseDiscoveryService | None = None) -> None:
        self._client = client
        self._discovery = discovery or CourseDiscoveryService(client)

    async def _require_enrolled(self, course_id: int) -> None:
        if not isinstance(course_id, int) or isinstance(course_id, bool) or course_id <= 0:
            raise ValueError("course_id must be a positive integer")
        courses = await self._discovery.list_enrolled_courses()
        if not any(course.id == course_id for course in courses):
            raise CourseUnavailableError("Course is unavailable to the authenticated user")

    async def assignments(self, course_id: int) -> tuple[AssignmentModel, ...]:
        await self._require_enrolled(course_id)
        payload = await self._client.call("mod_assign_get_assignments", {"courseids": [course_id]})
        try:
            return tuple(item for item in parse_assignments(payload, course_id=course_id) if item.course_id == course_id)
        except (TypeError, ValueError):
            raise ResponseFormatError("Moodle assignment response had an unexpected format") from None

    async def deadlines(self, course_id: int) -> tuple[DeadlineModel, ...]:
        await self._require_enrolled(course_id)
        payload = await self._client.call("core_calendar_get_action_events_by_course", {
            "courseid": course_id,
            "timesortfrom": 0,
            "limitnum": 50,
        })
        try:
            return parse_deadlines(payload, course_id=course_id)
        except (TypeError, ValueError):
            raise ResponseFormatError("Moodle deadline response had an unexpected format") from None

    async def announcements(self, course_id: int) -> tuple[AnnouncementModel, ...]:
        await self._require_enrolled(course_id)
        forums = await self._client.call("mod_forum_get_forums_by_courses", {"courseids": [course_id]})
        try:
            if not isinstance(forums, list) or not all(isinstance(item, dict) for item in forums):
                raise ValueError("forum collection is malformed")
            news_ids = sorted(
                item["id"] for item in forums
                if item.get("course") == course_id and item.get("type") == "news"
                and isinstance(item.get("id"), int) and not isinstance(item.get("id"), bool)
            )
        except (TypeError, ValueError):
            raise ResponseFormatError("Moodle forum response had an unexpected format") from None
        announcements: list[AnnouncementModel] = []
        for forum_id in news_ids:
            payload = await self._client.call("mod_forum_get_forum_discussions", {"forumid": forum_id})
            try:
                announcements.extend(parse_announcements(payload, course_id=course_id, forum_id=forum_id))
            except (TypeError, ValueError):
                raise ResponseFormatError("Moodle announcement response had an unexpected format") from None
        seen: set[tuple[int, int]] = set()
        return tuple(item for item in announcements if not ((item.forum_id, item.id) in seen or seen.add((item.forum_id, item.id))))

    async def grades(self, course_id: int) -> tuple[GradeModel, ...]:
        await self._require_enrolled(course_id)
        site_info = await self._client.call("core_webservice_get_site_info")
        user_id = site_info.get("userid") if isinstance(site_info, dict) else None
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
            raise ResponseFormatError("Moodle site info did not identify the authenticated user")
        payload = await self._client.call(
            "gradereport_user_get_grade_items", {"courseid": course_id, "userid": user_id}
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("usergrades"), list):
            raise ResponseFormatError("Moodle grade response had an unexpected format")
        own_grades = [item for item in payload["usergrades"] if isinstance(item, dict) and item.get("userid") == user_id]
        payload = {**payload, "usergrades": own_grades}
        try:
            return parse_grades(payload, course_id=course_id)
        except (TypeError, ValueError):
            raise ResponseFormatError("Moodle grade response had an unexpected format") from None
