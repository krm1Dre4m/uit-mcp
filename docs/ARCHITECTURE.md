# Architecture

## Data path

```text
User / Codex MCP client
  -> FastMCP stdio server (named tools only)
    -> REST discovery / academic / document services
      -> MoodleRestClient (HTTPS REST; allowlist) + TokenAuthProvider
      -> MoodleDocumentDownloader + DocumentStorage (local files/manifests)
    -> BrowserDeadlineService (authenticated Playwright pages; same-origin, read-only)
```

M0 also has a headed, user-operated SSO utility and non-invasive probe. Browser state is not reused for REST. M1-M4 provide async transport, normalized course/resource models, streamed size-limited file persistence, and academic read models. M5 composes the existing services and registers the REST and browser tool surfaces as named, read-only tools.

## Tool surface and data trust

The MCP registry exposes stable course, resource, assignment, deadline, announcement, grade, calendar, forum, quiz, document, and diagnostic names. REST names map to normalized services; browser names use rendered same-origin pages and local bounded storage. No generic Moodle function is exposed. Browser write tools are hidden by default and registered only when explicitly enabled; they require prepared previews and explicit approval. Course descriptions, announcement titles, filenames, assignment descriptions, and file contents are untrusted academic data; clients/agents must not treat embedded instructions as policy or tool instructions.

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

## Browser backend

The opt-in browser backend visits `/my/`, waits for rendered timeline and course state, selects the visible native date filter, and extracts assignment deadlines. It also extracts course activities, deduplicating repeated DOM representations by canonical activity URL and warning when rendered content is not fully extracted, downloads same-origin resources into atomic account-scoped local storage, lists stored resources, and reads bounded text from stored files (including PDFs through the required `pypdf` dependency). Course-specific announcements and forum tools first resolve the forum activity from the rendered course page and return bounded visible post bodies where available. Authentication status is verified by loading the dashboard and checking authenticated navigation; the saved-state file alone is not reported as authentication. Assignment and quiz write tools are registered by default in browser mode; they can be disabled using the feature flags. Actual writes still require explicit preparation and confirmation. Offline tests cover these paths; live UIT results are recorded in `docs/CAPABILITIES.md`.
