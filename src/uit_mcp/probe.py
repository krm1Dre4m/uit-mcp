"""Read-only diagnostic client for public and authenticated Moodle surfaces."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from .config import Settings


@dataclass(frozen=True)
class ProbeResult:
    name: str
    ok: bool
    status_code: int | None
    detail: str


def _load_state_cookies(settings: Settings) -> list[dict[str, Any]]:
    """Load only browser cookies needed for the session; never expose their values."""
    try:
        state = json.loads(settings.auth_state_path.read_text(encoding="utf-8"))
        cookies = state.get("cookies", [])
        if not isinstance(cookies, list):
            return []
        return [cookie for cookie in cookies if isinstance(cookie, dict) and isinstance(cookie.get("name"), str) and isinstance(cookie.get("value"), str)]
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []


class LMSProbe:
    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        self.settings = settings
        if client is None:
            self.client = httpx.Client(
                base_url=settings.base_url,
                timeout=settings.timeout_seconds,
                follow_redirects=True,
                headers={"User-Agent": "uit-mcp-feasibility-probe/0.1"},
            )
            host = urlparse(settings.base_url).hostname or ""
            for cookie in _load_state_cookies(settings):
                raw_domain = str(cookie.get("domain", host))
                cookie_host = raw_domain.lstrip(".")
                if raw_domain == host or host.endswith("." + cookie_host):
                    self.client.cookies.set(
                        cookie["name"], cookie["value"],
                        domain=cookie_host, path=str(cookie.get("path", "/")),
                    )
            self._owns_client = True
        else:
            self.client = client
            self._owns_client = False

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> "LMSProbe":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _looks_unauthenticated(response: httpx.Response) -> bool:
        return "/login/" in str(response.url) or "notloggedin" in response.text

    def reachability(self) -> ProbeResult:
        try:
            response = self.client.get("/login/index.php")
            return ProbeResult("reachability", response.is_success, response.status_code, response.url.path)
        except httpx.HTTPError as exc:
            return ProbeResult("reachability", False, None, type(exc).__name__)

    def authentication_status(self) -> ProbeResult:
        try:
            response = self.client.get("/my/")
            authenticated = not self._looks_unauthenticated(response) and response.is_success
            return ProbeResult("authentication", authenticated, response.status_code, "authenticated" if authenticated else "not authenticated")
        except httpx.HTTPError as exc:
            return ProbeResult("authentication", False, None, type(exc).__name__)

    def api_capabilities(self) -> ProbeResult:
        try:
            response = self.client.get("/webservice/rest/server.php", params={"wsfunction": "core_webservice_get_site_info", "moodlewsrestformat": "json"})
            if response.status_code != 200:
                return ProbeResult("webservice", False, response.status_code, "unexpected HTTP status")
            payload: Any = response.json()
            if isinstance(payload, dict) and payload.get("errorcode") == "invalidtoken":
                return ProbeResult("webservice", True, response.status_code, "REST endpoint present; token required")
            if isinstance(payload, dict) and payload.get("errorcode"):
                return ProbeResult("webservice", True, response.status_code, "REST endpoint responded with a Moodle error")
            return ProbeResult("webservice", isinstance(payload, dict), response.status_code, "REST endpoint responded")
        except (httpx.HTTPError, ValueError) as exc:
            return ProbeResult("webservice", False, None, type(exc).__name__)

    def enrolled_courses(self) -> ProbeResult:
        try:
            response = self.client.get("/my/courses.php")
            if self._looks_unauthenticated(response):
                return ProbeResult("enrolled_courses", False, response.status_code, "authentication required")
            if not response.is_success:
                return ProbeResult("enrolled_courses", False, response.status_code, "unexpected HTTP status")
            course_ids = set(re.findall(r"/course/view\.php\?id=(\d+)", response.text))
            return ProbeResult("enrolled_courses", True, response.status_code, f"authenticated course page reachable; {len(course_ids)} course link(s) detected")
        except httpx.HTTPError as exc:
            return ProbeResult("enrolled_courses", False, None, type(exc).__name__)


def run_probe(settings: Settings) -> list[ProbeResult]:
    with LMSProbe(settings) as probe:
        return [probe.reachability(), probe.authentication_status(), probe.api_capabilities(), probe.enrolled_courses()]


def main() -> None:
    """Run checks without printing LMS content, cookies, headers, or academic details."""
    import json

    from .config import redact_text

    for result in run_probe(Settings.from_env()):
        print(json.dumps({
            "name": result.name,
            "ok": result.ok,
            "status_code": result.status_code,
            "detail": redact_text(result.detail),
        }, ensure_ascii=False))
