"""Bounded, fail-closed login recovery using explicitly enrolled credentials."""

from __future__ import annotations

from urllib.parse import urljoin, urlsplit

from playwright.async_api import Page

from .config import Settings
from .credential_store import KeyringCredentialStore


_CHALLENGE_MARKERS = (
    "captcha", "recaptcha", "two-factor", "two factor", "multi-factor",
    "verification code", "authenticator", "one-time password", "otp",
)
_USERNAME_SELECTOR = 'input[name="username"], input#username, input[autocomplete="username"]'
_PASSWORD_SELECTOR = 'input[type="password"]'
_SUBMIT_SELECTOR = 'button[type="submit"], input[type="submit"]'


class CredentialReauthService:
    """Attempt one recognized login and accept it only after dashboard verification."""

    def __init__(self, store: KeyringCredentialStore, settings: Settings) -> None:
        self.store = store
        self.settings = settings

    @staticmethod
    def _origin(url: str) -> str | None:
        try:
            parsed = urlsplit(url)
            if parsed.scheme.casefold() != "https" or not parsed.hostname:
                return None
            host = parsed.hostname.encode("idna").decode("ascii").casefold()
            netloc = f"[{host}]" if ":" in host else host
            if parsed.port is not None:
                netloc += f":{parsed.port}"
            return f"https://{netloc}"
        except (ValueError, UnicodeError):
            return None

    async def _challenge_present(self, page: Page) -> bool:
        try:
            body = await page.locator("body").inner_text(timeout=1500)
        except Exception:
            body = ""
        folded = body.casefold()
        if any(marker in folded for marker in _CHALLENGE_MARKERS):
            return True
        for selector in ('iframe[src*="captcha" i]', '[data-sitekey]', 'input[name*="otp" i]', 'input[autocomplete="one-time-code"]'):
            try:
                if await page.locator(selector).count():
                    return True
            except Exception:
                return True
        return False

    async def reauthenticate(self, page: Page) -> bool:
        """Return true only when a single approved login reaches Moodle's authenticated dashboard."""
        try:
            credentials = self.store.load()
            if credentials is None:
                return False
            origin = self._origin(page.url)
            if origin is None or origin not in credentials.confirmed_origins:
                return False
            if await self._challenge_present(page):
                return False
            username = page.locator(_USERNAME_SELECTOR)
            password = page.locator(_PASSWORD_SELECTOR)
            submit = page.locator(_SUBMIT_SELECTOR)
            if await username.count() != 1 or await password.count() != 1 or await submit.count() != 1:
                return False
            forms = page.locator("form")
            if await forms.count() != 1:
                return False
            action = await forms.first.get_attribute("action")
            target_origin = self._origin(urljoin(page.url, action or page.url))
            if target_origin is None or target_origin not in credentials.confirmed_origins:
                return False
            for control in (username, password, submit):
                if not await control.is_visible():
                    return False
            await username.fill(credentials.mssv)
            await password.fill(credentials.password)
            await submit.click()
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                # Some SSO forms submit via an in-page navigation; final state verification decides.
                pass
            parsed = urlsplit(page.url)
            base = urlsplit(self.settings.base_url)
            if parsed.scheme != "https" or parsed.netloc.casefold() != base.netloc.casefold() or parsed.path.rstrip("/") != "/my":
                return False
            if await self._challenge_present(page):
                return False
            logout = page.locator('a[href*="logout"], a[href*="/login/logout.php"]')
            return await logout.count() > 0
        except Exception:
            return False
