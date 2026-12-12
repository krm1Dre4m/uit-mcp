from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import parse_qs

import httpx
import pytest

from uit_mcp.auth_providers import TokenAuthProvider
from uit_mcp.moodle_client import MoodleRestClient, ReadOnlyPolicy
from uit_mcp.errors import (
    AuthenticationError,
    FunctionUnavailableError,
    HTTPStatusError,
    MoodleAPIError,
    NetworkError,
    PermissionDeniedError,
    ReadOnlyViolation,
    RequestTimeoutError,
    ResponseFormatError,
    TokenRejectedError,
)


def response(status: int = 200, payload: object | None = None, *, text: str | None = None) -> httpx.Response:
    request = httpx.Request("POST", "https://courses.example.test/webservice/rest/server.php")
    if text is not None:
        return httpx.Response(status, request=request, text=text)
    return httpx.Response(status, request=request, json=payload)


def client_for(handler: Callable[[httpx.Request], httpx.Response]) -> MoodleRestClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return MoodleRestClient(
        "https://courses.example.test",
        TokenAuthProvider("test-token-never-real"),
        client=http,
    )


@pytest.mark.asyncio
async def test_request_uses_documented_moodle_rest_form_protocol() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return response(payload={"userid": 7, "sitename": "Example"})

    async with client_for(handler) as api:
        result = await api.call("core_webservice_get_site_info")

    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == "https://courses.example.test/webservice/rest/server.php"
    assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
    fields = parse_qs(request.content.decode())
    assert fields["wstoken"] == ["test-token-never-real"]
    assert fields["wsfunction"] == ["core_webservice_get_site_info"]
    assert fields["moodlewsrestformat"] == ["json"]
    assert result["userid"] == 7


@pytest.mark.asyncio
async def test_nested_params_use_moodle_bracket_form_encoding() -> None:
    captured: list[httpx.Request] = []

    async with client_for(lambda request: (captured.append(request) or response(payload=[]))) as api:
        await api.call("core_course_get_contents", {"courseid": 9, "options": [{"name": "sections", "value": [1, 2]}]})

    fields = parse_qs(captured[0].content.decode())
    assert fields["courseid"] == ["9"]
    assert fields["options[0][name]"] == ["sections"]
    assert fields["options[0][value][0]"] == ["1"]
    assert fields["options[0][value][1]"] == ["2"]


@pytest.mark.asyncio
async def test_moodle_error_with_http_200_is_classified_and_sanitized() -> None:
    async with client_for(lambda _: response(payload={
        "exception": "moodle_exception",
        "errorcode": "invalidtoken",
        "message": "private echoed content and token=do-not-leak",
    })) as api:
        with pytest.raises(TokenRejectedError) as caught:
            await api.call("core_webservice_get_site_info")
    assert str(caught.value) == "Moodle rejected the web-service token"
    assert "do-not-leak" not in str(caught.value)
    assert caught.value.errorcode == "invalidtoken"
    assert isinstance(caught.value, AuthenticationError)


@pytest.mark.asyncio
async def test_disabled_function_error_is_classified() -> None:
    async with client_for(lambda _: response(payload={"errorcode": "wsfunctionnotavailable", "message": "private"})) as api:
        with pytest.raises(FunctionUnavailableError) as caught:
            await api.call("core_course_get_contents")
    assert str(caught.value) == "Moodle web-service function is unavailable"
    assert caught.value.errorcode == "wsfunctionnotavailable"


@pytest.mark.asyncio
async def test_permission_error_is_classified_without_server_message() -> None:
    async with client_for(lambda _: response(payload={"errorcode": "nopermissions", "message": "private academic details"})) as api:
        with pytest.raises(PermissionDeniedError) as caught:
            await api.call("core_course_get_contents")
    assert str(caught.value) == "Moodle denied access to this function"
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
async def test_generic_moodle_error_does_not_leak_message() -> None:
    async with client_for(lambda _: response(payload={"errorcode": "someerror", "message": "student name: private"})) as api:
        with pytest.raises(MoodleAPIError) as caught:
            await api.call("core_course_get_contents")
    assert str(caught.value) == "Moodle reported an API error"
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
async def test_malicious_error_code_is_not_reflected() -> None:
    async with client_for(lambda _: response(payload={"errorcode": "secret token=leak", "message": "ignored"})) as api:
        with pytest.raises(MoodleAPIError) as caught:
            await api.call("core_course_get_contents")
    assert caught.value.errorcode == "unknownmoodleerror"
    assert "leak" not in str(caught.value)


@pytest.mark.asyncio
async def test_http_error_status_is_reported_without_body() -> None:
    async with client_for(lambda _: response(503, {"message": "secret"})) as api:
        with pytest.raises(HTTPStatusError) as caught:
            await api.call("core_webservice_get_site_info")
    assert caught.value.status_code == 503
    assert str(caught.value) == "Moodle server returned HTTP 503"


