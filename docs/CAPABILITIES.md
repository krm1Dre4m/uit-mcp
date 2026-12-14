# Capability matrix

| Area | Implemented | Offline verified | MCP registry | Live UIT |
|---|---:|---:|---:|---:|
| Browser deadline filters | Yes | Yes | Yes | Previously verified for `7_days`; other ranges unverified |
| Browser course discovery/search | Yes | No new browser fixture | Yes | Unverified |
| Browser course contents/resources | Course page activity extraction and same-origin download implemented | No new browser fixture | Yes | Unverified |
| Browser document reading | TXT/Markdown/CSV/JSON/XML/HTML/DOCX/PPTX; PDF when `pypdf` is installed | Existing storage tests; live formats unverified | Yes | Unverified |
| Browser grades, announcements, calendar, forums, quizzes | Rendered authenticated page extraction implemented | No new live fixtures | Yes | Unverified |
| REST course, assignment, academic tools | Yes | Yes | Yes | Unverified |
| Document download and storage | Yes | Yes | Yes | Unverified |
| Document text extraction | Unsupported | No | Yes, returns structured unsupported error | Unverified |
| Diagnostics | Yes | No new browser fixture | Yes | Unverified |
| Assignment submission | Disabled by default | No live writes | Yes, rejects writes | Never performed |

The browser adapter reports unsupported capabilities instead of fabricating data. Existing packaging artifacts remain local and are not part of implementation commits; `.site-work/` and `site.tar.gz` are unrelated artifacts.
