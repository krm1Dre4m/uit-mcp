"""Configuration and safe handling of local authentication state."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator


class Settings(BaseModel):
    """Validated runtime configuration; never contains credentials or tokens."""

    base_url: str = Field(default="https://courses.uit.edu.vn")
    backend_mode: Literal["rest", "browser"] = "rest"
    auth_state_path: Path = Field(default_factory=lambda: Settings._user_data_root() / "auth-state.json")
    storage_root: Path = Field(default_factory=lambda: Settings._user_data_root() / "storage")
    timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    headless: bool = True
    submission_enabled: bool = True
    submission_root: Path | None = Field(default_factory=lambda: Settings._user_data_root() / "submit")
    quiz_enabled: bool = True

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("base_url must be an absolute HTTPS URL without embedded credentials")
        return value.rstrip("/")

    @field_validator("auth_state_path")
    @classmethod
    def validate_auth_state_path(cls, value: Path) -> Path:
        if value.name in {"", ".", ".."}:
            raise ValueError("auth_state_path must name a file")
        return value

    @staticmethod
    def _user_data_root() -> Path:
        override = os.getenv("UIT_MCP_DATA_DIR")
        if override:
            return Path(override)
        if sys.platform == "win32":
            return Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "uit-mcp"
        return Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "uit-mcp"

    @classmethod
    def from_env(cls) -> "Settings":
        try:
            timeout = float(os.getenv("UIT_MCP_TIMEOUT_SECONDS", "20"))
        except ValueError as exc:
            raise ValueError("UIT_MCP_TIMEOUT_SECONDS must be numeric") from None
        return cls(
            base_url=os.getenv("UIT_MCP_BASE_URL", "https://courses.uit.edu.vn"),
            backend_mode=os.getenv("UIT_MCP_BACKEND", "rest"),
            auth_state_path=Path(os.getenv("UIT_MCP_AUTH_STATE", str(cls._user_data_root() / "auth-state.json"))),
            storage_root=Path(os.getenv("UIT_MCP_STORAGE_ROOT", str(cls._user_data_root() / "storage"))),
            timeout_seconds=timeout,
            headless=os.getenv("UIT_MCP_HEADLESS", "true"),
            submission_enabled=os.getenv("UIT_MCP_ENABLE_SUBMISSIONS", "true").casefold() == "true",
            submission_root=Path(os.getenv("UIT_MCP_SUBMISSION_ROOT") or str(cls._user_data_root() / "submit")),
            quiz_enabled=os.getenv("UIT_MCP_ENABLE_QUIZ_WRITES", "true").casefold() == "true",
        )

    def ensure_auth_state_parent(self) -> Path:
        parent = self.auth_state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        return parent


def redact_text(value: str) -> str:
    """Remove common secret-bearing fields before text is logged or displayed."""
    patterns = (
        r"(?i)\b(password|passwd|access_token|refresh_token|token|authorization|cookie|session)\s*[:=]\s*(?:bearer\s+)?[^\s,;]+",
    )
    result = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer <redacted>", value)
    for pattern in patterns:
        result = re.sub(pattern, lambda match: match.group(1) + "=<redacted>", result)
    return result
