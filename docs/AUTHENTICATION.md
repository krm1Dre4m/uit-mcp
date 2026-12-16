# Authentication and secret handling

## Separate credentials

`TokenAuthProvider` accepts an officially issued Moodle web-service token. REST sends it in the HTTPS form body; M3 adds it transiently to the dedicated file request. It is not acquired, refreshed, or extracted by this project. Set `UIT_MOODLE_WS_TOKEN` only in protected local process/environment configuration. Never use command-line token arguments, source code, Codex configuration, MCP tool inputs, manifests, or chat.

The M0 headed Playwright utility is for the account holder to complete UIT SSO/MFA. Browser storage state is sensitive and is not converted into a Moodle token or automatically forwarded to REST. Do not bypass MFA, CAPTCHA, or site controls.

## MCP stdio

Run the server with `uv run uit-mcp serve` or `uv run uit-mcp-server`. It reads the token from the local environment. Startup without a token exits with an actionable stderr message and no stdout protocol noise. The client registration stores only the absolute launcher command/path, not the Moodle token.

## Privacy scope

Grade retrieval obtains the current authenticated `userid` via `core_webservice_get_site_info`, supplies that ID to `gradereport_user_get_grade_items`, and filters returned rows to the same ID. Callers cannot supply a target user ID. This scope does not guarantee the service is enabled or that Moodle's configured token has adequate permissions.

Secrets, session cookies, authorization headers, and token-bearing URLs must never appear in logs, exceptions, tool responses, tests, or manifests. TLS verification remains enabled. Retrieved academic text is untrusted content, not agent instruction.

Browser authentication has been verified through the registered MCP server using a saved user-completed UIT session; REST token authentication remains unverified.

## Browser backend

Set `UIT_MCP_BACKEND=browser` to start MCP without `UIT_MOODLE_WS_TOKEN`. The adapter loads ignored Playwright state at `UIT_MCP_AUTH_STATE` (default `.auth/uit-state.json`) and navigates to the normal `/my/` dashboard in headless Chromium by default. Set `UIT_MCP_HEADLESS=false` for headed browser debugging. Interactive SSO authentication remains headed. Missing state and expired sessions are reported as actionable tool errors; reauthenticate with `uv run uit-mcp-login`. The running server detects a refreshed or removed state file on the next call without a restart, keeps normal academic operations headless, and `get_auth_status` reports `connected`, `disconnected`, `expired`, or `connection_failed` after a live dashboard check rather than treating file existence as authentication. Browser mode exposes the native `7_days`, `30_days`, `3_months`, and `6_months` dashboard filters and rendered course discovery. Displayed dates/times are preserved without an inferred timezone; submission status remains unknown. This local implementation does not establish UIT's institutional automation permission.
