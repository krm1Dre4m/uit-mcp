from __future__ import annotations

from types import SimpleNamespace

import pytest

from uit_mcp.config import Settings
from uit_mcp.credential_reauth import CredentialReauthService
from uit_mcp.credential_store import SavedCredentials


class FakeLocator:
    def __init__(self, page, kind):
        self.page = page
        self.kind = kind
        self.first = self

    async def count(self):
        return self.page.counts.get(self.kind, 0)

    async def fill(self, value):
        self.page.fills.append((self.kind, value))

    async def click(self):
        self.page.clicks += 1
        self.page.url = self.page.after_submit_url

    async def is_visible(self):
        return self.page.counts.get(self.kind, 0) > 0

    async def inner_text(self, timeout=None):
        return self.page.body_text

    async def get_attribute(self, name):
        return self.page.form_action if self.kind == "form" and name == "action" else None


class FakePage:
    def __init__(self, url, *, counts=None, after_submit_url="https://courses.uit.edu.vn/my/"):
        self.url = url
        self.after_submit_url = after_submit_url
        self.counts = counts or {"username": 1, "password": 1, "submit": 1, "logout": 1, "form": 1}
        self.fills = []
        self.clicks = 0
        self.body_text = ""
        self.form_action = ""

    def locator(self, selector):
        if selector == "form":
            kind = "form"
        elif "username" in selector or "username" == selector:
            kind = "username"
        elif "password" in selector:
            kind = "password"
        elif "submit" in selector or "button" in selector:
            kind = "submit"
        elif "logout" in selector:
            kind = "logout"
        elif "captcha" in selector:
            kind = "captcha"
        elif "otp" in selector or "totp" in selector:
            kind = "mfa"
        else:
            kind = "unknown"
        return FakeLocator(self, kind)

    async def title(self):
        return "Dashboard"

    async def text_content(self, selector):
        return self.body_text


class Store:
    def __init__(self, credentials=None):
        self.credentials = credentials
        self.loads = 0

    def load(self):
        self.loads += 1
        return self.credentials


def credentials(origins=("https://courses.uit.edu.vn",)):
    return SavedCredentials("24520001", "fake-secret", origins)


def service(store):
    return CredentialReauthService(store, Settings(base_url="https://courses.uit.edu.vn", backend_mode="browser"))


@pytest.mark.asyncio
async def test_reauthenticates_on_confirmed_moodle_origin_and_verifies_dashboard():
    store = Store(credentials())
    page = FakePage("https://courses.uit.edu.vn/login/index.php")

    result = await service(store).reauthenticate(page)

    assert result is True
    assert store.loads == 1
    assert page.fills == [("username", "24520001"), ("password", "fake-secret")]
    assert page.clicks == 1


@pytest.mark.asyncio
async def test_reauthenticates_on_confirmed_external_sso_origin():
    store = Store(credentials(("https://courses.uit.edu.vn", "https://sso.uit.edu.vn")))
    page = FakePage("https://sso.uit.edu.vn/login")

    assert await service(store).reauthenticate(page) is True
    assert page.clicks == 1


@pytest.mark.asyncio
async def test_does_not_fill_form_that_posts_to_unconfirmed_origin():
    page = FakePage("https://courses.uit.edu.vn/login/index.php")
    page.form_action = "https://collector.example.test/submit"
    assert await service(Store(credentials())).reauthenticate(page) is False
    assert page.fills == []
    assert page.clicks == 0


@pytest.mark.parametrize("url", ["https://unknown.example/login", "http://courses.uit.edu.vn/login"])
@pytest.mark.asyncio
async def test_does_not_fill_unconfirmed_or_http_origin(url):
    page = FakePage(url)
    assert await service(Store(credentials())).reauthenticate(page) is False
    assert page.fills == []
    assert page.clicks == 0


@pytest.mark.parametrize("counts,body", [({"username": 0, "password": 0, "submit": 0}, ""), ({"username": 1, "password": 1, "submit": 1, "captcha": 1}, ""), ({"username": 1, "password": 1, "submit": 1, "mfa": 1}, ""), ({"username": 1, "password": 1, "submit": 1}, "Two-factor authentication")])
@pytest.mark.asyncio
async def test_stops_for_unknown_form_captcha_or_mfa(counts, body):
    page = FakePage("https://courses.uit.edu.vn/login/index.php", counts=counts)
    page.body_text = body
    assert await service(Store(credentials())).reauthenticate(page) is False
    assert page.fills == []
    assert page.clicks == 0


@pytest.mark.asyncio
async def test_missing_keyring_entry_returns_false_without_exposing_secret():
    page = FakePage("https://courses.uit.edu.vn/login/index.php")
    assert await service(Store()).reauthenticate(page) is False
    assert page.fills == []


@pytest.mark.asyncio
async def test_unverified_post_login_does_not_succeed_or_expose_credentials():
    page = FakePage("https://courses.uit.edu.vn/login/index.php", after_submit_url="https://courses.uit.edu.vn/login/index.php?error=fake-secret", counts={"username": 1, "password": 1, "submit": 1, "logout": 0})
    result = await service(Store(credentials())).reauthenticate(page)
    assert result is False
    assert "fake-secret" not in repr(result)
