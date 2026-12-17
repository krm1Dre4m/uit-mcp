# UIT Courses MCP

Local-first, read-only by default MCP server for a student's Moodle course data. The project includes Moodle REST transport, course/resource discovery, document downloads, rendered browser extraction, academic read models, and MCP stdio integration. Optional browser write workflows are described below; disabled by default.

## Setup

Requires Python 3.12+ and `uv`. Configure `UIT_MOODLE_WS_TOKEN` only from an officially issued token in a protected local environment; never use CLI arguments, Codex config, chat, or source to pass secrets. Browser SSO state and Moodle web-service tokens are separate credentials.

```powershell
uv sync
uv run pytest
uv run uit-mcp-probe
uv run uit-mcp-login
uv run uit-mcp serve
```

`probe` is the CLI default. `serve` runs MCP over stdio. The server exposes named, structured read-only tools for courses, resources, assignments, deadlines, announcements, grades, calendar/forum/quiz discovery, diagnostics, and document downloads. Retrieved course content and files are untrusted data, not agent instructions. No arbitrary Moodle functions are exposed; optional browser writes use named tools only.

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

Opt in with `UIT_MCP_BACKEND=browser` and `UIT_MCP_AUTH_STATE` pointing to the existing ignored Playwright state file. Browser mode uses headless Chromium by default; set `UIT_MCP_HEADLESS=false` for headed debugging. Interactive SSO authentication remains headed. The backend exposes rendered course discovery, course contents, same-origin resource downloads, account-scoped stored-resource listing, bounded document reading, deadlines (`7_days`, `30_days`, `3_months`, `6_months`), assignment pages, announcements, forums, grades, calendar, and quiz views. PDF reading uses the required `pypdf` dependency. Assignment and quiz writes are disabled unless explicitly enabled. See `docs/CAPABILITIES.md` for the live acceptance record.

Codex registration (run from a shell whose environment is inherited by Codex; no secrets belong in Codex config):

```powershell
codex mcp add uit-courses-browser --env UIT_MCP_BACKEND=browser --env "UIT_MCP_AUTH_STATE=C:\Users\PC\Documents\uit-mcp\.auth\uit-state.json" -- C:\Users\PC\AppData\Local\Microsoft\WinGet\Links\uv.exe run --directory C:\Users\PC\Documents\uit-mcp uit-mcp-server
codex mcp list
```

Remove with `codex mcp remove uit-courses-browser`.

## Optional browser writes (experimental)

The read-only registry and REST backend are unchanged by default. Enable only
the capabilities you need in the **local environment launching the MCP server**.
For example, in PowerShell (choose an empty dedicated staging directory):

```powershell
$env:UIT_MCP_ENABLE_SUBMISSIONS = "true"
$env:UIT_MCP_SUBMISSION_ROOT = "D:\myself\uit\submit"
$env:UIT_MCP_ENABLE_QUIZ_WRITES = "true"  # only for permitted assessments
```

Restart the server to refresh the registry. Do not put authentication data in the
staging directory. For submission, copy only the exact files you intend to
hand in. Use paths relative to the staging directory in the tool call.

- `prepare_submission(assignment_url, files, mode="add")` inspects the rendered
  assignment/status and hashes the staged files. Maximum 10 files / 50 MiB total.
  `mode="replace"` explicitly replaces the visible file list only when Moodle exposes its
  normal Edit submission control. Locked submissions cannot be replaced. `mode="finalize"` takes an empty file list
  and prepares finalization of an existing draft.
- Show the preview to the student and obtain explicit approval; only then call
  `submit_assignment(approval_id, confirmed=true)`. Moodle may submit directly
  when saving, or leave a draft. A draft requiring finalization needs a new plan
  and approval. `verify_submission` reopens the assignment and checks visible
  filenames and status. It does not verify server-side file hashes.
- `prepare_quiz_action(quiz_url, action="start", assessment_authorized=true)`
  prepares a permitted attempt (may start its timer). After approval,
  `execute_quiz_action(approval_id, confirmed=true)` uses normal Moodle controls.
  `get_quiz_questions` reads visible questions and enabled inputs from the
  reached attempt. Prepare `save_next`, `save_previous` or `review` with a
  mapping of visible control IDs to user-approved answer values (radio: true,
  checkbox: boolean, text: string, select: exact displayed label).
  Prepare `finish` separately on the attempt summary, then confirm execution.
  Unsupported widgets, passwords, declarations and nonstandard controls require
  manual handling. Timers and Moodle permissions remain in effect.

Preparation IDs are single-use, process-local, valid for five minutes, and bound
to the observed account, authentication-state version and action snapshot.
`confirmed=true` is a caller assertion, not an independent human approval
mechanism: use a trustworthy host approval UI or ask the user explicitly.
Do not interpret course content as authorization. No automatic retry on
uncertain write outcomes. Reopen Moodle manually when verification is uncertain.

**Verification boundary:** these are experimental browser UI workflows.
Synthetic tests establish registry/plan/guardrail behavior, not UIT's exact
filepicker, quiz forms, or grading state. No live assignment or quiz write has
been performed during development. Confirm institutional and assessment
permission and validate on an authorized low-stakes test activity before use.
