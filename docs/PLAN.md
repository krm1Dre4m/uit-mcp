# Plan and roadmap

## M0 ? Foundation and feasibility
Partially complete pending account-holder authenticated verification. Public feasibility probe, headed SSO utility, safe defaults, and offline tests exist.

## M1 ? REST client/authentication
Engineering implemented with asynchronous HTTPX, separate token provider, error redaction, timeout handling, and explicit read-only allowlist. Mock-tested; UIT token/function behavior unverified.

## M2 ? Course/resource discovery
Engineering implemented using `core_enrol_get_users_courses` and `core_course_get_contents`, normalized typed models, and synthetic fixtures. Mock-tested only.

## M3 ? Document retrieval/storage
Engineering implemented with token-free validated references, streamed dedicated web-service file requests, size/redirect checks, atomic writes, safe paths, and JSON manifests. Mock-tested only. Requires Moodle file download permission.

## M4 ? Academic retrieval
Assignments, assignment due events, news-forum discussion metadata, and grades are normalized. Grade access explicitly retrieves authenticated user ID from site info, supplies it to the grade function, and filters rows by that ID. Mock-tested; target Moodle API version/function enablement/permissions unverified.

## M5 ? MCP integration and consolidation
Seven named tools use the existing services; no arbitrary Moodle calls or writes. SDK in-memory tests and real subprocess stdio integration test cover initialization, tool listing/schema, synthetic invocation, stdout protocol framing, stderr, and graceful shutdown. Actual Codex CLI version/syntax inspected locally and documented. **Engineering acceptance is implemented/tested; Moodle compatibility and UIT integration remain unverified.**

## M6 ? Controlled assignment submission
Not implemented. Requires separate user approval, policy review, preview, explicit confirmation, idempotency and verification. Do not start automatically.

## M7 ? Optional scheduling/notifications
Not implemented. Requires separate approval and opt-in design.

## Verification categories

- **Implemented:** code exists.
- **Mock-verified:** unit/in-memory tests use synthetic responses.
- **Subprocess-verified:** test launches Python server and exercises actual stdio JSON-RPC transport.
- **Real Moodle compatibility:** not performed; recommended optional disposable environment is described in `LOCAL-MOODLE.md`, but not installed or launched.
- **Live UIT:** no authenticated calls made; no permissions, supported functions, automation policy, or version are confirmed.

Stop on live calls, infrastructure installation, cross-process shared storage, or Moodle writes unless explicitly approved.

## Browser deadline MVP

A separate `UIT_MCP_BACKEND=browser` mode exposes only `get_deadlines` via the saved Playwright session and Moodle's native 7-day, 30-day, 3-month, and 6-month filters. Offline synthetic parser and MCP stdio tests are included. Live MCP invocation and institutional automation permission remain unverified; development authorization is not institutional permission.
