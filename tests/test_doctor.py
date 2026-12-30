from __future__ import annotations

import json
from pathlib import Path

from uit_mcp import doctor
from uit_mcp.config import Settings


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        base_url="https://courses.example.test",
        backend_mode="browser",
        storage_root=tmp_path / "storage",
        auth_state_path=tmp_path / "auth-state.json",
    )


def test_doctor_checks_are_secret_free(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_registered_codex", lambda root: (True, "registered"))
    monkeypatch.setattr(doctor, "_playwright_ready", lambda: True)
    state = tmp_path / "auth-state.json"
    state.write_text('{"cookies": [{"value": "SECRET"}]}', encoding="utf-8")
    state.chmod(0o600)
    checks = doctor.run_doctor(_settings(tmp_path), project_root=Path(__file__).parents[1])
    names = {item["name"] for item in checks}
    assert {"python", "authentication-state", "authentication-permissions", "codex-registration"} <= names
    assert "SECRET" not in json.dumps(checks)


def test_doctor_rejects_world_readable_auth_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_registered_codex", lambda root: (True, "registered"))
    monkeypatch.setattr(doctor, "_playwright_ready", lambda: True)
    state = tmp_path / "auth-state.json"
    state.write_text("{}", encoding="utf-8")
    state.chmod(0o644)
    checks = doctor.run_doctor(_settings(tmp_path), project_root=Path(__file__).parents[1])
    permissions = next(item for item in checks if item["name"] == "authentication-permissions")
    assert permissions["ok"] is False


def test_doctor_reports_missing_registration(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_registered_codex", lambda root: (False, "missing"))
    monkeypatch.setattr(doctor, "_playwright_ready", lambda: True)
    checks = doctor.run_doctor(_settings(tmp_path), project_root=Path(__file__).parents[1])
    registration = next(item for item in checks if item["name"] == "codex-registration")
    assert registration == {"name": "codex-registration", "ok": False, "detail": "missing"}


def test_doctor_does_not_create_data_or_auth_files(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_registered_codex", lambda root: (True, "registered"))
    monkeypatch.setattr(doctor, "_playwright_ready", lambda: True)
    settings = _settings(tmp_path)
    checks = doctor.run_doctor(settings, project_root=Path(__file__).parents[1])
    auth = next(item for item in checks if item["name"] == "authentication-state")
    assert auth["ok"] is False
    assert not settings.auth_state_path.exists()
    assert not (tmp_path / "storage").exists()


def test_doctor_can_allow_a_missing_login_for_skip_login_setup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_registered_codex", lambda root: (True, "registered"))
    monkeypatch.setattr(doctor, "_playwright_ready", lambda: True)
    checks = doctor.run_doctor(
        _settings(tmp_path), project_root=Path(__file__).parents[1], require_authentication=False
    )
    auth = next(item for item in checks if item["name"] == "authentication-state")
    assert auth["ok"] is True
    assert "run uit-mcp-login" in auth["detail"]


def test_doctor_can_skip_codex_check_for_other_mcp_clients(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "_registered_codex", lambda root: (False, "codex CLI is unavailable"))
    monkeypatch.setattr(doctor, "_playwright_ready", lambda: True)
    checks = doctor.run_doctor(
        _settings(tmp_path), project_root=Path(__file__).parents[1], require_codex=False
    )
    registration = next(item for item in checks if item["name"] == "codex-registration")
    assert registration["ok"] is True
    assert "skipped" in registration["detail"]
