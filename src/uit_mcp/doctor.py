"""Non-interactive installation diagnostics with secret-free output."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .config import Settings


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail}


def _registered_codex(project_root: Path) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            ["codex", "mcp", "get", "uit-courses", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False, "codex CLI is unavailable; run setup again"
    if result.returncode != 0:
        return False, "uit-courses is not registered; run setup again"
    try:
        transport = json.loads(result.stdout).get("transport", {})
    except ValueError:
        return False, "registration is unreadable; run setup again"
    args = transport.get("args") or []
    if "--directory" not in args or str(project_root) not in args:
        return False, "registration does not use this repository's absolute path; run setup again"
    return True, "registered with resolved absolute paths"


def run_doctor(
    settings: Settings | None = None,
    *,
    project_root: Path | None = None,
    require_authentication: bool = True,
    require_codex: bool = True,
) -> list[dict[str, Any]]:
    settings = settings or Settings.from_env()
    project_root = (project_root or Path(__file__).resolve().parents[2]).resolve()
    checks: list[dict[str, Any]] = []
    checks.append(_check("python", sys.version_info >= (3, 12), sys.version.split()[0]))
    try:
        checks.append(_check("uit-mcp", True, importlib.metadata.version("uit-mcp") if _installed() else __version__))
    except importlib.metadata.PackageNotFoundError:
        checks.append(_check("uit-mcp", True, __version__))
    checks.append(_check("project", (project_root / "uv.lock").is_file(), str(project_root)))
    checks.append(_check("data-directory", _writable(settings.storage_root.parent), str(settings.storage_root.parent)))
    if settings.auth_state_path.is_file():
        auth_detail = "present; run uit-mcp-login to verify or refresh"
    elif require_authentication:
        auth_detail = "missing; run uit-mcp-login"
    else:
        auth_detail = "missing; allowed for this check; run uit-mcp-login before using Moodle"
    checks.append(_check("authentication-state", settings.auth_state_path.is_file() or not require_authentication, auth_detail))
    if settings.auth_state_path.is_file():
        mode = settings.auth_state_path.stat().st_mode & 0o777
        checks.append(_check("authentication-permissions", mode & 0o077 == 0, oct(mode)))
    checks.append(_check("playwright", _playwright_ready(), "Chromium executable available"))
    ok, detail = _registered_codex(project_root)
    if not ok and not require_codex:
        checks.append(_check("codex-registration", True, "skipped (not required when using another AI app)"))
    else:
        checks.append(_check("codex-registration", ok, detail))
    return checks


def _installed() -> bool:
    try:
        importlib.metadata.version("uit-mcp")
        return True
    except importlib.metadata.PackageNotFoundError:
        return False


def _writable(path: Path) -> bool:
    """Check writability without creating the directory being diagnosed."""
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    if not candidate.is_dir():
        return False
    return os.access(candidate, os.W_OK)


def _playwright_ready() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            return Path(playwright.chromium.executable_path).is_file()
    except Exception:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify uit-mcp configuration without printing secrets.")
    parser.add_argument("--skip-login", action="store_true", help="Allow a missing authentication state")
    parser.add_argument("--skip-codex", action="store_true", help="Allow a missing Codex CLI registration (for other AI apps)")
    args = parser.parse_args()
    checks = run_doctor(require_authentication=not args.skip_login, require_codex=not args.skip_codex)
    for item in checks:
        print(json.dumps({"name": item["name"], "ok": item["ok"], "detail": item["detail"]}, ensure_ascii=False))
    return 0 if all(item["ok"] for item in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
