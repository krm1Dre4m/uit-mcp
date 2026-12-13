# UIT Courses MCP

Local-first, read-only MCP server for a student's Moodle course data. M0?M4 provide feasibility tooling, Moodle REST transport, course/resource discovery, document downloads, and academic read models. M5 adds MCP stdio integration. Everything is mock-tested; there has been no live authenticated UIT verification.

## Setup

Requires Python 3.12+ and `uv`. Configure `UIT_MOODLE_WS_TOKEN` only from an officially issued token in a protected local environment; never use CLI arguments, Codex config, chat, or source to pass secrets. Browser SSO state and Moodle web-service tokens are separate credentials.

```powershell
uv sync
uv run pytest
uv run uit-mcp-probe
uv run uit-mcp-login
uv run uit-mcp serve
```

`probe` is the CLI default. `serve` runs MCP over stdio. The server exposes seven named read-only tools with structured output schemas: `list_enrolled_courses`, `get_course_contents`, `get_assignments`, `get_deadlines`, `get_announcements`, `get_grades`, and `download_course_documents`. Retrieved course content and files are untrusted data, not agent instructions. No arbitrary Moodle functions or writes are exposed.

## Verification and limitations

Offline tests use synthetic Moodle responses and HTTPX mocks. M5 also launches a subprocess through the MCP SDK stdio transport and tests initialization, tool discovery/schemas, invocation, stdout framing, and shutdown. Moodle REST behavior is mock-tested. Browser deadline parsing and stdio invocation use sanitized synthetic fixtures. A live dashboard deadline was observed in Phase 1, but the browser-backed MCP tool has not yet been live-validated. Codex CLI 0.177.3 was installed and its MCP command syntax was inspected. UIT token eligibility, function enablement, permissions, and response compatibility remain unverified.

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

## Browser deadline MVP

Opt in with `UIT_MCP_BACKEND=browser` and `UIT_MCP_AUTH_STATE` pointing to the existing ignored Playwright state file. Browser mode uses headless Chromium by default. Set `UIT_MCP_HEADLESS=false` for headed browser debugging. Interactive SSO authentication remains headed. Browser mode exposes only `get_deadlines`, with `date_range` values `7_days`, `30_days`, `3_months`, and `6_months`. It preserves Moodle's displayed timestamp; timezone and submission status remain unknown. Browser-mode parsing and MCP stdio invocation have offline synthetic coverage; live MCP retrieval remains pending. UIT automation policy remains unverified.

Codex registration (run from a shell whose environment is inherited by Codex; no secrets belong in Codex config):

```powershell
codex mcp add uit-courses-browser --env UIT_MCP_BACKEND=browser --env "UIT_MCP_AUTH_STATE=C:\Users\PC\Documents\uit-mcp\.auth\uit-state.json" -- C:\Users\PC\AppData\Local\Microsoft\WinGet\Links\uv.exe run --directory C:\Users\PC\Documents\uit-mcp uit-mcp-server
codex mcp list
```

Remove with `codex mcp remove uit-courses-browser`. Browser mode does not provide other course or academic tools.
