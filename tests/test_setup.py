from __future__ import annotations

import json
import os
import stat
import sys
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


def _python_command(body: str) -> list[str]:
    return [sys.executable, "-c", body]


def test_streamed_subprocess_prints_output_and_retains_it(capsys: pytest.CaptureFixture[str]) -> None:
    result = setup._run(
        _python_command("import sys\nprint('downloading 50%')\nprint('temporary failure', file=sys.stderr)"),
        stream_output=True,
    )
    output = capsys.readouterr()
    assert result.returncode == 0
    assert "downloading 50%" in output.out
    assert "temporary failure" in output.out
    assert "downloading 50%" in result.stdout
    assert "temporary failure" in result.stdout


def test_streaming_uses_the_terminal_directly_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        setup,
        "_run_with_pipe",
        lambda *_args, **kwargs: calls.append(kwargs["capture"]) or setup.CommandResult(0, "", ""),
    )
    setup._run(_python_command("print('unused')"), stream_output=True)
    assert calls == [False]


def test_failed_streamed_subprocess_keeps_error_output(capsys: pytest.CaptureFixture[str]) -> None:
    result = setup._run(
        _python_command("import sys\nprint('downloading chromium')\nprint('download failed', file=sys.stderr)\nraise SystemExit(3)"),
        stream_output=True,
    )
    output = capsys.readouterr()
    assert result.returncode == 3
    assert "downloading chromium" in result.stdout
    assert "download failed" in result.stdout
    assert "download failed" in output.out


