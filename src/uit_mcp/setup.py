"""Cross-platform installation, repair, and verification helpers.

The shell and PowerShell installers are deliberately thin: they bootstrap uv,
then hand off to this module so both platforms behave the same way.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence


SERVER_NAME = "uit-courses"
UV_INSTALL_URL = "https://astral.sh/uv/install.sh"
CODEX_INSTALL_URL = "https://github.com/openai/codex"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TERMINATE_TIMEOUT_SECONDS = 10.0


class SetupError(RuntimeError):
    """A user-actionable setup failure."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


def _run(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    dry_run: bool = False,
    stream_output: bool = False,
) -> CommandResult:
    """Run a command, optionally forwarding live output to the user's terminal.

    Captured output is suitable for machine-readable probes. Interactive tools
    such as Playwright must use ``stream_output`` so downloads cannot appear to
    hang with their progress trapped in a pipe.
    """
    if dry_run:
        return CommandResult(0, "", "")
    if stream_output:
        return _run_streaming(command, cwd=cwd, env=env)
    try:
        process = subprocess.run(
            [str(part) for part in command],
            cwd=str(cwd or PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError:
        return CommandResult(127, "", f"command not found: {command[0]}")
    return CommandResult(process.returncode, process.stdout.strip(), process.stderr.strip())


def _run_streaming(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> CommandResult:
    """Stream combined output while keeping the full transcript for errors."""
    # In a real terminal, attach Playwright directly to it so native progress
    # rendering and console behavior are unchanged. Redirected or captured
    # sessions still get live forwarded output so logs never go silent.
    capture = not (sys.stdout is not None and sys.stdout.isatty())
    return _run_with_pipe(command, cwd=cwd, env=env, capture=capture)


def _run_with_pipe(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool,
) -> CommandResult:
    kwargs: dict[str, object] = {
        "cwd": str(cwd or PROJECT_ROOT),
        "env": env,
        "stdout": subprocess.PIPE if capture else None,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "creationflags": NO_WINDOW if os.name == "nt" and capture else 0,
    }
    if not capture:
        # When stdout is already a terminal, forwarding it directly preserves
        # Playwright's native progress bar and avoids pipe buffering on Windows.
        kwargs.pop("stdout")
        kwargs.pop("stderr")
    if os.name != "nt":
        # A separate group lets Ctrl+C reach setup first so it can clean up the
        # whole child tree, including the browser downloader started by uv.
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen([str(part) for part in command], **kwargs)
    except FileNotFoundError:
        return CommandResult(127, "", f"command not found: {command[0]}")
    except OSError as error:
        return CommandResult(1, "", f"could not start {command[0]}: {error}")

    if not capture:
        try:
            returncode = process.wait()
        except KeyboardInterrupt:
            print("\nInterrupt received; stopping the running download...", file=sys.stderr)
            _terminate_process_tree(process)
            _wait_or_kill(process)
            raise
        return CommandResult(returncode, "", "")

    lines: queue.Queue[str | None] = queue.Queue()

    def read_output() -> None:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    reader = threading.Thread(target=read_output, name="uit-mcp-setup-output", daemon=True)
    reader.start()
    collected: list[str] = []
    try:
        _forward_stream(process, lines, reader, collected)
        returncode = process.wait()
    except KeyboardInterrupt:
        print("\nInterrupt received; stopping the running download...", file=sys.stderr)
        _terminate_process_tree(process)
        _wait_or_kill(process)
        raise
    else:
        reader.join(timeout=2)
    return CommandResult(returncode, "".join(collected).strip(), "")


def _wait_or_kill(process: subprocess.Popen[str]) -> None:
    try:
        process.wait(timeout=TERMINATE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _kill_process_tree(process)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _forward_stream(
    process: subprocess.Popen[str],
    lines: queue.Queue[str | None],
    reader: threading.Thread,
    collected: list[str],
) -> None:
    while True:
        try:
            line = lines.get(timeout=0.2)
        except queue.Empty:
            if process.poll() is not None and not reader.is_alive():
                return
            continue
        if line is None:
            # Drain anything queued ahead of the sentinel before leaving.
            while not lines.empty():
                remaining = lines.get_nowait()
                if remaining is not None:
                    collected.append(remaining)
                    _echo(remaining)
            return
        collected.append(line)
        _echo(line)


def _echo(line: str) -> None:
    print(line, end="", flush=True)


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        _taskkill(process.pid)
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        process.terminate()


def _kill_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        _taskkill(process.pid)
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        process.kill()


def _taskkill(pid: int) -> None:
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            creationflags=NO_WINDOW,
        )
    except OSError:
        pass


def _format_command(command: Sequence[str], *, windows: bool | None = None) -> str:
    """Format an exact, copy-pasteable command for the current platform."""
    if windows is None:
        windows = os.name == "nt"
    if windows:
        executable, *arguments = (str(part) for part in command)
        return "& " + " ".join([
            subprocess.list2cmdline([executable]),
            *(subprocess.list2cmdline([argument]) for argument in arguments),
        ])
    return " ".join(shlex.quote(str(part)) for part in command)


def _which(name: str, env: dict[str, str] | None = None) -> str | None:
    if env is not None:
        return shutil.which(name, path=env.get("PATH"))
    return shutil.which(name)


def _suffix() -> str:
    return ".exe" if os.name == "nt" else ""


def _is_windows() -> bool:
    return os.name == "nt"


def _user_bin_dirs(home: Path) -> list[Path]:
    if _is_windows():
        return [home / ".local" / "bin", home / ".cargo" / "bin"]
    return [home / ".local" / "bin", home / ".cargo" / "bin", home / "bin"]


def find_uv(env: dict[str, str] | None = None) -> Path | None:
    """Find uv through PATH and its documented per-user install locations."""
    env = env or os.environ.copy()
    found = _which("uv", env)
    if found:
        return Path(found).resolve()
    home = Path(env.get("USERPROFILE") or env.get("HOME") or Path.home())
    candidates = [base / f"uv{_suffix()}" for base in _user_bin_dirs(home)]
    for path in candidates:
        if path.is_file():
            return path.resolve()
    return None


def find_codex(env: dict[str, str] | None = None) -> Path | None:
    env = env or os.environ.copy()
    found = _which("codex", env)
    if found:
        return Path(found).resolve()
    home = Path(env.get("USERPROFILE") or env.get("HOME") or Path.home())
    for base in _user_bin_dirs(home):
        candidate = base / f"codex{_suffix()}"
        if candidate.is_file():
            return candidate.resolve()
    return None


def ask_yes_no(question: str, *, assume_yes: bool = False, input_fn: Callable[[str], str] = input) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        return False
    try:
        answer = input_fn(f"{question} [y/N] ").strip().casefold()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer in {"y", "yes"}


def install_uv(*, assume_yes: bool, dry_run: bool = False) -> Path:
    """Install uv after explicit consent and return the resolved executable."""
    existing = find_uv()
    if existing is not None:
        return existing
    print("uv is required to provision the project's locked Python environment.")
    if not ask_yes_no("Install uv now using the official installer?", assume_yes=assume_yes):
        raise SetupError(
            "uv is not installed. Install it from https://docs.astral.sh/uv/getting-started/installation/ "
            "and rerun this setup."
        )
    if dry_run:
        return Path("<uv-not-installed>")
    if _is_windows():
        command = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
            "irm https://astral.sh/uv/install.ps1 | iex",
        ]
    else:
        command = ["sh", "-c", f"curl -LsSf {UV_INSTALL_URL} | sh"]
    result = _run(command, cwd=Path.home())
    if result.returncode != 0:
        detail = result.stderr or result.stdout or "installer returned no detail"
        raise SetupError(f"uv installation failed: {detail}")
    installed = find_uv()
    if installed is None:
        raise SetupError(
            "uv was installed but is not on PATH. Add ~/.local/bin (Linux) or "
            "%USERPROFILE%\\.local\\bin (Windows) to PATH, then rerun setup."
        )
    return installed


def _project_environment(uv: Path, *, offline: bool = False) -> dict[str, str]:
    env = os.environ.copy()
    env["UV_PROJECT_ENVIRONMENT"] = str(PROJECT_ROOT / ".venv")
    env["UV_PYTHON_DOWNLOADS"] = "automatic"
    dirs = [str(uv.parent), str(PROJECT_ROOT / ".venv" / ("Scripts" if _is_windows() else "bin"))]
    existing = env.get("PATH", "")
    env["PATH"] = os.pathsep.join([*dict.fromkeys(dirs), existing]) if existing else os.pathsep.join(dirs)
    if offline:
        env["UV_OFFLINE"] = "1"
    return env


def sync_environment(uv: Path, *, dry_run: bool = False) -> None:
    """Provision Python and install locked runtime dependencies."""
    if not (PROJECT_ROOT / "uv.lock").is_file():
        raise SetupError(f"uv.lock is missing from {PROJECT_ROOT}")
    if not (PROJECT_ROOT / ".python-version").is_file():
        raise SetupError(f".python-version is missing from {PROJECT_ROOT}")
    command = [uv, "sync", "--frozen", "--directory", PROJECT_ROOT]
    result = _run(command, env=_project_environment(uv), dry_run=dry_run)
    if result.returncode != 0:
        detail = result.stderr or result.stdout or "uv sync failed"
        raise SetupError(f"Could not provision Python from .python-version and uv.lock:\n{detail}")
    if not dry_run:
        verify_venv()


def verify_venv() -> Path:
    python = venv_python()
    if not python.is_file():
        raise SetupError(f"The virtual environment is incomplete: {python} is missing. Rerun setup.")
    result = _run([python, "-c", "import httpx, mcp, playwright, pydantic, pypdf"])
    if result.returncode != 0:
        detail = result.stderr or result.stdout
        raise SetupError(f"Runtime dependencies are incomplete. Rerun setup.\n{detail}")
    return python


def auth_status() -> dict[str, object]:
    """Return the safe authentication state without printing cookies or tokens."""
    result = _run(
        [venv_python(), "-c",
         "import asyncio, json\n"
         "from uit_mcp.browser_deadlines import BrowserDeadlineService\n"
         "from uit_mcp.config import Settings\n"
         "async def main():\n"
         "    service = BrowserDeadlineService(Settings.from_env())\n"
         "    try:\n"
         "        print(json.dumps(await service.authentication_state()))\n"
         "    finally:\n"
         "        await service.aclose()\n"
         "asyncio.run(main())"],
        env=_project_environment(find_uv() or Path("uv")),
    )
    if result.returncode != 0:
        return {"state": "connection_failed", "authenticated": False}
    try:
        return json.loads(result.stdout.splitlines()[-1])
    except (ValueError, IndexError):
        return {"state": "connection_failed", "authenticated": False}


def venv_python() -> Path:
    return PROJECT_ROOT / ".venv" / ("Scripts/python.exe" if _is_windows() else "bin/python")


def venv_script(name: str) -> Path:
    return PROJECT_ROOT / ".venv" / ("Scripts" if _is_windows() else "bin") / f"{name}{_suffix()}"


def install_playwright(*, uv: Path, assume_yes: bool, dry_run: bool = False) -> None:
    env = _project_environment(uv)
    command = [uv, "run", "--directory", PROJECT_ROOT, "--no-sync", "playwright", "install", "chromium"]
    if dry_run:
        print("Would install Playwright Chromium; skipping the browser download.")
        return
    print("Installing Playwright Chromium.", flush=True)
    print("This download can take several minutes on a slow connection; progress appears below.", flush=True)
    result = _run(
        command,
        env=env,
        dry_run=dry_run,
        stream_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr or result.stdout
        if detail:
            detail = f"\n{detail}\n"
        else:
            detail = "\nThe Playwright error is shown above.\n"
        retry = _format_command(command)
        raise SetupError(
            f"Could not install Playwright Chromium (exit code {result.returncode})."
            f"{detail}\nRetry manually:\n  {retry}"
        )
    print("Playwright Chromium download completed; verifying that it can launch.", flush=True)
    probe = _launch_probe(env, dry_run=dry_run)
    if probe.returncode == 0:
        return
    detail = probe.stderr or probe.stdout
    if _sandbox_denied(detail):
        raise SetupError(
            "Playwright Chromium cannot launch inside Codex's sandbox. Run setup from a normal "
            "terminal, or approve running this setup command outside the sandbox. Do not disable "
            f"Codex sandboxing globally.\n{detail}"
        )
    if dry_run or _is_windows() or not _missing_browser_libraries(detail):
        raise SetupError(
            "Playwright Chromium was downloaded but cannot start. "
            f"If the browser cannot start, install its system libraries.\n{detail}"
        )
    missing = missing_linux_libraries() if _is_arch() else []
    if _is_arch() and not missing:
        raise SetupError(
            "Playwright Chromium was downloaded but cannot start, and setup could not identify "
            f"missing system libraries:\n{detail}\n"
            "Install the browser's system libraries, then rerun setup."
        )
    if missing:
        print("Playwright Chromium needs system libraries that are not installed:")
        print("  " + " ".join(missing))
    if _is_arch():
        command = ["sudo", "pacman", "-S", "--needed", *missing]
    else:
        # Playwright's own helper already lives in the project environment and
        # knows the distro-specific commands; requiring a global npx would add
        # an unnecessary Node.js prerequisite to setup.
        command = [venv_script("playwright"), "install-deps", "chromium"]
    print("Suggested command: " + " ".join(command))
    if not ask_yes_no("Install these system dependencies now?", assume_yes=assume_yes):
        raise SetupError(
            "Missing Playwright system libraries. Run the suggested command, then rerun setup."
        )
    if dry_run:
        return
    installed = _run(command, env=env)
    if installed.returncode != 0:
        detail = installed.stderr or installed.stdout
        raise SetupError(f"System dependency installation failed:\n{detail}\nRun the suggested command manually.")
    retry = _launch_probe(env)
    if retry.returncode != 0:
        detail = retry.stderr or retry.stdout
        raise SetupError(
            "System dependencies were installed, but Playwright Chromium still cannot start. "
            f"Restart the terminal and rerun setup.\n{detail}"
        )


def _launch_probe(env: dict[str, str], *, dry_run: bool = False) -> CommandResult:
    return _run(
        [venv_python(), "-c", "from playwright.sync_api import sync_playwright\n"
         "with sync_playwright() as p:\n"
         "    browser = p.chromium.launch(headless=True)\n"
         "    print(browser.version)\n"
         "    browser.close()"],
        env=env,
        dry_run=dry_run,
    )


def _missing_browser_libraries(output: str) -> bool:
    text = output.casefold()
    return any(marker in text for marker in ("error while loading shared libraries", "missing libraries", "libgbm", "libnss"))


def _sandbox_denied(output: str) -> bool:
    text = output.casefold()
    return "sandbox_host_linux" in text or ("operation not permitted" in text and "shutdown" in text)


def _is_arch() -> bool:
    try:
        text = Path("/etc/os-release").read_text(encoding="utf-8").casefold()
    except OSError:
        return False
    return "id=arch" in text or "id_like=arch" in text or "cachyos" in text or "manjaro" in text


ARCH_PACKAGES = [
    "nss", "nspr", "atk", "at-spi2-atk", "at-spi2-core", "libcups", "libdrm", "dbus",
    "libxkbcommon", "libxcomposite", "libxdamage", "libxfixes", "libxrandr", "mesa",
    "pango", "cairo", "alsa-lib", "libx11", "libxcb", "libxext", "libxrender",
    "libxi", "libxtst", "libxshmfence", "gtk3",
]


def missing_linux_libraries() -> list[str]:
    if platform.system() != "Linux":
        return []
    if not _is_arch():
        return []
    missing = []
    for package in ARCH_PACKAGES:
        result = _run(["pacman", "-Q", package])
        if result.returncode != 0:
            missing.append(package)
    return missing


def login_if_needed(*, assume_yes: bool, dry_run: bool = False, save_credentials: bool = False) -> str:
    """Reuse a valid session or open the headed first-login flow."""
    if dry_run:
        return "dry-run"
    env = _project_environment(find_uv() or Path("uv"))
    state = auth_status()
    if state.get("state") == "connected" and not save_credentials:
        print("Existing UIT authentication is valid; leaving it untouched.")
        return "connected"
    if save_credentials:
        print("Opening UIT login to opt in to local keyring credential storage.")
    else:
        print(f"Saved authentication is {state.get('state', 'unavailable')}.")
    if not save_credentials and not ask_yes_no("Open a browser to log in to UIT Moodle now?", assume_yes=assume_yes):
        print("Skipping login. Run 'uit-mcp-login' (Linux) or .venv\\Scripts\\uit-mcp-login.exe (Windows) later.")
        return "skipped"
    login_args = [venv_script("uit-mcp-login")]
    if save_credentials:
        login_args.append("--save-credentials")
    result = _run(login_args, env=env)
    if result.returncode != 0:
        detail = result.stderr or result.stdout
        raise SetupError(f"Interactive UIT login did not complete:\n{detail}")
    state = auth_status()
    if state.get("state") != "connected":
        raise SetupError("UIT login finished, but the saved session could not be verified. Run uit-mcp-login again.")
    return "connected"


def mcp_client_config_snippet(uv: Path) -> str:
    """Return a ready-to-paste MCP stdio config JSON snippet using resolved paths."""
    config = {
        "mcpServers": {
            SERVER_NAME: {
                "command": str(Path(uv).resolve()),
                "args": [
                    "run",
                    "--directory",
                    str(PROJECT_ROOT.resolve()),
                    "--no-sync",
                    "uit-mcp-server",
                ],
                "env": {
                    "UIT_MCP_BACKEND": "browser",
                },
            }
        }
    }
    return json.dumps(config, indent=2, ensure_ascii=False)


def print_manual_client_guide(uv: Path) -> None:
    """Print beginner-friendly one-time connection steps for non-Codex AI apps."""
    print("\nOne quick step left: connect uit-courses to your AI app (you only do this once).")
    print("  1. Open your AI app (Antigravity, ChatGPT Desktop, Claude Code, Cursor, VS Code, Gemini CLI, etc.).")
    print("  2. Open its Settings -> MCP / Tools / Connectors -> open the MCP JSON config file")
    print("     (or choose 'Add custom MCP server').")
    print("  3. Paste the block below (keep any other servers already inside \"mcpServers\"):")
    print()
    print(mcp_client_config_snippet(uv))
    print()
    print("  4. Fully restart your AI app, start a new chat, and ask: \"Which deadlines do I have this week?\"")


def register_codex(*, uv: Path, codex: Path, assume_yes: bool, dry_run: bool = False) -> bool:
    """Replace only the uit-courses MCP entry, preserving every other Codex setting."""
    prompt = (
        f"Connect '{SERVER_NAME}' to Codex CLI automatically? "
        "(Answer No if you use Antigravity, ChatGPT Desktop, Cursor, Claude Code, etc.)"
    )
    if not ask_yes_no(prompt, assume_yes=assume_yes):
        print("Skipping Codex registration. We will print a ready-to-paste config for your AI app instead.")
        return False
    if dry_run:
        return True
    current = _run([codex, "mcp", "get", SERVER_NAME, "--json"])
    if current.returncode == 0:
        try:
            existing = json.loads(current.stdout)
            transport = existing.get("transport", {})
        except ValueError:
            transport = {}
        if (
            str(transport.get("command", "")).casefold() == str(Path(uv).resolve()).casefold()
            and transport.get("args") == [
                "run", "--directory", str(PROJECT_ROOT.resolve()), "--no-sync", "uit-mcp-server",
            ]
            and (transport.get("env") or {}).get("UIT_MCP_BACKEND") == "browser"
        ):
            print(f"Codex MCP server '{SERVER_NAME}' is already registered with absolute paths.")
            return True
    added = _run(
        [
            codex, "mcp", "add", SERVER_NAME,
            "--env", "UIT_MCP_BACKEND=browser",
            "--", uv, "run", "--directory", PROJECT_ROOT, "--no-sync", "uit-mcp-server",
        ]
    )
    if added.returncode != 0:
        detail = added.stderr or added.stdout
        raise SetupError(f"Codex MCP registration failed:\n{detail}")
    print(f"Registered '{SERVER_NAME}' with Codex using {uv}.")
    return True


def verify_installation(
    *,
    uv: Path,
    codex: Path | None = None,
    dry_run: bool = False,
    require_authentication: bool = True,
) -> None:
    if dry_run:
        print("Dry run complete; no files were changed.")
        return
    verify_venv()
    doctor_args = ["run", "--directory", PROJECT_ROOT, "--no-sync", "uit-mcp-doctor"]
    if not require_authentication:
        doctor_args.append("--skip-login")
    if codex is None:
        doctor_args.append("--skip-codex")
    probe = _run(
        [uv, *doctor_args],
        env=_project_environment(uv, offline=True),
    )
    if probe.returncode != 0:
        detail = probe.stderr or probe.stdout
        raise SetupError(f"Installation diagnostics failed:\n{detail}")
    if codex is not None:
        registered = _run([codex, "mcp", "get", SERVER_NAME, "--json"])
        if registered.returncode != 0:
            raise SetupError(f"Codex can no longer read the '{SERVER_NAME}' registration.")
        try:
            transport = json.loads(registered.stdout).get("transport", {})
        except ValueError:
            transport = {}
        if transport.get("args") != [
            "run", "--directory", str(PROJECT_ROOT.resolve()), "--no-sync", "uit-mcp-server",
        ]:
            raise SetupError("The Codex registration does not point at this repository. Run setup again.")
        print("\nInstallation is ready.")
        print(f"  Project: {PROJECT_ROOT}")
        print(f"  uv:      {uv}")
        print(f"  Python:  {venv_python()}")
        print(f"  Codex:   {codex} (MCP server '{SERVER_NAME}')")
        print("Start a new Codex session and ask: \"Which deadlines do I have this week?\"")
        print("Using another AI app too? Run setup with --no-codex anytime to print the copy-paste JSON config.")
        return
    print("\nInstallation is ready.")
    print(f"  Project: {PROJECT_ROOT}")
    print(f"  uv:      {uv}")
    print(f"  Python:  {venv_python()}")
    print_manual_client_guide(uv)


def ensure_project_guidance(*, assume_yes: bool = False) -> None:
    """Keep a standard AGENTS.md in the project and offer a user-level pointer."""
    project_agents = PROJECT_ROOT / "AGENTS.md"
    if not project_agents.is_file():
        raise SetupError(f"Expected project guidance at {project_agents}. Re-clone or restore AGENTS.md.")
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    user_agents = codex_home / "AGENTS.md"
    marker = "uit-mcp: begin agent guidance"
    block = (
        f"\n<!-- {marker} -->\n"
        "When the `uit-courses` MCP server is available, follow the project rules in "
        f"`{project_agents}`: read authorized information freely; discover the real course/section "
        "folder and ask when the destination is ambiguous; never overwrite existing files; require "
        "explicit approval for submissions and quiz writes; never reveal authentication state, "
        "cookies, tokens, or credentials.\n"
        f"<!-- uit-mcp: end agent guidance -->\n"
    )
    if not ask_yes_no(f"Add a one-line reference to {project_agents} in {user_agents}?", assume_yes=assume_yes):
        print("Project AGENTS.md is in place; no user-level pointer was added.")
        return
    try:
        codex_home.mkdir(parents=True, exist_ok=True)
        existing = user_agents.read_text(encoding="utf-8") if user_agents.is_file() else ""
        if marker in existing:
            print(f"User-level Codex guidance already references the project rules: {user_agents}")
            return
        temporary = user_agents.with_name(f".{user_agents.name}.uit-mcp.tmp")
        temporary.write_text(existing.rstrip() + "\n" + block, encoding="utf-8")
        os.replace(temporary, user_agents)
        print(f"Added a project-guidance pointer to {user_agents}.")
    except OSError as error:
        # User-level guidance is a convenience. Read-only or managed Codex
        # installations still have the project AGENTS.md and a working server.
        print(f"Warning: could not update {user_agents}: {error}")
        print(f"Project guidance remains available at {project_agents}.")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install, repair, or verify uit-mcp.")
    parser.add_argument("--yes", action="store_true", help="Accept install and registration prompts")
    parser.add_argument("--dry-run", action="store_true", help="Report actions without changing files")
    login_group = parser.add_mutually_exclusive_group()
    login_group.add_argument("--skip-login", action="store_true", help="Do not open the Moodle login window")
    login_group.add_argument("--save-credentials", action="store_true", help="Explicitly opt in to saving credentials in the local OS keyring")
    parser.add_argument("--no-codex", action="store_true", help="Do not register the MCP server with Codex")
    args = parser.parse_args(argv)
    started = time.monotonic()
    try:
        print(f"uit-mcp setup in {PROJECT_ROOT}")
        uv = install_uv(assume_yes=args.yes, dry_run=args.dry_run)
        print(f"Using uv: {uv}")
        codex = find_codex()
        if codex is None and not args.no_codex:
            print(
                "Codex CLI was not found — that's completely fine if you use another AI app "
                "(Antigravity, ChatGPT Desktop, Claude Code, Cursor, VS Code, Gemini CLI, etc.)."
            )
            print("Setup will finish installing everything and print a ready-to-paste config at the end.")
        sync_environment(uv, dry_run=args.dry_run)
        install_playwright(uv=uv, assume_yes=args.yes, dry_run=args.dry_run)
        if args.skip_login:
            print("Skipping Moodle login by request.")
        else:
            save_credentials = args.save_credentials
            if not save_credentials and not args.yes:
                print("Optional: save your credentials in the local OS keyring for automatic re-login after session expiry.")
                save_credentials = ask_yes_no("Save credentials in the local OS keyring?", assume_yes=False)
            login_if_needed(assume_yes=args.yes, dry_run=args.dry_run, save_credentials=save_credentials)
        registered_codex: Path | None = None
        if args.no_codex:
            print("Skipping Codex registration by request.")
        elif codex is not None:
            if register_codex(uv=uv, codex=codex, assume_yes=args.yes, dry_run=args.dry_run):
                ensure_project_guidance(assume_yes=args.yes)
                registered_codex = codex
        verify_installation(uv=uv, codex=registered_codex, dry_run=args.dry_run, require_authentication=not args.skip_login)
    except SetupError as error:
        print(f"\nSetup failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nSetup interrupted; rerun setup to repair or resume the installation.", file=sys.stderr)
        return 130
    print(f"Finished in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
