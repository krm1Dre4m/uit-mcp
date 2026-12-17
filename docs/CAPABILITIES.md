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
| `get_assignment` | Implemented and live-verified | Requirements, dates, status rows, intro attachments, and multi-file submission entries now extracted live (verified 4 separate files on IT005 assignment 22838 and 2 on SS003 assignment 21134). Online-text submission/feedback/rubric extraction is not implemented; no online-text assignment was observed live. |
| `get_assignment_attachments` | Implemented and live-verified | Returns validated same-origin intro attachments and warns on omitted external links. |
| `get_submission_status` | Implemented and live-verified | Returns normalized status (`submitted`, `draft`, `not_submitted`, `unknown`) from the visible status row. |
| `get_assignment_feedback` | Implemented but incomplete | Only filters visible status rows containing `feedback`/`grading`; Moodle grade feedback/rubrics/annotated feedback pages were not live-observed (all observed submissions were ungraded). |
| `get_grades` | Implemented and live-verified | Per-course grade table live-verified (CS115 27/30, SS010 10/10, SS003 10/10, competition 9.5/10). `course_id=None` now reads the live grade overview report with course totals instead of the missing-parameter error. |
| `get_calendar` | Implemented and live-verified | Month view returned 15 events across all courses and 5 for IT007; course filter is applied in the calendar URL. |
| `list_forums` | Implemented and live-verified | Now enumerates all visible forum activities with names (verified SS003: `C?c th?ng b?o` and `TH?NG B?O V? T?I LI?U H?C T?P M?N T? T??NG H? CH? MINH`). |
| `get_forum_discussions` | Implemented and live-verified | Lists parsed discussion rows and bounded posts (verified IT002 4 discussions, CS115 1). Selects the announcement/news-named forum first, otherwise first visible forum; standalone inline pages without discussion rows are handled narrowly, while general forum reply/subscribe/create actions are absent. |
| `get_announcements` | Implemented and live-verified | Uses the selected announcements/news forum and returns discussion titles/bodies; SS003's separate `TH?NG B?O V? T?I LI?U...` forum is listed by `list_forums` but not aggregated by this tool. |
| `list_quizzes` | Implemented and live-verified | Returns quiz activities from course contents. |
| `get_quiz_info` | Implemented and live-verified | Live quiz pages verified (attempts allowed, limits, grading method, final grade, per-attempt summaries, and same-origin Review URLs). Released review question/answer/feedback extraction is not implemented; quiz attempts were not started or modified. |
| `get_auth_status` | Implemented and live-verified | Live `connected`/authenticated status returned from `/my/`; missing/expired/failed paths are covered by offline tests, not live expiry testing. Reauthentication requires interactive `uit-mcp-login`. |
| `get_capabilities` | Implemented and live-verified | Reports backend, read-only state, write feature flags, and deadline filters. |
| `get_server_status` | Implemented and live-verified | Reports process identity, source/schema fingerprints, auth-state presence, and storage availability. |

## Opt-in browser write tools (disabled by default)

| Tool | Classification | Evidence / remaining limit |
|---|---|---|
| `prepare_submission` / `submit_assignment` / `verify_submission` | Implemented and live-verified (single-file add only) | One confirmed add to HDH IT007 `Th?c h?nh Lab6 - L?p 2` (assignment 27198) completed with user approval and verified as submitted. Replacement/removal, multiple-file add, online text, draft finalization, and locked/expired assignment handling are live-unverified. |
| `prepare_quiz_action` / `execute_quiz_action` / `get_quiz_questions` | Implemented but live-unverified | Synthetic workflow tests only; no attempt was started or modified live. Unsupported question widgets are silently dropped; no cross-process resume or released-review reader. |

## Missing capabilities / restricted behavior (normal Moodle UI observed)

- **Missing**: assignment online-text submission/status extraction, rubric/annotated-feedback readers, assignment comments workflow, quiz review question/feedback extraction, cross-process quiz resume, external `mod/url`/page/book/folder content extraction, notifications/messages retrieval, downloadable Google Drive links from `mod/url`, and forum write actions (post/reply/subscribe).
- **Restricted by Moodle/account permissions**: private Google Drive folders and any activity/form not visible to this student account; overdue/closed assignment edits are enforced by Moodle (locked pages were not bypassed). SS010/SS003 quizzes showed no attempts remaining; no restriction bypass was attempted.
- **Live-unverified**: REST web-service tools (`list_enrolled_courses`, `get_course_contents`, `get_assignments`, `get_deadlines`, `get_announcements`, `get_grades`, `download_course_documents`) due no live token; grading feedback, online text, quiz writes, and live session expiry/recovery.

## REST tools

| Tool | Classification |
|---|---|
| `list_enrolled_courses`, `get_course_contents`, `get_assignments`, `get_deadlines`, `get_announcements`, `get_grades`, `download_course_documents` | Implemented but live-unverified (offline tests only; no live REST token/acceptance). |

## Audit defects fixed in this pass

1. Assignment `submission_files` returned the entire status cell as one object; now returns one named URL/path entry per submitted `pluginfile.php` file, preserving safe same-origin validation and legacy fallback for synthetic status rows.
2. `get_grades(course_id=None)` requested the user report without an `id` and returned an empty warning; now parses the live grade overview report and returns per-course totals.
3. `get_quiz_info` omitted attempts/review links; now returns per-attempt summaries, same-origin `review_url`, and `final_grade`.
4. `list_forums` duplicated `get_forum_discussions`; now lists all visible forums with names. Announcement selection prefers a `th?ng b?o`/announcement/news-named forum.