def _fake_setup_entry(monkeypatch: pytest.MonkeyPatch, observed: list[bool]) -> None:
    uv = Path("/fake/uv")
    codex = Path("/fake/codex")
    monkeypatch.setattr(setup, "install_uv", lambda **_: uv)
    monkeypatch.setattr(setup, "find_codex", lambda: codex)
    monkeypatch.setattr(setup, "sync_environment", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(setup, "install_playwright", lambda **_kwargs: None)
    monkeypatch.setattr(setup, "login_if_needed", lambda *, assume_yes, dry_run=False, save_credentials=False: observed.append(save_credentials) or "connected")
    monkeypatch.setattr(setup, "verify_installation", lambda **_kwargs: None)


def test_setup_credentials_remain_opt_in_even_with_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[bool] = []
    _fake_setup_entry(monkeypatch, observed)

    assert setup.main(["--yes", "--dry-run", "--no-codex"]) == 0

    assert observed == [False]


def test_setup_explicit_credential_flag_enables_login_enrollment(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[bool] = []
    _fake_setup_entry(monkeypatch, observed)

    assert setup.main(["--save-credentials", "--dry-run", "--no-codex"]) == 0

    assert observed == [True]


def test_interactive_setup_offers_credential_saving_and_forwards_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[bool] = []
    prompts: list[str] = []
    _fake_setup_entry(monkeypatch, observed)
    monkeypatch.setattr(setup, "ask_yes_no", lambda question, **_kwargs: prompts.append(question) or True)

    assert setup.main(["--dry-run", "--no-codex"]) == 0

    assert len(prompts) == 1 and "local OS keyring" in prompts[0]
    assert observed == [True]


def test_yes_setup_does_not_prompt_or_enable_credential_saving(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[bool] = []
    prompts: list[str] = []
    _fake_setup_entry(monkeypatch, observed)
    monkeypatch.setattr(setup, "ask_yes_no", lambda question, **_kwargs: prompts.append(question) or True)

    assert setup.main(["--yes", "--dry-run", "--no-codex"]) == 0

    assert prompts == []
    assert observed == [False]


def test_setup_rejects_save_credentials_with_skip_login(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[bool] = []
    _fake_setup_entry(monkeypatch, observed)

    with pytest.raises(SystemExit) as caught:
        setup.main(["--save-credentials", "--skip-login", "--dry-run", "--no-codex"])
    assert caught.value.code == 2
    assert observed == []


def test_explicit_save_credentials_runs_login_flag_even_when_session_is_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(setup, "auth_status", lambda: {"state": "connected"})
    monkeypatch.setattr(setup, "_project_environment", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(setup, "_run", lambda args, **_kwargs: calls.append(args) or setup.CommandResult(0, "", ""))
    monkeypatch.setattr(setup, "venv_script", lambda name: Path("/fake/bin") / name)

    assert setup.login_if_needed(assume_yes=False, save_credentials=True) == "connected"

    assert calls == [[Path("/fake/bin/uit-mcp-login"), "--save-credentials"]]


def test_install_playwright_status_and_retry_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    uv = _fake_executable(tmp_path / "bin" / "uv", "#!/bin/sh\necho 'download stalled'\nexit 2\n")
    monkeypatch.setattr(setup, "_project_environment", lambda _uv, *, offline=False: {})
    with pytest.raises(setup.SetupError) as caught:
        setup.install_playwright(uv=uv, assume_yes=False)
    message = str(caught.value)
    output = capsys.readouterr().out
    assert "download stalled" in output
    assert setup._format_command([uv, "run", "--directory", setup.PROJECT_ROOT, "--no-sync", "playwright", "install", "chromium"]) in message
    assert "exit code 2" in message


def test_interrupt_terminates_a_silent_child_process(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    marker = tmp_path / "interrupt-probe.pid"
    child = _python_command(
        "import os, signal, time\n"
        "print(os.getpid(), flush=True)\n"
        "signal.signal(signal.SIGTERM, lambda *_: None)\n"
        "time.sleep(30)\n"
    )

    def interrupt_after_start(_process, lines, _reader, _collected) -> None:
        line = lines.get(timeout=5)
        while line is None:
            line = lines.get(timeout=5)
        marker.write_text(line.strip(), encoding="utf-8")
        raise KeyboardInterrupt

    monkeypatch.setattr(setup, "_forward_stream", interrupt_after_start)
    monkeypatch.setattr(setup, "TERMINATE_TIMEOUT_SECONDS", 1.0)
    with pytest.raises(KeyboardInterrupt):
        setup._run(child, stream_output=True)
    assert marker.is_file()
    pid = int(marker.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert "Interrupt received; stopping the running download" in capsys.readouterr().err


def test_windows_cleanup_uses_taskkill(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    class RunningProcess:
        pid = 9876

        def poll(self) -> None:
            return None

    monkeypatch.setattr(setup.os, "name", "nt")
    monkeypatch.setattr(setup.subprocess, "run", lambda command, **_kwargs: calls.append(command))
    setup._terminate_process_tree(RunningProcess())
    assert calls == [["taskkill", "/PID", "9876", "/T", "/F"]]


def test_install_playwright_reports_completion_only_after_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    uv = _fake_executable(tmp_path / "bin" / "uv", "#!/bin/sh\necho 'downloading chromium'\nexit 0\n")
    monkeypatch.setattr(setup, "_project_environment", lambda _uv, *, offline=False: {})
    monkeypatch.setattr(setup, "_launch_probe", lambda *_args, **_kwargs: setup.CommandResult(0, "Chromium 1", ""))
    setup.install_playwright(uv=uv, assume_yes=False)
    output = capsys.readouterr().out
    assert output.index("Installing Playwright Chromium") < output.index("downloading chromium")
    assert output.index("downloading chromium") < output.index("download completed")


def test_main_returns_130_on_interrupt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(setup, "install_uv", lambda **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt))
    assert setup.main(["--yes"]) == 130
    assert "rerun setup to repair or resume" in capsys.readouterr().err


def test_windows_retry_command_embeds_quoted_absolute_command() -> None:
    retry = setup._format_command(
        [r"C:\Users\Student Name\.local\bin\uv.exe", "run", "--directory", r"C:\UIT Course Files\uit-mcp", "--no-sync", "playwright", "install", "chromium"],
        windows=True,
    )
    assert retry == (
        r'& "C:\Users\Student Name\.local\bin\uv.exe" run --directory '
        r'"C:\UIT Course Files\uit-mcp" --no-sync playwright install chromium'
    )


def test_mcp_client_config_snippet_contains_valid_json_and_resolved_paths(tmp_path: Path) -> None:
    uv = tmp_path / "uv"
    snippet = setup.mcp_client_config_snippet(uv)
    parsed = json.loads(snippet)
    entry = parsed["mcpServers"]["uit-courses"]
    assert entry["command"] == str(uv.resolve())
    assert entry["args"] == [
        "run",
        "--directory",
        str(setup.PROJECT_ROOT.resolve()),
        "--no-sync",
        "uit-mcp-server",
    ]
    assert entry["env"] == {"UIT_MCP_BACKEND": "browser"}


def test_setup_completes_without_codex_and_prints_beginner_guide(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    uv = tmp_path / "uv"
    calls: list[list[object]] = []
    monkeypatch.setattr(setup, "find_codex", lambda: None)
    monkeypatch.setattr(setup, "install_uv", lambda **_: uv)
    monkeypatch.setattr(setup, "sync_environment", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(setup, "install_playwright", lambda **_kwargs: None)
    monkeypatch.setattr(setup, "verify_venv", lambda: tmp_path / "python")
    monkeypatch.setattr(setup, "_project_environment", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        setup,
        "_run",
        lambda args, **_kwargs: calls.append(list(args)) or setup.CommandResult(0, "", ""),
    )

    assert setup.main(["--yes", "--skip-login"]) == 0

    out = capsys.readouterr().out
    assert any("--skip-codex" in call for call in calls)
    assert '"mcpServers"' in out
    assert '"uit-courses"' in out
    assert "Open your AI app" in out
    assert "restart" in out.casefold()


def test_setup_declining_codex_falls_back_to_manual_guide_without_failing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    uv = tmp_path / "uv"
    guidance_called: list[bool] = []
    monkeypatch.setattr(setup, "find_codex", lambda: Path("/fake/codex"))
    monkeypatch.setattr(setup, "install_uv", lambda **_: uv)
    monkeypatch.setattr(setup, "sync_environment", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(setup, "install_playwright", lambda **_kwargs: None)
    monkeypatch.setattr(setup, "verify_venv", lambda: tmp_path / "python")
    monkeypatch.setattr(setup, "_project_environment", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(setup, "ask_yes_no", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(setup, "ensure_project_guidance", lambda **_kwargs: guidance_called.append(True))
    monkeypatch.setattr(setup, "_run", lambda *_args, **_kwargs: setup.CommandResult(0, "", ""))

    assert setup.main(["--skip-login"]) == 0

    out = capsys.readouterr().out
    assert guidance_called == []
    assert '"mcpServers"' in out
    assert '"uit-courses"' in out
