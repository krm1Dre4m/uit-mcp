"""Minimal headed Playwright login utility; the user completes UIT SSO/MFA manually."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from .config import Settings
from .credential_store import CredentialStoreUnavailableError, KeyringCredentialStore, SavedCredentials


def _origin_from_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if (parsed.scheme.casefold() != "https" or not hostname or parsed.username is not None
            or parsed.password is not None or "*" in hostname):
        return None
    host = hostname.encode("idna").decode("ascii").casefold()
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc += f":{port}"
    return f"https://{netloc}"


def _record_main_frame_origin(page, frame, origins: set[str]) -> None:
    if frame is not getattr(page, "main_frame", None):
        return
    origin = _origin_from_url(getattr(frame, "url", ""))
    if origin is not None:
        origins.add(origin)


def save_credentials_interactively(
    base_url: str,
    observed_origins: Sequence[str],
    store: KeyringCredentialStore,
    *,
    secret_prompt: Callable[[str], str] = getpass.getpass,
    confirm_origin: Callable[[str], bool] | None = None,
) -> None:
    """Collect hidden credentials and explicitly confirm each external origin."""
    base_origin = _origin_from_url(base_url)
    if base_origin is None:
        raise ValueError("UIT login must use HTTPS")
    candidates = []
    for value in observed_origins:
        origin = _origin_from_url(value)
        if origin is not None and origin != base_origin and origin not in candidates:
            candidates.append(origin)
    if confirm_origin is None:
        def confirm_origin(origin: str) -> bool:
            return input(f"Allow stored credentials on {origin}? [y/N] ").strip().casefold() in {"y", "yes"}

    confirmed = [base_origin]
    for origin in candidates:
        if confirm_origin(origin):
            confirmed.append(origin)
    mssv = secret_prompt("MSSV: ")
    password = secret_prompt("Password: ")
    store.save(SavedCredentials(mssv, password, tuple(confirmed)))


def _sync_page_is_authenticated(page, base_url: str) -> bool:
    try:
        parsed = urlsplit(getattr(page, "url", ""))
        base = urlsplit(base_url)
    except (TypeError, ValueError):
        return False
    if parsed.netloc != base.netloc or "/login/" in parsed.path:
        return False
    try:
        body_locator = page.locator("body")
        try:
            body_class = body_locator.get_attribute("class", timeout=1000) or ""
        except TypeError:
            body_class = body_locator.get_attribute("class") or ""
    except Exception:
        return False
    if "notloggedin" in body_class:
        return False
    try:
        logout = page.locator('a[href*="logout"], a[href*="/login/logout.php"]')
        count = getattr(logout, "count", None)
        if callable(count):
            return bool(count())
    except Exception:
        return False
    return True


def _wait_for_browser_login(
    page,
    base_url: str,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    context=None,
):
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        raw_pages = getattr(context, "pages", None) if context is not None else None
        candidates = list(raw_pages) if isinstance(raw_pages, (list, tuple)) else [page]
        open_pages = [
            candidate for candidate in candidates
            if not (callable(getattr(candidate, "is_closed", None)) and candidate.is_closed())
        ]
        if not open_pages:
            raise RuntimeError("Browser login window was closed before authentication completed.")
        for candidate in open_pages:
            if _sync_page_is_authenticated(candidate, base_url):
                return candidate
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Timed out waiting for Moodle login to complete.")
        wait_seconds = min(max(0.0, poll_interval_seconds), remaining)
        active = open_pages[0]
        wait_for_timeout = getattr(active, "wait_for_timeout", None)
        if callable(wait_for_timeout):
            try:
                wait_for_timeout(max(50, int(wait_seconds * 1000)))
            except Exception:
                pass
        else:
            time.sleep(wait_seconds)


def save_interactive_auth_state(settings: Settings, *, save_credentials: bool = False,
                                credential_store: KeyringCredentialStore | None = None,
                                wait_for_login: bool = False,
                                wait_timeout_seconds: float = 300.0,
                                poll_interval_seconds: float = 0.5) -> Path:
    settings.ensure_auth_state_parent()
    temporary = settings.auth_state_path.with_name(
        f".{settings.auth_state_path.name}.{uuid.uuid4().hex}.tmp"
    )
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                context = browser.new_context()
                page = context.new_page()
                observed_origins: set[str] = set()
                if save_credentials:
                    base_origin = _origin_from_url(settings.base_url)
                    if base_origin is not None:
                        observed_origins.add(base_origin)
                    page.on("framenavigated", lambda frame: _record_main_frame_origin(page, frame, observed_origins))
                page.goto(f"{settings.base_url}/login/index.php", wait_until="domcontentloaded")
                if wait_for_login:
                    print("Complete UIT SSO and any MFA in the browser window. Waiting for login to finish...", flush=True)
                    page = _wait_for_browser_login(
                        page,
                        settings.base_url,
                        timeout_seconds=wait_timeout_seconds,
                        poll_interval_seconds=poll_interval_seconds,
                        context=context,
                    )
                    print("Moodle login detected. Saving authentication state...", flush=True)
                else:
                    print("Complete UIT SSO and any MFA in the browser window.")
                    input("After completing UIT SSO/MFA, press Enter here to verify the session... ")
                page.goto(f"{settings.base_url}/my/", wait_until="domcontentloaded")
                if "/login/" in page.url or "notloggedin" in (page.locator("body").get_attribute("class") or ""):
                    raise RuntimeError("Authentication was not confirmed; no session state was saved.")
                context.storage_state(path=str(temporary))
                if save_credentials:
                    save_credentials_interactively(
                        settings.base_url, tuple(observed_origins), credential_store or KeyringCredentialStore())
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
        os.chmod(temporary, 0o600)
        os.replace(temporary, settings.auth_state_path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    return settings.auth_state_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Authenticate to UIT Courses; credential storage is opt-in.")
    parser.add_argument("--auth-state", type=Path, default=None)
    parser.add_argument(
        "--wait",
        action="store_true",
        help="Wait automatically for Moodle login in the browser window without prompting for Enter; also enabled automatically when stdin is not a TTY",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Timeout in seconds when waiting for browser login",
    )
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--save-credentials", action="store_true", help="After interactive login, opt in to local OS-keyring credential storage")
    actions.add_argument("--disable-saved-credentials", action="store_true", help="Delete stored reauthentication credentials")
    actions.add_argument("--credential-status", action="store_true", help="Report whether saved reauthentication is enabled")
    args = parser.parse_args(argv)
    store = KeyringCredentialStore()
    if args.credential_status:
        try:
            state = "enabled" if store.enabled() else "disabled"
        except CredentialStoreUnavailableError:
            state = "unavailable"
        print(f"Saved credential reauthentication: {state}")
        return 0
    if args.disable_saved_credentials:
        try:
            store.delete()
        except CredentialStoreUnavailableError as error:
            print(f"Saved credential reauthentication could not be disabled: {error}")
            return 1
        print("Saved credential reauthentication disabled")
        return 0
    settings = Settings.from_env()
    if args.auth_state is not None:
        settings = settings.model_copy(update={"auth_state_path": args.auth_state})
    is_tty = bool(getattr(sys.stdin, "isatty", lambda: False)())
    if args.save_credentials and not is_tty:
        print("Saved credential enrollment requires an interactive terminal (TTY).")
        return 1
    wait_for_login = args.wait or not is_tty
    try:
        path = save_interactive_auth_state(
            settings,
            save_credentials=args.save_credentials,
            credential_store=store,
            wait_for_login=wait_for_login,
            wait_timeout_seconds=args.timeout,
        )
    except CredentialStoreUnavailableError as error:
        print(f"Saved credential enrollment failed: {error}")
        return 1
    print(f"Saved authentication state to {path}. This file is sensitive and is git-ignored.")
    if args.save_credentials:
        print("Credential reauthentication is enabled in the local OS keyring.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
