from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from uit_mcp.course_discovery import CourseDiscoveryService
from uit_mcp.course_models import ActivityType
from uit_mcp.errors import CourseUnavailableError, PermissionDeniedError, ResponseFormatError

FIXTURES = Path(__file__).parent / "fixtures"
COURSES = json.loads((FIXTURES / "enrolled_courses.json").read_text(encoding="utf-8-sig"))
CONTENTS = json.loads((FIXTURES / "course_contents.json").read_text(encoding="utf-8-sig"))


class FakeMoodleClient:
    def __init__(self, responses: dict[str, Any] | None = None, errors: dict[str, Exception] | None = None) -> None:
        self.responses = responses or {}
        self.errors = errors or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, function: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((function, params or {}))
        if function in self.errors:
            raise self.errors[function]
        return self.responses.get(function)


@pytest.mark.asyncio
async def test_lists_courses_using_authenticated_user_id_and_deduplicates() -> None:
    fake = FakeMoodleClient({
        "core_enrol_get_users_courses": COURSES,
    })
    courses = await CourseDiscoveryService(fake).list_enrolled_courses()
    assert [course.id for course in courses] == [101, 202]
    assert courses[0].full_name == "Introduction to Computing"
    assert courses[0].visible is True
    assert courses[1].visible is False
    assert "hidden" not in courses[0].model_dump()
    assert fake.calls == [
        ("core_enrol_get_users_courses", {"userid": 0, "returnusercount": False}),
    ]
    assert "username" not in repr(courses)
    assert courses[0].model_dump().get("progress") is None


@pytest.mark.asyncio
async def test_empty_enrollment_returns_empty_tuple() -> None:
    fake = FakeMoodleClient({
        "core_enrol_get_users_courses": [],
    })
    assert await CourseDiscoveryService(fake).list_enrolled_courses() == ()


@pytest.mark.asyncio
async def test_invalid_current_user_id_is_safe_error() -> None:
    fake = FakeMoodleClient({"core_enrol_get_users_courses": {"not": "a list"}})
    with pytest.raises(ResponseFormatError, match="unexpected format"):
        await CourseDiscoveryService(fake).list_enrolled_courses()
    assert fake.calls == [("core_enrol_get_users_courses", {"userid": 0, "returnusercount": False})]


@pytest.mark.asyncio
async def test_malformed_enrollment_fails_safely() -> None:
    fake = FakeMoodleClient({
        "core_enrol_get_users_courses": {"courses": []},
    })
    with pytest.raises(ResponseFormatError, match="unexpected format"):
        await CourseDiscoveryService(fake).list_enrolled_courses()


@pytest.mark.asyncio
async def test_malformed_course_item_fails_without_echoing_response() -> None:
    fake = FakeMoodleClient({
        "core_enrol_get_users_courses": [{"id": -1, "fullname": "secret course", "shortname": "X"}],
    })
    with pytest.raises(ResponseFormatError) as caught:
        await CourseDiscoveryService(fake).list_enrolled_courses()
    assert "secret course" not in str(caught.value)


@pytest.mark.asyncio
async def test_course_contents_normalize_sections_modules_and_files() -> None:
    fake = FakeMoodleClient({
        "core_enrol_get_users_courses": [COURSES[0]],
        "core_course_get_contents": CONTENTS,
    })
    course = await CourseDiscoveryService(fake).get_course_contents(101)
    assert course.id == 101
    assert len(course.sections) == 2
    assert course.sections[0].visible is True
    assert course.sections[1].visible is False
    assert [module.activity_type for module in course.sections[0].modules] == [
        ActivityType.RESOURCE, ActivityType.FOLDER, ActivityType.ASSIGNMENT,
    ]
    resource = course.sections[0].modules[0]
    assert len(resource.resources) == 2
    assert resource.resources[0].filename == "syllabus.pdf"
    assert resource.resources[0].file_size == 4096
    assert resource.resources[0].source_module_id == 5001
    assert resource.resources[0].mime_type == "application/pdf"
    assert resource.resources[0].modified_at is not None
    assert resource.resources[0].model_dump().get("fileurl") is None
    assert resource.activity_type == ActivityType.RESOURCE
    assert course.sections[1].modules[0].activity_type == ActivityType.PAGE
    assert course.sections[1].modules[1].activity_type == ActivityType.URL
    assert course.sections[1].modules[2].activity_type == ActivityType.OTHER
    assert "token=" not in repr(course)
    assert "courses.example.invalid" not in repr(course)


@pytest.mark.asyncio
async def test_non_enrolled_or_unavailable_course_is_not_requested() -> None:
    fake = FakeMoodleClient({
        "core_enrol_get_users_courses": [COURSES[0]],
    })
    with pytest.raises(CourseUnavailableError, match="unavailable"):
        await CourseDiscoveryService(fake).get_course_contents(999)
    assert all(name != "core_course_get_contents" for name, _ in fake.calls)


