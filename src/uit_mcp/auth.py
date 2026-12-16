"""Minimal headed Playwright login utility; the user completes UIT SSO/MFA manually."""

from __future__ import annotations

import argparse
import os
import uuid
from pathlib import Path

from playwright.sync_api import sync_playwright

from .config import Settings


def save_interactive_auth_state(settings: Settings) -> Path:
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
                page.goto(f"{settings.base_url}/login/index.php", wait_until="domcontentloaded")
                print("Complete UIT SSO and any MFA in the browser window.")
                input("After completing UIT SSO/MFA, press Enter here to verify the session... ")
                page.goto(f"{settings.base_url}/my/", wait_until="domcontentloaded")
                if "/login/" in page.url or "notloggedin" in (page.locator("body").get_attribute("class") or ""):
                    raise RuntimeError("Authentication was not confirmed; no session state was saved.")
                context.storage_state(path=str(temporary))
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Interactively authenticate to UIT Courses without entering credentials in the terminal or LLM chat.")
    parser.add_argument("--auth-state", type=Path, default=None)
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.auth_state is not None:
        settings = settings.model_copy(update={"auth_state_path": args.auth_state})
    path = save_interactive_auth_state(settings)
    print(f"Saved authentication state to {path}. This file is sensitive and is git-ignored.")
