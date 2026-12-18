from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from uit_mcp import setup


def _fake_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_find_uv_discovers_user_install_when_path_is_minimal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    uv = _fake_executable(home / ".local" / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert setup.find_uv() == uv.resolve()


def test_find_codex_discovers_user_install_when_path_is_minimal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    codex = _fake_executable(home / ".local" / "bin" / "codex", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert setup.find_codex() == codex.resolve()


def test_uv_install_requires_consent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    with pytest.raises(setup.SetupError, match="not installed"):
        setup.install_uv(assume_yes=False)


def test_install_uv_reuses_an_installed_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    uv = _fake_executable(home / ".local" / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert setup.install_uv(assume_yes=False) == uv.resolve()


def test_register_codex_replaces_only_the_managed_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = tmp_path / "codex home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "test"\n\n[mcp_servers.unrelated]\ncommand = "keep"\n', encoding="utf-8"
    )
    log = tmp_path / "calls.jsonl"
    codex = _fake_executable(tmp_path / "bin" / "codex", f"""#!/usr/bin/env python3
import json, sys
with open({str(log)!r}, 'a') as handle:
    handle.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1:3] == ['mcp', 'get']:
    if '--json' in sys.argv and {json.dumps(str(codex_home / 'config.toml'))!r}:
        print(json.dumps({{'transport': {{'command': 'old', 'args': []}}}}))
        sys.exit(0)
sys.exit(0)
""")
    uv = _fake_executable(tmp_path / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    setup.register_codex(uv=uv, codex=codex, assume_yes=True)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    add = next(call for call in calls if call[:2] == ["mcp", "add"])
    assert add[2] == "uit-courses"
    assert "--env" in add and "UIT_MCP_BACKEND=browser" in add
    assert str(setup.PROJECT_ROOT.resolve()) in add


def test_register_codex_puts_command_after_separator(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    codex = _fake_executable(tmp_path / "bin" / "codex", f"""#!/bin/sh
if [ "$1" = mcp ] && [ "$2" = get ]; then exit 1; fi
printf '%s\\n' "$*" >> {str(calls)!r}
""")
    uv = _fake_executable(tmp_path / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    setup.register_codex(uv=uv, codex=codex, assume_yes=True)
    call = calls.read_text().strip()
    assert " -- " in call
    assert call.split(" -- ", 1)[1].startswith(str(uv.resolve()))


def test_register_codex_is_idempotent(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    uv = _fake_executable(tmp_path / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    payload = json.dumps({"transport": {
        "command": str(uv.resolve()),
        "args": ["run", "--directory", str(setup.PROJECT_ROOT.resolve()), "--no-sync", "uit-mcp-server"],
        "env": {"UIT_MCP_BACKEND": "browser"},
    }})
    codex = _fake_executable(tmp_path / "bin" / "codex", f"""#!/bin/sh
printf '%s\\n' "$*" >> {str(calls)!r}
if [ "$1" = mcp ] && [ "$2" = get ]; then
  printf '%s\\n' {payload!r}
fi
""")
    setup.register_codex(uv=uv, codex=codex, assume_yes=True)
    assert "mcp add" not in calls.read_text()


def test_sync_environment_uses_lock_and_project_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo with spaces"
    root.mkdir()
    (root / "uv.lock").write_text("", encoding="utf-8")
    (root / ".python-version").write_text("3.13\n", encoding="utf-8")
    calls = tmp_path / "calls"
    uv = _fake_executable(tmp_path / "bin" / "uv", f"""#!/usr/bin/env python3
import os, sys
with open({str(calls)!r}, 'a') as handle:
    handle.write(' '.join(sys.argv[1:]) + '\\n')
    handle.write(os.environ.get('UV_PROJECT_ENVIRONMENT', '') + '\\n')
""")
    monkeypatch.setattr(setup, "PROJECT_ROOT", root)
    monkeypatch.setattr(setup, "verify_venv", lambda: root / ".venv/bin/python")
    setup.sync_environment(uv)
    text = calls.read_text()
    assert "sync --frozen --directory" in text
    assert str(root / ".venv") in text


def test_interrupted_registration_reports_actionable_error(tmp_path: Path) -> None:
    codex = _fake_executable(tmp_path / "bin" / "codex", "#!/bin/sh\necho 'network interrupted' >&2\nexit 1\n")
    uv = _fake_executable(tmp_path / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    with pytest.raises(setup.SetupError, match="network interrupted"):
        setup.register_codex(uv=uv, codex=codex, assume_yes=True)


def test_project_guidance_is_installed_without_overwriting_existing_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    agents = codex_home / "AGENTS.md"
    agents.write_text("# Existing user rules\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(setup, "ask_yes_no", lambda *args, **kwargs: True)
    setup.ensure_project_guidance(assume_yes=True)
    text = agents.read_text(encoding="utf-8")
    assert text.startswith("# Existing user rules")
    assert str(setup.PROJECT_ROOT / "AGENTS.md") in text
    setup.ensure_project_guidance(assume_yes=True)
    assert text.count("uit-mcp: begin agent guidance") == 1


def test_read_only_codex_home_does_not_abort_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    codex_home = tmp_path / "read-only-codex"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(setup, "ask_yes_no", lambda *args, **kwargs: True)
    monkeypatch.setattr(Path, "write_text", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("read-only")))
    setup.ensure_project_guidance(assume_yes=True)
    output = capsys.readouterr().out
    assert "Warning: could not update" in output
    assert str(setup.PROJECT_ROOT / "AGENTS.md") in output


def test_dry_run_marks_installation_verified_without_changes() -> None:
    setup.verify_installation(uv=Path("uv"), codex=Path("codex"), dry_run=True)


def test_sandbox_denial_is_distinguished_from_missing_libraries() -> None:
    denial = "FATAL:content/browser/sandbox_host_linux.cc:41 Check failed: shutdown: Operation not permitted"
    assert setup._sandbox_denied(denial) is True
    assert setup._missing_browser_libraries(denial) is False
    assert setup._missing_browser_libraries("error while loading shared libraries: libgbm.so.1") is True
