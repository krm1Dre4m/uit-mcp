from __future__ import annotations

from typing import Any

import httpx
import pytest

from uit_mcp.academic_models import parse_announcements, parse_assignments, parse_deadlines, parse_grades
from uit_mcp.academic_service import AcademicActivityService
from uit_mcp.errors import CourseUnavailableError
from uit_mcp.moodle_client import MoodleRestClient


class MockClient:
    base_url = "https://courses.example.test"

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, function: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((function, params or {}))
        return self.responses[function]


def test_assignment_parser_handles_moodle_course_wrapper_and_dedupes() -> None:
    assignments = parse_assignments({"courses": [{"id": 10, "assignments": [
        {"id": 4, "name": "Essay", "duedate": 1800000000, "cutoffdate": 0, "nosubmissions": 0},
        {"id": 4, "name": "Duplicate", "duedate": 1800000000},
    ]}]})
    assert len(assignments) == 1
    assert assignments[0].course_id == 10
    assert assignments[0].name == "Essay"
    assert assignments[0].due_at is not None
    assert assignments[0].cutoff_at is None
    assert assignments[0].no_submissions is False


def test_calendar_parser_keeps_only_assignment_due_events() -> None:
    deadlines = parse_deadlines({"events": [
        {"id": 40, "instance": 4, "courseid": 10, "name": "Essay due", "component": "mod_assign", "eventtype": "due", "modulename": "assign", "timesort": 1800000000, "timestart": 1800000000, "timeduration": 3600},
        {"id": 41, "instance": 8, "courseid": 10, "name": "Forum", "component": "mod_forum", "eventtype": "due", "modulename": "forum", "timesort": 1800000100},
        {"id": 42, "instance": 9, "courseid": 10, "name": "Grade due", "component": "mod_assign", "eventtype": "gradingdue", "modulename": "assign", "timesort": 1800000200},
    ]}, course_id=10)
    assert len(deadlines) == 1
    assert deadlines[0].event_id == 40
    assert deadlines[0].course_module_id == 4
    assert deadlines[0].due_at is not None
    assert deadlines[0].cutoff_at is None


def test_announcement_parser_discards_body_author_and_personal_data() -> None:
    items = parse_announcements({"discussions": [{
        "id": 70, "name": "Notice", "course": 10, "forum": 99, "timestart": 1800000000,
        "timemodified": 1800000001, "message": "private", "userfullname": "private user",
    }]}, course_id=10, forum_id=99)
    assert items[0].id == 70
    assert items[0].subject == "Notice"
    assert "private" not in items[0].model_dump_json()


def test_grade_parser_usergrades_wrapper_and_token_redaction() -> None:
    grades = parse_grades({"usergrades": [{"courseid": 10, "gradeitems": [{
        "id": 3, "itemname": "Midterm", "graderaw": 8, "grademax": 10,
        "gradeformatted": "8.00", "feedback": "token=secret",
    }]}]}, course_id=10)
    assert grades[0].grade_raw == 8
    assert grades[0].grade_max == 10
    assert "secret" not in grades[0].model_dump_json()


@pytest.mark.asyncio
async def test_academic_service_uses_specific_allowlisted_functions_and_enrollment() -> None:
    fake = MockClient({
        "core_enrol_get_users_courses": [{"id": 10, "fullname": "Course", "shortname": "C"}],
        "mod_assign_get_assignments": {"courses": [{"id": 10, "assignments": [{"id": 4, "name": "Essay"}]}]},
        "core_calendar_get_action_events_by_course": {"events": [{"id": 40, "instance": 4, "courseid": 10, "name": "Essay due", "component": "mod_assign", "eventtype": "due", "modulename": "assign", "timesort": 1800000000}]},
        "mod_forum_get_forums_by_courses": [{"id": 90, "course": 10, "type": "news"}],
        "mod_forum_get_forum_discussions": {"discussions": [{"id": 70, "name": "News", "course": 10, "forum": 90}]},
        "core_webservice_get_site_info": {"userid": 5},
        "gradereport_user_get_grade_items": {"usergrades": [
            {"userid": 5, "courseid": 10, "gradeitems": [{"id": 3, "itemname": "Exam", "graderaw": 8, "grademax": 10}]},
            {"userid": 6, "courseid": 10, "gradeitems": [{"id": 4, "itemname": "Other", "graderaw": 1, "grademax": 10}]},
        ]},
    })
    service = AcademicActivityService(fake)
    assert (await service.assignments(10))[0].name == "Essay"
    assert (await service.deadlines(10))[0].event_id == 40
    assert (await service.announcements(10))[0].subject == "News"
    grades = await service.grades(10)
    assert len(grades) == 1
    assert grades[0].grade_raw == 8
    assert grades[0].item_name == "Exam"
    functions = {name for name, _ in fake.calls}
    assert functions == {
        "core_enrol_get_users_courses", "mod_assign_get_assignments",
        "core_calendar_get_action_events_by_course", "mod_forum_get_forums_by_courses",
        "mod_forum_get_forum_discussions", "gradereport_user_get_grade_items", "core_webservice_get_site_info",
    }
    assert all(params == {"courseid": 10, "userid": 5} for name, params in fake.calls if name == "gradereport_user_get_grade_items")


@pytest.mark.asyncio
async def test_activity_rejects_non_enrolled_course_before_calling_activity_functions() -> None:
    fake = MockClient({"core_enrol_get_users_courses": []})
    with pytest.raises(CourseUnavailableError):
        await AcademicActivityService(fake).grades(99)
    assert [name for name, _ in fake.calls] == ["core_enrol_get_users_courses"]


@pytest.mark.asyncio
async def test_new_moodle_functions_work_through_mock_transport() -> None:
    from urllib.parse import parse_qs
    from uit_mcp.auth_providers import TokenAuthProvider

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        form = parse_qs(request.content.decode())
        if form["wsfunction"] == ["core_enrol_get_users_courses"]:
            return httpx.Response(200, request=request, json=[{"id": 10, "fullname": "Course", "shortname": "C"}])
        return httpx.Response(200, request=request, json={"courses": [{"id": 10, "assignments": [{"id": 4, "name": "Essay"}]}]})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with MoodleRestClient("https://courses.example.test", TokenAuthProvider("synthetic"), client=http) as client:
        result = await AcademicActivityService(client).assignments(10)
    assert result[0].name == "Essay"
    assert parse_qs(requests[1].content.decode())["wsfunction"] == ["mod_assign_get_assignments"]
