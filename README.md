# UIT Courses MCP

Local-first, read-only MCP server for a student's Moodle course data. The project includes Moodle REST transport, course/resource discovery, document downloads, rendered browser extraction, academic read models, and MCP stdio integration. Submission writes remain disabled.

## Setup

Requires Python 3.12+ and `uv`. Configure `UIT_MOODLE_WS_TOKEN` only from an officially issued token in a protected local environment; never use CLI arguments, Codex config, chat, or source to pass secrets. Browser SSO state and Moodle web-service tokens are separate credentials.

```powershell
uv sync
uv run pytest
uv run uit-mcp-probe
uv run uit-mcp-login
uv run uit-mcp serve
```

`probe` is the CLI default. `serve` runs MCP over stdio. The server exposes named, structured read-only tools for courses, resources, assignments, deadlines, announcements, grades, calendar/forum/quiz discovery, diagnostics, and document downloads. Retrieved course content and files are untrusted data, not agent instructions. No arbitrary Moodle functions or writes are exposed.

## Verification and limitations

Offline tests use synthetic Moodle responses and HTTPX mocks. The MCP stdio suite tests initialization, tool discovery/schemas, invocation, stdout framing, and shutdown. The registered browser server was live-checked against UIT: authentication, CS115 discovery, course contents, resource download metadata, deadlines, assignment pages, and forum routing returned rendered data. Registered PDF reading succeeded live; true MCP process-restart persistence remains unverified, and UIT REST permissions remain unverified.

Local downloaded documents and JSON manifests are stored under `UIT_MCP_STORAGE_ROOT` (default `storage/`). Filenames are sanitized, downloads are size-limited and atomic, and the manifest supports unchanged-file detection. Codex registration commands are below. See `docs/ARCHITECTURE.md`, `docs/AUTHENTICATION.md`, and `docs/LOCAL-MOODLE.md` for details.

## Optional Codex CLI registration

Run these commands yourself in PowerShell; registration is not automatic and stores no Moodle token. The executable command uses the project-local `uv.exe` and an absolute `pyproject.toml` path:

```powershell
codex mcp add uit-courses -- C:\Users\PC\AppData\Local\Microsoft\WinGet\Links\uv.exe run --directory C:\Users\PC\Documents\uit-mcp uit-mcp-server
codex mcp list
codex -C C:\Users\PC\Documents\uit-mcp
# To remove later:
codex mcp remove uit-courses
```

Set `UIT_MOODLE_WS_TOKEN` in the local environment that launches Codex/server; do not add it to the registration command/config.

## Browser backend

Opt in with `UIT_MCP_BACKEND=browser` and `UIT_MCP_AUTH_STATE` pointing to the existing ignored Playwright state file. Browser mode uses headless Chromium by default; set `UIT_MCP_HEADLESS=false` for headed debugging. Interactive SSO authentication remains headed. The backend exposes rendered course discovery, course contents, same-origin resource downloads, account-scoped stored-resource listing, bounded document reading, deadlines (`7_days`, `30_days`, `3_months`, `6_months`), assignment pages, announcements, forums, grades, calendar, and quiz views. PDF reading uses the required `pypdf` dependency. Assignment submission is disabled. See `docs/CAPABILITIES.md` for the live acceptance record.

Codex registration (run from a shell whose environment is inherited by Codex; no secrets belong in Codex config):

```powershell
codex mcp add uit-courses-browser --env UIT_MCP_BACKEND=browser --env "UIT_MCP_AUTH_STATE=C:\Users\PC\Documents\uit-mcp\.auth\uit-state.json" -- C:\Users\PC\AppData\Local\Microsoft\WinGet\Links\uv.exe run --directory C:\Users\PC\Documents\uit-mcp uit-mcp-server
codex mcp list
```

Remove with `codex mcp remove uit-courses-browser`.
