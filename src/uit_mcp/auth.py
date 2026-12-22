"""Minimal headed Playwright login utility; the user completes UIT SSO/MFA manually."""

from __future__ import annotations

import argparse
import getpass
import os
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


def save_interactive_auth_state(settings: Settings, *, save_credentials: bool = False,
                                credential_store: KeyringCredentialStore | None = None) -> Path:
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
        os.replace(temporary, settings.auth_state_path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        settings.auth_state_path.chmod(0o600)
    except OSError:
        pass
    return settings.auth_state_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Authenticate to UIT Courses; credential storage is opt-in.")
    parser.add_argument("--auth-state", type=Path, default=None)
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
    try:
        path = save_interactive_auth_state(settings, save_credentials=args.save_credentials, credential_store=store)
    except CredentialStoreUnavailableError as error:
        print(f"Saved credential enrollment failed: {error}")
        return 1
    print(f"Saved authentication state to {path}. This file is sensitive and is git-ignored.")
    if args.save_credentials:
        print("Credential reauthentication is enabled in the local OS keyring.")
    return 0
