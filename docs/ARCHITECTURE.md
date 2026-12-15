# Architecture

## Data path

```text
User / Codex MCP client
  -> FastMCP stdio server (named tools only)
    -> discovery / academic / document services
      -> MoodleRestClient (HTTPS REST; allowlist) + TokenAuthProvider
      -> MoodleDocumentDownloader + DocumentStorage (local files/manifests)
```

M0 also has a headed, user-operated SSO utility and non-invasive probe. Browser state is not reused for REST. M1?M3 provide async transport, normalized course/resource models, and streamed, size-limited file persistence. M4 adds assignment, calendar, news forum, and grade read models. M5 composes these existing services and registers seven named, read-only tools.

## Tool surface and data trust

The MCP registry exposes stable course, resource, assignment, deadline, announcement, grade, calendar, forum, quiz, document, and diagnostic names. REST names map to the existing normalized services. Browser mode reuses the verified timeline adapter and returns explicit unsupported-capability errors for operations without a safe rendered extraction path. No generic Moodle function or Moodle write tool is exposed. Assignment submission names exist only as disabled-by-default guardrails and always reject writes until a separate write subsystem is implemented and explicitly enabled. Course descriptions, announcement titles, filenames, assignment descriptions, and file contents are untrusted academic data; clients/agents must not treat embedded instructions as policy or tool instructions.

MCP tool annotations are advisory, so the actual boundary is enforced in application code: the REST client's built-in allowlist, course enrollment checks for course-specific access, and file-reference/storage validation.

## Moodle function contracts

- `core_enrol_get_users_courses(userid=0, returnusercount=false)` requests the authenticated user's courses.
- `core_course_get_contents(courseid=...)` returns sections/modules/resource metadata.
- `mod_assign_get_assignments(courseids=[...])` returns course wrappers with assignments.
- `core_calendar_get_action_events_by_course(courseid=..., timesortfrom=0, limitnum=50)` returns course events; normalization includes assignment due events only. Confirm exact parameter availability against the target Moodle release.
- `mod_forum_get_forums_by_courses(courseids=[...])` discovers news forums; `mod_forum_get_forum_discussions(forumid=...)` retrieves discussion metadata. Bodies and author identity are omitted.
- `core_webservice_get_site_info` supplies the authenticated `userid`. `gradereport_user_get_grade_items(courseid=..., userid=<site-info userid>)` requests only that user's course grades; service also filters returned user rows to that ID. Never accept a caller-selected userid. Moodle versions expose slightly different optional fields and permissions.

The grade service previously relied on an implicit default and parsed all returned user rows, risking cross-user grade disclosure if a service token had broader permissions. It now explicitly scopes and filters by the authenticated account. Function enablement and student permissions are still instance-specific.

## Resource lifecycle and limitations

Internally constructed HTTP clients are closed through FastMCP lifespan; injected test dependencies remain caller-owned. M3 streams downloads to unique temporary files, rejects redirects and unexpected HTML, verifies sizes, and atomically replaces the destination. Per-course manifest updates are atomic JSON. No cross-process locking or merge protocol is implemented; concurrent separate server processes sharing one storage root remain unsupported.

Offline HTTP mocks and MCP in-memory tests verify code paths. The subprocess test launches the actual Python MCP server fixture through SDK stdio transport and verifies protocol handshake, schemas, tool calls, clean stdout framing, stderr capture and graceful shutdown. Neither kind proves real Moodle or UIT compatibility.

## Codex CLI registration

The locally installed Codex CLI was inspected as version 0.177.3. Its supported syntax is `codex mcp add NAME -- COMMAND ARGS...`, `codex mcp list`, and `codex mcp remove NAME`. README provides PowerShell examples using an absolute `uv.exe` and repository path. Starting an interactive session with `codex -C <repo>` loads the global MCP registration. Do not put Moodle tokens in global Codex config; provide them only through the local process environment.

## Browser deadline MVP

The opt-in browser backend visits `/my/`, waits for the rendered timeline, selects the visible native date filter, and extracts visible `[data-region="event-list-item"]` cards marked “Assignment is due”. It reads title, course label, assignment link, displayed date, and time from the rendered card and enclosing date wrapper. Results are chronologically ordered and deduplicated by link/date/title. Non-assignment events are ignored. Explicit no-events UI returns an empty array; absent or malformed timeline structure raises an extraction error. Timeline selection uses Moodle's `data-filter` values and is idempotent when the requested range is already active. Browser course discovery verifies an expected course route (`/my/courses.php` or its dashboard redirect), resets the overview to the All filter, waits for asynchronous cards, follows pagination, and raises when neither cards nor an explicit empty state is rendered. Browser authentication status is verified by loading the dashboard and checking the authenticated navigation; the saved-state file alone is not reported as authentication. The Playwright context uses Asia/Ho_Chi_Minh while returned display strings remain unchanged; no timezone is asserted and submission status is unknown. Offline synthetic parser and stdio tests do not verify live MCP compatibility or institutional permission.
