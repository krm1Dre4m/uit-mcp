# UIT Courses feasibility findings

**Investigation date: December 12, 2026 (Asia/Ho_Chi_Minh).**

## Verified by bounded public GET requests

- `https://courses.uit.edu.vn/login/index.php` was reachable and returned HTTP 200.
- The site identifies itself as **Moodle** in the public HTML keywords and footer, with a Moodle-style `/login/index.php` surface, `M.cfg` data, Moodle YUI assets, and Moodle web-service paths.
- The public login page is Vietnamese, titled “Đăng nhập vào trang | Courses”, and displays “Website môn học”.
- The login page exposes a **UIT SSO** button linking to Moodle's OAuth2 login route (`/auth/oauth2/login.php?id=1...`). This verifies an SSO entry point, but not the identity provider's protocol details or MFA behavior.
- The footer advertises the official Moodle mobile app and includes Moodle app identifiers. Moodle documentation says that the app link is shown when mobile access is enabled, so this is evidence of site-level mobile-app setup; it does not verify a particular student account can authenticate or use all app features.
- `/webservice/rest/server.php?wsfunction=core_webservice_get_site_info&moodlewsrestformat=json` returned HTTP 200 with Moodle's `invalidtoken` error. This verifies that the REST endpoint is present and rejects requests without a valid token; it does not prove that students can create/use tokens or that any particular function is enabled.
- `/lib/ajax/service.php` returned a structured Moodle JSON error for an invalid unauthenticated request. This is consistent with Moodle's AJAX endpoint, but it is not an authenticated capability result.
- `/webservice/xmlrpc/server.php`, `/admin/tool/mobile/launch.php`, and `/robots.txt` returned HTTP 404 in this bounded check. These results should not be treated as proof that all related functionality is disabled.
- The public HTML contained Moodle asset/build revision strings and a mobile-app `version=2026042004` parameter. These are implementation/build identifiers, not a reliable publicly verified Moodle semantic version. No exact Moodle version is claimed.

## Not verified

- Authenticated access to the student's enrolled courses.
- Whether the student's account can obtain an official Moodle web-service token.
- Which Moodle service functions are enabled for ordinary students.
- Whether mobile service authentication is enabled for the student's account.
- Exact SSO provider, OAuth scopes, MFA requirements, session lifetime, or token refresh behavior.
- University policy permitting automated access, polling, bulk downloads, or submission automation. No applicable policy was verified; ask UIT before unattended access, bulk downloads, or writes.
- Whether browser automation is allowed by UIT policy. Technical feasibility is plausible because the login surface is a normal browser SSO flow, but policy permission is unknown.

## Recommended approach

Use official Moodle web services if UIT enables them for student accounts and policy allows it. Otherwise use the minimal interactive browser-session fallback, with a headed browser, user-completed SSO/MFA, local ignored state, read-only requests, conservative rate limits, and explicit re-authentication when expired. Do not attempt credential replay, API-token guessing, CAPTCHA bypass, or hidden endpoint enumeration.

## Evidence limits

The public investigation was intentionally narrow and non-invasive. It did not submit credentials, follow the SSO redirect to collect session material, call authenticated endpoints, enumerate course IDs, or inspect personal data. The remaining feasibility question requires the account holder to run the local login utility.

## Reference material

- Moodle Docs, [Moodle app](https://docs.moodle.org/400/en/Moodle_app): describes official app capabilities and states that it works only on sites configured to allow it.
- Moodle Developer Resources, [External services](https://moodledev.io/docs/5.1/apis/subsystems/external): describes Moodle's web-service framework and mobile-app use.
