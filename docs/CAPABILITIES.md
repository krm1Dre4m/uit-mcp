# Capability matrix

| Area | Implemented | Offline verified | MCP registry | Live UIT |
|---|---:|---:|---:|---:|
| Browser deadline filters | Yes | Yes | Yes | Live verified: 10 courses, 2 `7_days`, 5 `30_days`; subset and deduplication pass |
| Browser course discovery/search | Yes | Targeted rendered-page regression coverage | Yes | Live verified: CS115 search resolves course `1073`; authenticated listing returns 10 courses |
| Browser course contents/resources | Course page activity extraction and same-origin download implemented | Targeted rendered-page regression coverage | Yes | Live course contents verified for CS115; registered download process still needs refresh after the `Download is starting` fix |
| Browser document reading | TXT/Markdown/CSV/JSON/XML/HTML/DOCX/PPTX; PDF when `pypdf` is installed | Existing storage tests; live formats unverified | Yes | Live read blocked by the stale registered download process; no document was fabricated |
| Browser assignment details | Requirements, attachments, and submission status extraction implemented | Existing browser storage tests | Yes | Live verified for CS115 assignment `27305`: requirements returned, attachments empty, status `not_submitted` |
| Browser grades, announcements, calendar, forums, quizzes | Rendered authenticated page extraction implemented | Targeted rendered-page regression coverage | Yes | Live grades, calendar, and quiz details returned meaningful CS115 data; forum routing fix needs registered-process refresh |
| REST course, assignment, academic tools | Yes | Yes | Yes | Unverified |
| Document download and storage | Yes | Yes | Yes | Unverified |
| Document text extraction | Unsupported | No | Yes, returns structured unsupported error | Unverified |
| Diagnostics | Yes | No new browser fixture | Yes | Unverified |
| Assignment submission | Disabled by default | No live writes | Yes, rejects writes | Never performed |

The browser adapter reports unsupported capabilities instead of fabricating data. Existing packaging artifacts remain local and are not part of implementation commits; `.site-work/` and `site.tar.gz` are unrelated artifacts.
