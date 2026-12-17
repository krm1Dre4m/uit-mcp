# Capability matrix

Live audit date: 2026-12-17. Source of truth for live status is the authenticated browser backend (`UIT_MCP_BACKEND=browser`); REST/direct Moodle web-service paths were not live-tested and have no UIT token acceptance claim. All live reads were read-only. No new live submission, replacement, removal, quiz start, save, or finalization was performed during this audit.

## Browser tools (registered)

| Tool | Classification | Evidence / remaining limit |
|---|---|---|
| `get_deadlines` | Implemented and live-verified | All four native dashboard ranges returned data: `7_days` 1, `30_days`/`3_months`/`6_months` 5 each on 2026-12-17. |
| `list_courses` | Implemented and live-verified | Returned all 10 visible courses with ids. |
| `search_courses` | Implemented but incomplete | Live course list works; matching is case-insensitive substring on `full_name` only (no short name/code search). |
| `get_course_contents` | Implemented but incomplete | Live sections/activities/ids/URLs extracted across courses. Does not include section summaries, labels, external URL targets, page prose, folder files, or completion state. IT005 direct `mod_folder` file link and IT002 labels appear as `unknown`/`other` with warnings. |
| `find_resources` | Implemented and live-verified | Works over live course contents with filters; inherits `get_course_contents` metadata limits. |
| `download_resource` | Implemented and live-verified | Previous live PDF verification remains valid; accepts validated same-origin Moodle resource/pluginfile routes and follows only same-origin redirects. External `mod/url` targets (Web, HackerRank, Google Drive) are deliberately not followed. |
| `download_resources` | Implemented but live-unverified | Bounded batch path has offline coverage; only individual resource download was live-verified. |
| `read_resource` / `read_resources` | Implemented and live-verified | Previously verified PDF reading and bounded stored-document reading; batch path has offline coverage only. |
| `list_stored_resources` | Implemented and live-verified | Account-scoped storage listing has live and offline coverage. |
| `discover_google_drive_folder` | Implemented but live-unverified | Public/anonymous Google Drive service only; historically live-checked public IT005 folder but not re-run in this audit. Private folders require browser/account permission and are unverified. |
| `download_google_drive_folder` | Implemented but live-unverified | Same public-only limit; not re-run in this audit. |
| `get_assignment` | Implemented and live-verified | Requirements, dates, status rows, intro attachments, and multi-file submission entries extracted live (verified 4 separate files on IT005 assignment 22838 and 2 on SS003 assignment 21134). Now also returns structured `feedback`, `rubric`, `comments`, and `online_text`; populated feedback/rubric/online-text extraction is **implemented but live-unverified** because observed assignments (including 27198) were ungraded and had no populated rubric/feedback. |
| `get_assignment_attachments` | Implemented and live-verified | Returns validated same-origin intro attachments and warns on omitted external links. |
| `get_submission_status` | Implemented and live-verified | Returns normalized status (`submitted`, `draft`, `not_submitted`, `unknown`) from the visible status row. |
| `get_assignment_feedback` | Implemented but live-unverified | Returns structured grading status/rows, visible feedback text, rubric criteria, comments, and online-text status/body extracted from rendered assignment markup. Observed submissions were ungraded; no populated rubric/annotated-feedback sample was live-observed, so populated extraction is offline-tested only. |
| `get_grades` | Implemented and live-verified | Per-course grade table live-verified (CS115 27/30, SS010 10/10, SS003 10/10, competition 9.5/10). `course_id=None` now reads the live grade overview report with course totals instead of the missing-parameter error. |
| `get_calendar` | Implemented and live-verified | Month view returned 15 events across all courses and 5 for IT007; course filter is applied in the calendar URL. |
| `list_forums` | Implemented and live-verified | Now enumerates all visible forum activities with names (verified SS003: `C?c th?ng b?o` and `TH?NG B?O V? T?I LI?U H?C T?P M?N T? T??NG H? CH? MINH`). |
| `get_forum_discussions` | Implemented and live-verified | Lists parsed discussion rows and bounded posts (verified IT002 4 discussions, CS115 1). Selects the announcement/news-named forum first, otherwise first visible forum; standalone inline pages without discussion rows are handled narrowly, while general forum reply/subscribe/create actions are absent. |
| `get_announcements` | Implemented and live-verified | Uses the selected announcements/news forum and returns discussion titles/bodies; SS003's separate `TH?NG B?O V? T?I LI?U...` forum is listed by `list_forums` but not aggregated by this tool. |
| `list_quizzes` | Implemented and live-verified | Returns quiz activities from course contents. |
| `get_quiz_info` | Implemented and live-verified | Live quiz pages verified (attempts allowed, limits, grading method, final grade, per-attempt summaries, and same-origin Review URLs). Quiz attempts were not started or modified. |
| `get_quiz_review` | Implemented and live-verified | Live-verified on released review pages for attempts 166101 (25 questions), 150499 (30), 172610 (20), and 15035 (20): title, summary, per-question text/type, selected answers, released correct-answer text/answers, state, grade, and feedback match the rendered page. Attempt 150499 correctly returned no released answer feedback with a warning. Never starts or modifies attempts. Unsupported-widget warnings remain offline-tested (all live samples were `multichoice`). |
| `get_resource_content` | Implemented and live-verified (page/folder/url/resource); `mod/book` live-unverified | Live-verified page 12993 (title `TB1: N?i dung m?n h?c` and full prose), folder 21246 (`T?I LI?U TH?C H?NH`, 11 scoped files, no site-wide links), URL targets 16115/21580/9867 (external metadata only, never fetched), and direct-download resource 21247 (`.docx` metadata returned without saving the file). `mod/book` has offline coverage only because no visible book activity exists for this account. |
| `get_notifications` | Implemented and live-verified | Live page returned `count_display`/`unread_count` 6 with 6 unread items matching the rendered page (20 total items extracted) without marking notifications read. |
| `get_messages` | Implemented and live-verified (conversation overview only) | Live `/message/index.php` returned `total_display` 1 and the visible conversation (id 918, `?o?n Minh Kh?i`, no preview/unread badge) without sending or marking read. Message bodies are not rendered by the site and the extractor returns an explicit warning. |
| `get_auth_status` | Implemented and live-verified | Live `connected`/authenticated status returned from `/my/`; missing/expired/failed paths are covered by offline tests, not live expiry testing. Reauthentication requires interactive `uit-mcp-login`. |
| `get_capabilities` | Implemented and live-verified | Reports backend, read-only state, write feature flags, and deadline filters. |
| `get_server_status` | Implemented and live-verified | Reports process identity, source/schema fingerprints, auth-state presence, and storage availability. |