@pytest.mark.asyncio
async def test_timeout_is_sanitized() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("token=private")

    async with client_for(handler) as api:
        with pytest.raises(RequestTimeoutError) as caught:
            await api.call("core_webservice_get_site_info")
    assert str(caught.value) == "Moodle request timed out"
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
async def test_network_failure_is_sanitized() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("authorization: private")

    async with client_for(handler) as api:
        with pytest.raises(NetworkError) as caught:
            await api.call("core_webservice_get_site_info")
    assert str(caught.value) == "Could not connect to the Moodle service"
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
async def test_invalid_json_is_reported_without_body() -> None:
    async with client_for(lambda _: response(text="<html>token=secret</html>")) as api:
        with pytest.raises(ResponseFormatError) as caught:
            await api.call("core_webservice_get_site_info")
    assert str(caught.value) == "Moodle returned a non-JSON response"
    assert "secret" not in str(caught.value)


@pytest.mark.asyncio
async def test_valid_json_scalar_is_preserved_by_generic_transport() -> None:
    async with client_for(lambda _: response(payload="valid scalar")) as api:
        result = await api.call("core_webservice_get_site_info")
    assert result == "valid scalar"


@pytest.mark.asyncio
async def test_non_success_json_error_is_classified_as_http_failure() -> None:
    async with client_for(lambda _: response(404, {"errorcode": "unknown", "message": "private"})) as api:
        with pytest.raises(HTTPStatusError) as caught:
            await api.call("core_webservice_get_site_info")
    assert caught.value.status_code == 404


def test_missing_token_is_a_safe_configuration_error() -> None:
    from uit_mcp.errors import MissingConfigurationError

    with pytest.raises(MissingConfigurationError, match="not configured"):
        TokenAuthProvider(None)
    with pytest.raises(MissingConfigurationError):
        TokenAuthProvider("  ")


def test_token_provider_redacts_repr_and_injects_only_on_request() -> None:
    provider = TokenAuthProvider("private-token")
    form: dict[str, str] = {}
    provider.apply(form)
    assert form == {"wstoken": "private-token"}
    assert "private-token" not in repr(provider)
    assert repr(provider) == "TokenAuthProvider(token=<redacted>)"


def test_read_only_policy_rejects_unregistered_function_before_network() -> None:
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("network must not be called")))
    api = MoodleRestClient("https://courses.example.test", TokenAuthProvider("test-token"), client=async_client)

    async def invoke() -> None:
        await api.call("mod_assign_save_submission", {"assignmentid": 1})

    with pytest.raises(ReadOnlyViolation, match="not registered as read-only"):
        import asyncio
        asyncio.run(invoke())
    import asyncio
    asyncio.run(api.aclose())


def test_request_cannot_override_protocol_fields() -> None:
    api = MoodleRestClient("https://courses.example.test", TokenAuthProvider("test-token"))
    with pytest.raises(ValueError, match="may not override protocol fields"):
        import asyncio
        asyncio.run(api.call("core_webservice_get_site_info", {"wstoken": "injected"}))
    import asyncio
    asyncio.run(api.aclose())


def test_missing_configuration_and_invalid_url_fail_closed() -> None:
    from uit_mcp.config import Settings
    from uit_mcp.errors import MissingConfigurationError

    with pytest.raises(MissingConfigurationError):
        TokenAuthProvider.from_env("UIT_MOODLE_TOKEN_TEST_MISSING")
    with pytest.raises(ValueError):
        MoodleRestClient("http://example.test", TokenAuthProvider("test-token"))
    with pytest.raises(ValueError):
        MoodleRestClient("https://user:pass@example.test", TokenAuthProvider("test-token"))
    with pytest.raises(Exception):
        Settings(timeout_seconds=0)


def test_settings_factory_preserves_base_url_and_timeout() -> None:
    from uit_mcp.config import Settings

    api = MoodleRestClient.from_settings(
        Settings(base_url="https://courses.example.test/", timeout_seconds=15),
        TokenAuthProvider("test-token"),
    )
    assert api.endpoint == "https://courses.example.test/webservice/rest/server.php"
    import asyncio
    asyncio.run(api.aclose())


@pytest.mark.asyncio
async def test_read_only_policy_can_be_narrowed_without_network() -> None:
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("network must not be called")))
    api = MoodleRestClient(
        "https://courses.example.test",
        TokenAuthProvider("test-token"),
        policy=ReadOnlyPolicy(frozenset({"core_webservice_get_site_info"})),
        client=async_client,
    )
    with pytest.raises(ReadOnlyViolation):
        await api.call("core_enrol_get_users_courses")
    await async_client.aclose()


def test_auth_provider_exceptions_are_not_reflected() -> None:
    class BadProvider:
        def apply(self, form: dict[str, str]) -> None:
            raise RuntimeError("token=private-value")

    api = MoodleRestClient("https://courses.example.test", BadProvider())
    async def invoke() -> None:
        await api.call("core_webservice_get_site_info")
    import asyncio
    with pytest.raises(Exception) as caught:
        asyncio.run(invoke())
    assert "private-value" not in str(caught.value)
    asyncio.run(api.aclose())


def test_read_only_policy_cannot_be_broadened_to_writes() -> None:
    with pytest.raises(ValueError, match="only narrow"):
        ReadOnlyPolicy(frozenset({"mod_assign_save_submission"}))