@pytest.mark.asyncio
async def test_invalid_course_id_is_rejected_before_api_call() -> None:
    fake = FakeMoodleClient()
    with pytest.raises(ValueError):
        await CourseDiscoveryService(fake).get_course_contents(True)
    assert fake.calls == []


@pytest.mark.asyncio
async def test_malformed_contents_are_safe_errors() -> None:
    fake = FakeMoodleClient({
        "core_enrol_get_users_courses": [COURSES[0]],
        "core_course_get_contents": [{"id": 1, "section": "not-an-int", "modules": []}],
    })
    with pytest.raises(ResponseFormatError, match="unexpected format"):
        await CourseDiscoveryService(fake).get_course_contents(101)


@pytest.mark.asyncio
async def test_api_errors_propagate_as_safe_typed_errors() -> None:
    fake = FakeMoodleClient(errors={"core_enrol_get_users_courses": PermissionDeniedError("nopermissions", "Moodle denied access to this function")})
    with pytest.raises(PermissionDeniedError) as caught:
        await CourseDiscoveryService(fake).list_enrolled_courses()
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
async def test_empty_modules_and_file_collections_are_supported() -> None:
    fake = FakeMoodleClient({
        "core_enrol_get_users_courses": [COURSES[0]],
        "core_course_get_contents": [{"id": 10, "section": 0, "modules": [
            {"id": 9, "name": "No files", "modname": "folder", "contents": []},
        ]}],
    })
    course = await CourseDiscoveryService(fake).get_course_contents(101)
    assert course.sections[0].modules[0].resources == ()


def test_non_file_contents_are_not_misclassified_as_downloadable_resources() -> None:
    from uit_mcp.course_models import parse_course, parse_course_contents

    course = parse_course(COURSES[0])
    normalized = parse_course_contents(course, [{"id": 8, "section": 0, "modules": [
        {"id": 9, "name": "Directory marker", "modname": "folder", "contents": [
            {"type": "directory", "filename": "nested/", "filepath": "/", "filesize": 0},
            {"type": "url", "filename": "link.txt", "fileurl": "https://example.invalid/link"},
        ]},
    ]}])
    assert normalized.sections[0].modules[0].resources == ()


def test_resource_url_and_token_are_not_retained_or_redacted_by_accident() -> None:
    from uit_mcp.course_models import parse_course, parse_course_contents

    course = parse_course(COURSES[0])
    normalized = parse_course_contents(course, CONTENTS)
    serialized = normalized.model_dump_json()
    assert "fileurl" not in serialized
    assert "wstoken" not in serialized
    assert "token=private" not in serialized
    assert "https://" not in serialized
    assert "private-user" not in serialized


def test_visibility_flags_are_optional_and_missing_fields_default_cleanly() -> None:
    from uit_mcp.course_models import parse_course, parse_course_contents

    course = parse_course({"id": 3, "fullname": "Minimal", "shortname": "MIN"})
    normalized = parse_course_contents(course, [{"id": 30, "section": 0, "modules": [
        {"id": 40, "name": "Empty", "modname": "folder"},
    ]}])
    assert course.start_date is None
    assert course.end_date is None
    assert course.summary is None
    assert normalized.sections[0].visible is None
    assert normalized.sections[0].modules[0].instance_id is None
    assert normalized.sections[0].modules[0].visible is None
    assert normalized.sections[0].modules[0].resources == ()
    assert "hidden" not in course.model_dump()


@pytest.mark.asyncio
async def test_discovery_service_uses_real_transport_with_mocked_moodle_responses() -> None:
    from urllib.parse import parse_qs

    from uit_mcp.auth_providers import TokenAuthProvider
    from uit_mcp.moodle_client import MoodleRestClient

    requests: list[httpx.Request] = []
    responses = [
        [COURSES[0]],
        CONTENTS,
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, request=request, json=responses[len(requests) - 1])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with MoodleRestClient(
        "https://courses.example.test", TokenAuthProvider("synthetic-test-token"), client=http
    ) as client:
        result = await CourseDiscoveryService(client).get_course_contents(101)

    assert result.id == 101
    assert len(requests) == 2
    assert all(request.method == "POST" for request in requests)
    assert all(request.url.path == "/webservice/rest/server.php" for request in requests)
    fields = [parse_qs(request.content.decode()) for request in requests]
    assert fields[0]["wsfunction"] == ["core_enrol_get_users_courses"]
    assert fields[0]["userid"] == ["0"]
    assert fields[0]["returnusercount"] == ["0"]
    assert fields[1]["wsfunction"] == ["core_course_get_contents"]
    assert fields[1]["courseid"] == ["101"]
    assert "options" not in fields[1]
    assert all(request.url.query == b"" for request in requests)
