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

Offline tests use synthetic Moodle responses and HTTPX mocks. M5 also launches a subprocess through the MCP SDK stdio transport and tests initialization, tool discovery/schemas, invocation, stdout framing, and shutdown. No real Moodle compatibility or UIT integration is implied. Codex CLI 0.177.3 was installed and its MCP command syntax was inspected. UIT token eligibility, function enablement, permissions, and response compatibility remain unverified.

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
