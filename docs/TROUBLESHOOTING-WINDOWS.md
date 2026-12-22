# Windows installation and troubleshooting

The PowerShell installer shares the same Python setup module as Linux. It is covered by automated unit tests using fake executables, but clean Windows 10/11 installation has **not** been verified in this work.

## Clean install

```powershell
git clone https://github.com/krm1Dre4m/uit-mcp.git
Set-Location uit-mcp
.\setup.ps1
codex mcp list
```

If PowerShell blocks local scripts:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\setup.ps1
```

That changes policy only for the current PowerShell process. Do not permanently disable execution policy just to run setup.

## Installation problems

**`uv` is not found**

The installer checks `PATH`, `%USERPROFILE%\.local\bin\uv.exe`, and `%USERPROFILE%\.cargo\bin\uv.exe`. After installation, open a new terminal and confirm:

```powershell
uv --version
```

If needed, add `%USERPROFILE%\.local\bin` to the user `PATH` through Environment Variables, then reopen PowerShell and Codex.

**Python/dependency provisioning fails**

```powershell
uv sync --frozen
.\setup.ps1
```

The installer uses `.python-version` and `uv.lock`; do not substitute a manually installed Python or a parallel `requirements.txt`.

**Playwright Chromium download fails**

```powershell
uv run --no-sync playwright install chromium
```

Check proxy/firewall access to `cdn.playwright.dev`, then rerun setup. Windows normally does not need separate Linux system-library installation.

**A browser window does not appear**

Run setup from an interactive PowerShell window, not a non-interactive service session:

```powershell
.\setup.ps1 -SkipLogin
uv run --no-sync uit-mcp-login
```

The login helper needs a desktop session to show the UIT SSO/MFA window.

## Authentication

A valid existing session is reused. If expired:

```powershell
uv run --no-sync uit-mcp-login
```

The default session path is `%LOCALAPPDATA%\uit-mcp\auth-state.json`. Keep it out of Git, reports, and chat. Never ask Codex to print it.

## Codex, paths, and permissions

Inspect the registration:

```powershell
codex mcp get uit-courses --json
```

`command` should be the absolute `uv.exe` path and `args` should contain `--directory` followed by the absolute repository path, including any spaces. This lets Codex start the server from another working directory.

If Codex reports a sandbox/permission denial, approve that specific operation or grant the intended folder through Codex's normal permission flow. Do not disable the sandbox globally and do not use `--dangerously-bypass-approvals-and-sandbox`.

The MCP data directory is `%LOCALAPPDATA%\uit-mcp`. Confirm your account can write there:

```powershell
Test-Path $env:LOCALAPPDATA\uit-mcp
```

## Updating and repair

```powershell
git pull --ff-only
.\setup.ps1
```

Setup is idempotent: it preserves login state, downloaded documents, and unrelated Codex MCP entries. If registration was interrupted:

```powershell
codex mcp remove uit-courses
.\setup.ps1
```

If dependency installation was interrupted, rerun setup. It performs `uv sync --frozen` before touching registration.

## Verification

```powershell
uv run --no-sync uit-mcp-doctor
codex mcp list --json
```

Open a new Codex session from a different folder and ask it to call `get_auth_status`. Because Windows was not run on a clean machine, report any failure with the PowerShell output and `codex mcp get uit-courses --json` (redact personal paths if needed).

## Optional automatic reauthentication

Enable credential saving explicitly with `uv run --no-sync python -m uit_mcp.setup --save-credentials` and complete the visible UIT login. Windows credential recovery requires the local Windows Credential Manager backend. If it is unavailable, enrollment and recovery stop without writing credentials to a file. Check or remove the saved entry with `uv run --no-sync uit-mcp-login --credential-status` or `uv run --no-sync uit-mcp-login --disable-saved-credentials`. See [authentication setup](AUTHENTICATION.md) for local storage and confirmed SSO-origin details.
