"""Asynchronous read-only client for Moodle's documented REST web-service protocol."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
import math

from .auth_providers import AuthProvider
from .config import Settings
from .errors import (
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

# These are Moodle core read operations, not a promise that a particular site enables them.
DEFAULT_READ_ONLY_FUNCTIONS = frozenset({
    "core_webservice_get_site_info",
    "core_enrol_get_users_courses",
    "core_course_get_contents",
    "mod_assign_get_assignments",
    "core_calendar_get_action_events_by_course",
    "mod_forum_get_forums_by_courses",
    "mod_forum_get_forum_discussions",
    "gradereport_user_get_grade_items",
})
_RESERVED_FIELDS = frozenset({"wstoken", "wsfunction", "moodlewsrestformat"})


def _flatten_form(data: Mapping[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Encode nested Moodle parameters as PHP-style bracketed form fields."""
    flattened: list[tuple[str, str]] = []
    for key, value in data.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, Mapping):
            flattened.extend(_flatten_form(value, name))
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            for index, item in enumerate(value):
                child = f"{name}[{index}]"
                if isinstance(item, Mapping):
                    flattened.extend(_flatten_form(item, child))
                else:
                    flattened.append((child, _form_scalar(item)))
        else:
            flattened.append((name, _form_scalar(value)))
    return flattened


def _form_scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise TypeError("Moodle form values must be scalar, mapping, or sequence values")


class ReadOnlyPolicy:
    """Allow only explicitly registered Moodle read functions."""

    def __init__(self, allowed_functions: frozenset[str] = DEFAULT_READ_ONLY_FUNCTIONS) -> None:
        requested = frozenset(allowed_functions)
        if not requested.issubset(DEFAULT_READ_ONLY_FUNCTIONS):
            raise ValueError("Read-only policy may only narrow the built-in read-function allowlist")
        self._allowed = requested

    def check(self, function: str) -> None:
        if function not in self._allowed:
            raise ReadOnlyViolation("Moodle function is not registered as read-only")


class MoodleRestClient:
    """Transport-only async Moodle REST client; exposes no MCP tool surface."""

    def __init__(
        self,
        base_url: str,
        auth: AuthProvider,
        *,
        timeout_seconds: float = 20.0,
        policy: ReadOnlyPolicy | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("base_url must be an absolute HTTPS URL without embedded credentials")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or timeout_seconds > 120:
            raise ValueError("timeout_seconds must be finite, greater than 0, and at most 120")
        self.base_url = base_url.rstrip("/")
        self.endpoint = f"{self.base_url}/webservice/rest/server.php"
        self.auth = auth
        self.policy = policy or ReadOnlyPolicy()
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=False)
        self._owns_client = client is None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        auth: AuthProvider,
        *,
        policy: ReadOnlyPolicy | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> "MoodleRestClient":
        return cls(settings.base_url, auth, timeout_seconds=settings.timeout_seconds, policy=policy, client=client)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "MoodleRestClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def call(self, function: str, params: Mapping[str, Any] | None = None) -> Any:
        """Call an allowlisted read function, sending token and parameters in POST form data."""
        if not isinstance(function, str) or not function.strip():
            raise ValueError("function must be a non-empty Moodle function name")
        function = function.strip()
        self.policy.check(function)
        call_params = params or {}
        if not isinstance(call_params, Mapping):
            raise TypeError("params must be a mapping")
        collision = _RESERVED_FIELDS.intersection(map(str, call_params.keys()))
        if collision:
            raise ValueError("Moodle request parameters may not override protocol fields")

        form: dict[str, str] = {}
        try:
            self.auth.apply(form)
        except Exception:
            raise AuthenticationError("Authentication provider could not supply credentials") from None
        if not form:
            raise AuthenticationError("Authentication provider supplied no credentials")
        if "wsfunction" in form or "moodlewsrestformat" in form or set(form).difference({"wstoken"}):
            raise AuthenticationError("Authentication provider supplied conflicting protocol fields")
        form["wsfunction"] = function
        form["moodlewsrestformat"] = "json"
        form_data = list(form.items()) + _flatten_form(call_params)

        try:
            encoded_form = urlencode(form_data).encode("utf-8")
            response = await self._client.post(
                self.endpoint,
                content=encoded_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.TimeoutException:
            raise RequestTimeoutError("Moodle request timed out") from None
        except httpx.RequestError:
            raise NetworkError("Could not connect to the Moodle service") from None

        if response.status_code in {301, 302, 303, 307, 308}:
            raise ResponseFormatError("Moodle REST endpoint unexpectedly redirected the request")
        try:
            payload: Any = response.json()
        except (ValueError, UnicodeDecodeError):
            if response.is_error:
                raise HTTPStatusError(response.status_code) from None
            raise ResponseFormatError("Moodle returned a non-JSON response") from None

        if response.is_error:
            raise HTTPStatusError(response.status_code)
        if isinstance(payload, dict) and ("exception" in payload or "errorcode" in payload):
            self._raise_moodle_error(payload)
        # Moodle function return schemas vary; keep all valid JSON values generic here.
        return payload

    @staticmethod
    def _raise_moodle_error(payload: Mapping[str, Any]) -> None:
        code_value = payload.get("errorcode")
        if isinstance(code_value, str) and code_value.isascii() and code_value.replace("_", "").replace("-", "").replace(".", "").isalnum() and len(code_value) <= 80:
            code = code_value
        else:
            code = "unknownmoodleerror"
        normalized = code.casefold()
        if normalized in {"invalidtoken", "invalidtokenuser", "invaliduserauth"}:
            raise TokenRejectedError(code)
        if normalized in {"wsfunctionnotavailable", "functionnotavailable", "servicenotavailable"}:
            raise FunctionUnavailableError(code, "Moodle web-service function is unavailable")
        if normalized in {"accessexception", "nopermissions", "requireloginerror"}:
            raise PermissionDeniedError(code, "Moodle denied access to this function")
        # Do not propagate Moodle's free-text message: it can contain private data.
        raise MoodleAPIError(code, "Moodle reported an API error")
