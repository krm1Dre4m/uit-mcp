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
The REST and browser surfaces use the existing services; no arbitrary Moodle calls or writes. SDK in-memory tests and real subprocess stdio integration cover initialization, tool listing/schema, invocation, stdout protocol framing, stderr, and graceful shutdown. Registered browser acceptance covered authenticated status, CS115 discovery and contents, resource download metadata, deadlines, assignment pages, and forum routing. PDF text extraction still needs a refreshed registered process after adding the required `pypdf` dependency.

## M6 ? Controlled assignment submission
Implemented for browser mode. Single-file submission is live-verified; remaining write variants are documented in CAPABILITIES.md. Tools are enabled by default, but every write requires user approval and verification. Do not start automatically.

## M7 ? Optional scheduling/notifications
Not implemented. Requires separate approval and opt-in design.

## Verification categories

- **Implemented:** code exists.
- **Mock-verified:** unit/in-memory tests use synthetic responses.
- **Subprocess-verified:** test launches Python server and exercises actual stdio JSON-RPC transport.
- **Real Moodle compatibility:** not performed; recommended optional disposable environment is described in `LOCAL-MOODLE.md`, but not installed or launched.
- **Live UIT:** browser acceptance was performed through the registered authenticated server; REST permissions, Moodle policy, and institutional automation approval remain unverified.

Do not add infrastructure, shared cross-process storage, or Moodle writes in this milestone.

## Browser backend

`UIT_MCP_BACKEND=browser` uses the saved Playwright session for rendered course discovery, course contents, same-origin resource downloads, bounded document reading, deadlines, assignment pages, announcements, forums, grades, calendar, and quizzes. Submission and quiz write tools are enabled by default with mandatory action preparation and explicit confirmation. They can be disabled via configuration. See `docs/CAPABILITIES.md` for the live acceptance record.
