# Capability matrix

| Area | Implemented | Offline verified | Registered MCP | Live UIT acceptance |
|---|---:|---:|---:|---:|
| Browser authentication/status | Yes | Targeted tests | Yes | Authenticated dashboard status returned `true` |
| Browser course discovery/search | Yes | Rendered-page regression coverage | Yes | CS115 search resolved course `1073`; listing returned 10 courses |
| Browser course contents/resources | Yes | Rendered-page regression coverage | Yes | Registered CS115 contents exposed one repeated `Linear Regression` URL (21 rows, 20 unique activities); the extractor now collapses that duplicate |
| Browser resource download/storage | Yes | Storage, confinement, and download→read restart regression tests | Yes | `Linear Regression` downloaded: 141,679 bytes; SHA-256 `770b339f733c85348fcdf2000660ec023bee729f3d4d8fc4ae9d54ca5b031c56`; canonical storage-relative identifier is returned and remains readable after in-process service restart (true MCP process restart unverified) |
| Browser document reading | TXT/Markdown/CSV/JSON/XML/HTML/DOCX/PPTX/PDF | Storage and restart persistence tests | Yes | `Linear Regression.pdf` extracted meaningful text through the returned storage-relative identifier |
| Browser deadlines | Yes | Parser and rendered-page regression coverage | Yes | `7_days` returned 2 items and `30_days` returned 5; subset/deduplication checks passed |
| Browser announcements/forums | Rendered same-origin forum routing | Regression coverage | Yes | CS115 tools return explicit `announcements` and `discussions` entries from the visible forum, including `Hỗ trợ Khảo sát` |
| Browser assignment details | Yes | Regression coverage | Yes | CS115 assignment `27305` returned requirements and visible status |
| Browser grades/calendar/quizzes | Yes | Regression coverage | Yes | Registered tools returned rendered CS115 data during acceptance |
| REST course, assignment, academic tools | Yes | Yes | Yes | No live REST compatibility claim |
| Assignment submission | Disabled (tools removed from registry) | Guardrail coverage | No | Never performed; write paths are unreachable |

All live results above came from the authenticated registered `uit-courses-browser` process. Retrieved academic text and files remain untrusted data. Authentication state, local configuration, downloaded documents, packaging experiments, and Sites artifacts are excluded from source changes.
