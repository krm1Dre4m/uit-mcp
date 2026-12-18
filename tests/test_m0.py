from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from uit_mcp.config import Settings, redact_text
from uit_mcp.probe import LMSProbe


def response(status_code: int, url: str, text: str, json_data: object | None = None) -> httpx.Response:
    request = httpx.Request("GET", url)
    return httpx.Response(status_code, request=request, json=json_data) if json_data is not None else httpx.Response(status_code, request=request, text=text)


def test_settings_accept_https_and_reject_http() -> None:
    assert Settings(base_url="https://example.test").base_url == "https://example.test"
    assert Settings().headless is True
    assert Settings(headless=False).headless is False
    with pytest.raises(ValueError):
        Settings(base_url="http://example.test")


def test_headless_setting_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UIT_MCP_HEADLESS", "false")
    assert Settings.from_env().headless is False


def test_auth_state_parent_is_created(tmp_path: Path) -> None:
    settings = Settings(auth_state_path=tmp_path / "nested" / "state.json")
    assert settings.ensure_auth_state_parent() == tmp_path / "nested"
    assert (tmp_path / "nested").is_dir()


def test_redaction_removes_secret_values() -> None:
    value = "password=secret token=abc authorization=Bearer xyz cookie=session-cookie"
    redacted = redact_text(value)
    assert "secret" not in redacted
    assert "abc" not in redacted
    assert "xyz" not in redacted
    assert "session-cookie" not in redacted
    assert "<redacted>" in redacted


def test_authentication_failure_is_safe() -> None:
    transport = httpx.MockTransport(lambda request: response(200, str(request.url), "<body class='notloggedin'>login</body>"))
    client = httpx.Client(transport=transport, base_url="https://example.test")
    with LMSProbe(Settings(base_url="https://example.test"), client) as probe:
        result = probe.authentication_status()
    assert result.ok is False
    assert result.detail == "not authenticated"


def test_rest_invalid_token_is_capability_signal() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response(200, str(request.url), "", {"errorcode": "invalidtoken", "message": "redacted"})

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://example.test")
    with LMSProbe(Settings(base_url="https://example.test"), client) as probe:
        result = probe.api_capabilities()
    assert result.ok is True
    assert result.detail == "REST endpoint present; token required"


def test_unexpected_server_response_is_safe() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: response(200, str(request.url), "not-json")),
        base_url="https://example.test",
    )
    with LMSProbe(Settings(base_url="https://example.test"), client) as probe:
        result = probe.api_capabilities()
    assert result.ok is False
    assert result.status_code is None
    assert "JSONDecodeError" in result.detail or result.detail == "JSONDecodeError"


def test_enrolled_courses_does_not_claim_success_when_redirected() -> None:
    transport = httpx.MockTransport(lambda request: response(200, "https://example.test/login/index.php", "notloggedin"))
    client = httpx.Client(transport=transport, base_url="https://example.test")
    with LMSProbe(Settings(base_url="https://example.test"), client) as probe:
        result = probe.enrolled_courses()
    assert result.ok is False
    assert result.detail == "authentication required"


def test_probe_never_serializes_response_body() -> None:
    secret = "password=do-not-leak"
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: response(200, str(request.url), secret)),
        base_url="https://example.test",
    )
    with LMSProbe(Settings(base_url="https://example.test"), client) as probe:
        result = probe.authentication_status()
    assert secret not in json.dumps(result.__dict__)



def test_auth_state_cookie_is_applied_only_to_site_domain(tmp_path: Path) -> None:
    from uit_mcp.probe import _load_state_cookies

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"cookies": [
        {"name": "MoodleSession", "value": "secret-cookie", "domain": "courses.uit.edu.vn", "path": "/"},
        {"name": "Other", "value": "foreign-cookie", "domain": "attacker.test", "path": "/"},
    ]}), encoding="utf-8")
    settings = Settings(auth_state_path=state_path)
    cookies = _load_state_cookies(settings)
    assert len(cookies) == 2
    assert "secret-cookie" not in repr(settings)


def test_course_probe_counts_only_course_links_and_not_names() -> None:
    html = '<a href="/course/view.php?id=22">Private course title</a><a href="/course/view.php?id=24">Other</a>'
    client = httpx.Client(transport=httpx.MockTransport(lambda request: response(200, str(request.url), html)), base_url="https://example.test")
    with LMSProbe(Settings(base_url="https://example.test"), client) as probe:
        result = probe.enrolled_courses()
    assert result.ok is True
    assert "2 course link(s)" in result.detail
    assert "Private" not in result.detail


def test_base_url_rejects_embedded_credentials() -> None:
    with pytest.raises(ValueError):
        Settings(base_url="https://student:password@example.test")


def test_default_settings_use_absolute_user_data_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("UIT_MCP_DATA_DIR", str(tmp_path))
    settings = Settings()
    assert settings.auth_state_path == tmp_path / "auth-state.json"
    assert settings.storage_root == tmp_path / "storage"
    assert settings.auth_state_path.is_absolute()
    assert settings.storage_root.is_absolute()