## Browser write tools (enabled by default; actions require explicit approval)

| Tool | Classification | Evidence / remaining limit |
|---|---|---|
| `prepare_submission` / `submit_assignment` / `verify_submission` | Implemented and live-verified (single-file add only) | One confirmed add to HDH IT007 `Th?c h?nh Lab6 - L?p 2` (assignment 27198) completed with user approval and verified as submitted. Replacement/removal, multiple-file add, online text, draft finalization, and locked/expired assignment handling are live-unverified. |
| `prepare_quiz_action` / `execute_quiz_action` / `get_quiz_questions` | Implemented but live-unverified | Synthetic workflow tests only; no attempt was started or modified live. Unsupported question widgets are now reported in `unsupported_widgets` / `warnings` and remain non-actionable; no cross-process resume. |

## Missing capabilities / restricted behavior (normal Moodle UI observed)

- **Missing**: assignment online-text submission writes, assignment comments posting workflow, cross-process quiz resume, external `mod/url` target downloads (metadata only by design; including Google Drive links), forum write actions (post/reply/subscribe), and rendered message-body conversation loading where Moodle does not render it. Released quiz review reading, page/folder/url/resource content extraction, notifications, and messages overview are now live-verified; `mod/book` content and populated assignment feedback/rubric/online-text *reading* remain live-unverified.
- **Restricted by Moodle/account permissions**: private Google Drive folders and any activity/form not visible to this student account; overdue/closed assignment edits are enforced by Moodle (locked pages were not bypassed). SS010/SS003 quizzes showed no attempts remaining; no restriction bypass was attempted.
- **Live-unverified**: REST web-service tools (`list_enrolled_courses`, `get_course_contents`, `get_assignments`, `get_deadlines`, `get_announcements`, `get_grades`, `download_course_documents`) due no live token; populated assignment grading feedback/rubric/online text (all visible assignments were ungraded), `mod/book` content, quiz writes, and live session expiry/recovery.

## REST tools

| Tool | Classification |
|---|---|
| `list_enrolled_courses`, `get_course_contents`, `get_assignments`, `get_deadlines`, `get_announcements`, `get_grades`, `download_course_documents` | Implemented but live-unverified (offline tests only; no live REST token/acceptance). |

## Deep-link stdio test diagnosis (2026-12-17)

The two earlier `tests/test_mcp_stdio.py` failures (`Connection closed` / missing `pydantic`) were **not repository defects**. The tests launch child processes using the active interpreter and project environment; an earlier sandboxed/manual invocation forced Windows Store Python 3.13 with a hand-amended `PYTHONPATH`, so the child could not import installed dependencies. Running `uv run --no-sync pytest -q -p no:cacheprovider tests/test_mcp_stdio.py` in the project environment passes all 4 tests, and the full suite passes. No code change was required.

## Audit defects fixed in this pass

1. Assignment `submission_files` returned the entire status cell as one object; now returns one named URL/path entry per submitted `pluginfile.php` file, preserving safe same-origin validation and legacy fallback for synthetic status rows.
2. `get_grades(course_id=None)` requested the user report without an `id` and returned an empty warning; now parses the live grade overview report and returns per-course totals.
3. `get_quiz_info` omitted attempts/review links; now returns per-attempt summaries, same-origin `review_url`, and `final_grade`.
4. `list_forums` duplicated `get_forum_discussions`; now lists all visible forums with names. Announcement selection prefers a `th?ng b?o`/announcement/news-named forum.

## Final v1.0 acceptance fixes (2026-12-17)

5. Double-escaped inline JavaScript regexes (`\b`, `\d`, `\s`) made notifications/messages always report `unread: false`, left message `total_display` empty, and prevented released quiz correct-answer markers from being detected. All were fixed and covered by a source regression assertion.
6. Folder extraction was scoped to the activity's `.foldertree`/activity wrapper so `get_resource_content` returns the activity title and only that activity's links/files (no course sidebar or site-wide links).
7. Direct-download `mod/resource` pages (e.g. 21247) now consume Playwright's asynchronous `download` event, validate the same-origin `pluginfile.php` route, and return file metadata with a warning without saving the file.
8. Message conversation extraction now reads the visible `strong` name, `[data-region="last-message"]` preview, and `[data-region="unread-count"]` badge instead of hidden accessibility text.
