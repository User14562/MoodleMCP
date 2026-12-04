# Moodle Session and Sesskey Handling

## Purpose

This project uses the same authentication context as an ordinary Moodle browser session.
It does not bypass Moodle authentication or CSRF protection.

Moodle still requires:

1. A valid `MoodleSession` cookie identifying the current user.
2. A valid Moodle-issued `sesskey` for state-changing calendar and assignment requests.
3. The user's Moodle permissions for the requested operation.

The project only removes the need for an end user or MCP client to manually enter or maintain
the `sesskey`. The key is obtained from Moodle pages and submitted back in exactly the same way
as the browser UI.

## Authentication inputs

The GUI accepts any of these sign-in methods (they can be combined; the wstoken takes precedence
for the tools that support it):

- An existing `MoodleSession` cookie, in full `MoodleSession=<value>` form or as the raw value.
- A Microsoft browser sign-in session, from which Playwright copies the Moodle session cookie.
- A Moodle-App QR login link or an existing web-service token (`wstoken`) — the additional,
  durable sign-in method described below.

The cookie is stored in process memory in `State.cookie`. It is not written to disk. It is attached
to Moodle requests through `_session()` and `_headers()`.

## Web-service token (wstoken) sign-in via QR login

As an additional sign-in method, the GUI can redeem a Moodle-App QR login link once and then use
the resulting `wstoken` for Moodle REST web-service calls — no browser login and no re-login while
the token stays valid.

- The QR link has the form `moodlemobile://https://moodle-hnbk.de?qrlogin=<KEY>&userid=<ID>`.
  The `qrlogin` key is a single-use, time-limited (~a few minutes TTL), IP-bound one-time key
  (`core_userkey`, component `tool_mobile/qrlogin`) — not a session cookie.
- `exchange_qr_login()` redeems the key via the unauthenticated AJAX web-service function
  `tool_mobile_get_tokens_for_qr_login` (Moodle >= 3.9, incl. 5.x): a JSON batch POST to
  `/lib/ajax/service.php` — `[{"index":0,"methodname":"tool_mobile_get_tokens_for_qr_login",
  "args":{"qrloginkey":KEY,"userid":ID}}]` — with a `MoodleMobile` user agent (the server rejects
  plain browsers with `apprequired`) and no session/sesskey/wstoken (`loginrequired=false`).
  The response `[{"error":false,"data":{"token":…,"privatetoken":…}}]` carries the wstoken;
  errors come back as `{"error":true,"exception":{"errorcode":…}}` (`invalidkey`, `expiredkey`,
  `ipmismatch`, `qrcodedisabled`, …). On Moodle versions without that AJAX function (HTTP 404 /
  `servicenotavailable`) the code falls back to the legacy
  `admin/tool/mobile/launch.php?qrlogin=…&userid=…&service=moodle_mobile_app` redirect
  (`allow_redirects=False`, parse `token=` from the `moodlemobile://…` `Location` header;
  launch.php was removed in Moodle 5.0). Because the key is IP-bound, it must be redeemed from
  the same public IP that generated the QR code (e.g. the same home WLAN/NAT; a phone on mobile
  data will not match — see MDL-71907). Keys are PARAM_ALPHANUMEXT, so `-` and `_` are valid key
  characters and must not be truncated when parsing the link.
- The wstoken is obtained **only via the QR code**, fully automatically — there is no QR text
  field anymore. The GUI's wstoken section has three actions:
  - **Fetch QR from profile & redeem** (also runs automatically once after a successful cookie
    check when no wstoken is stored yet): with the `MoodleSession` cookie, `GET /user/profile.php`
    returns the profile HTML in which Moodle embeds the mobile-app QR code server-side as
    `<div id="qrcode"><img src="data:image/png;base64,…">` (a data URI inside the single page
    response — there is no separate QR endpoint, and a GET needs no sesskey).
    `fetch_profile_qr_data_uri()` extracts the base64 image (data URI; if a Moodle version links
    the QR image instead, it is downloaded with the session cookie; non-raster media types such as
    SVG are rejected with `unsupported_image`), `decode_qr_image()` decodes it with **zxing-cpp**
    as the primary decoder (Moodle ships the profile QR as a palette PNG with a transparent
    background — index 0 = white + tRNS — which OpenCV's detector fails on; needs
    `pip install zxing-cpp numpy`), Pillow normalizes the image to RGB first, and OpenCV
    (`opencv-python-headless`, color/gray/alpha-composited/upscale/Otsu/inverted +
    `detectAndDecodeMulti`) plus optional `pyzbar` serve as fallbacks; on failure the raw image is
    saved under `Cache/`, mode `0600`, for manual inspection, and
    `redeem_profile_qr_login()` redeems the decoded `moodlemobile://…?qrlogin=…&userid=…` link via
    `exchange_qr_login()` (AJAX function first, launch.php fallback). Because that key was created
    by this PC's own profile request, redeeming from the same PC always satisfies the IP binding. The decoded link's host is checked against the
    configured Moodle origin. The profile QR expires after ~10 minutes; redeem promptly.
  - **Verify** re-checks the stored token via `core_webservice_get_site_info` and shows user,
    userid, site name and the number of available web-service functions (`_apply_ws_site_info()`).
  - **Remove** deletes the stored token (`_clear_saved_wstoken()`).
- The returned `wstoken` is stored encrypted in `Config/wstoken.json` because it is a password
  equivalent. AES-256-GCM protects the file; the random encryption key is kept in the OS credential
  store (Windows Credential Manager, macOS Keychain, or Linux Secret Service/KWallet). It is loaded
  again on startup and validated once via `core_webservice_get_site_info`; it is never logged or
  displayed. Legacy home-directory token files are migrated on startup.
- `moodle_ws(wsfunction, **kwargs)` then performs all REST calls against
  `/webservice/rest/server.php` with `wstoken`, `wsfunction` and `moodlewsrestformat=json` —
  no `MoodleSession` cookie is sent on these requests.

Web-service functions used: `core_webservice_get_site_info`, `core_enrol_get_users_courses`,
`core_course_get_contents`, `mod_folder_get_folders_by_courses`, `core_calendar_get_calendar_events`,
`core_calendar_create_calendar_events`, `core_calendar_update_calendar_events`,
`core_calendar_delete_calendar_events`, `mod_assign_get_assignments`,
`mod_assign_get_submission_status`, `mod_assign_save_submission`, `core_files_get_files`,
`core_user_get_private_files_info`, `core_user_add_user_private_files`,
`core_user_get_user_preferences`, `core_files_delete_draft_files`,
`core_calendar_get_calendar_export_token`.

File downloads append/replace `?token=<wstoken>` on the `fileurl`s delivered by
`core_course_get_contents` (or on `/pluginfile.php/…` URLs directly); module links
(`/mod/…/view.php?id=…`) are resolved to their `pluginfile.php` file URL first. Assignment draft
uploads go through `/webservice/upload.php?token=…` plus `mod_assign_save_submission`.

Error handling:

- Rejected `qrlogin` key (`invalidkey`): the key is single-use, expires after a few minutes, and is
  bound to the public IP of the device that generated the QR code. Generate a fresh QR login in the
  app, paste it immediately (redemption runs automatically), with both devices on the same public
  IP / WLAN, and never retry the same link. The error message includes the HTTP status and a
  redacted redirect target for diagnosis; the key itself is never logged.
- `invalidtoken`: the wstoken was revoked (app sign-out, admin) or the Moodle password changed.
  The saved token is cleared automatically; sign in once more (QR or password) to get a new one.
- Web services disabled on the instance: `moodle_ws()` raises `webservices_disabled`; only the
  `MoodleSession` cookie sign-in works then.

When a `wstoken` is set, the course/file/calendar/assignment tools use the REST path above; with only
a cookie set, the session-based HTML/AJAX path below is used.

## Automatic sesskey retrieval

`_extract_sesskey()` reads the session key from Moodle page HTML.

It first looks for the JSON configuration:

```javascript
M.cfg = {"sesskey": "<value>", ...};
```

It also supports the alternate JavaScript assignment:

```javascript
M.cfg.sesskey = "<value>";
```

The extraction is performed from a page that has already been requested with the authenticated
session. A missing key is treated as an error rather than guessed or generated.

The key is session-bound and must not be exposed, logged, reused after a session expires, or
stored for later use. The implementation obtains it only as needed for the current request.

## Calendar requests

The `MoodleClient.moodle_call()` method:

1. Creates a requests session containing the current `MoodleSession` cookie.
2. Requests `/my/`.
3. Extracts the current `sesskey`.
4. POSTs Moodle AJAX calls to `/lib/ajax/service.php?sesskey=<sesskey>`.

Calendar reads use Moodle AJAX functions such as:

- `core_calendar_get_calendar_monthly_view`
- `core_calendar_get_calendar_event_by_id`
- `core_calendar_get_timestamps`

Calendar deletes use the session-based calendar AJAX endpoint.

Calendar create and update operations open Moodle's real `/calendar/event.php` form instead of
calling REST-only external-service functions. `_moodle_form_values()` parses the form, verifies
that Moodle included a hidden `sesskey`, applies the requested values, and POSTs the form back to
Moodle's same-origin calendar form endpoint.

This means create/update does not generate a fake key or remove CSRF validation. It copies the
key Moodle put in the form and submits the form with the existing session cookie.

## Assignment uploads

`upload_assignment_file()` no longer uses a web-service token or `/webservice/upload.php`.
It follows Moodle's browser-oriented assignment submission flow:

1. Load `/mod/assign/view.php?id=<module_id>` with the session cookie.
2. Confirm that the user may open the assignment and inspect existing submission files.
3. Load `/mod/assign/view.php?id=<module_id>&action=editsubmission`.
4. Extract the current page's `sesskey`.
5. Parse the assignment form and locate `files_filemanager`.
6. Read the file-manager configuration from the page.
7. Obtain the Moodle upload repository ID, context ID, draft-item ID, and file limits.
8. POST the file to `/repository/repository_ajax.php` with:
   - The session cookie.
   - The page-issued `sesskey`.
   - The upload repository ID.
   - The Moodle context and draft-area IDs.
9. POST the assignment submission form back to Moodle with the updated draft-area value.
10. Treat the operation as a saved draft only.

The tool never calls Moodle's `submit_for_grading` operation and does not submit the assignment.

When `replace_existing=true`, existing files are removed from the Moodle draft area first through
`/repository/draftfiles_ajax.php`, again using the session cookie and `sesskey`.

## Search, "My files" and calendar URL import/export

All of these tools are wstoken/REST-only like the rest.

- `search(query, course_id=None, max_results=50)` scans the enrolled courses
  (`core_enrol_get_users_courses` + `core_course_get_contents`) and matches the query
  case-insensitively against course names, section titles/summaries, activity names and
  descriptions, and file names inside activities/folders. Results carry the
  `course_module_id` (`module_id`) so the agent can open a hit with
  `download_file` / `read_file_text` / `list_folder_files`.
- "My files" is the user's private files area (`component='user'`, `filearea='private'`,
  `itemid=0` in the user context):
  - The user context id is resolved once and cached in `State.user_context_id`: from
    `core_webservice_get_site_info` (`usercontextid`, when the Moodle version exposes it),
    from `core_user_get_private_files_info` when it carries a context id, and as a last
    resort from a probe upload to `/webservice/upload.php` (the draft area lives in the
    same user context; the probe draft file is deleted again via
    `core_files_delete_draft_files`).
  - `list_my_files` reads directories with `core_files_get_files` (optionally recursive,
    bounded). Current Moodle wraps the listing in `{"files": [...]}`; older versions
    returned a bare array — both shapes are accepted. File `url`s get the wstoken
    appended like other file URLs.
  - `upload_my_file` uploads to the draft area via `/webservice/upload.php?token=…` and
    moves the file into the private area with `core_user_add_user_private_files`
    (Moodle enforces the user quota there; direct uploads into the private area are no
    longer supported by Moodle).
  - `my_files_storage` uses `core_user_get_private_files_info` (file/folder counts, used
    bytes) and the `userquota` user preference via `core_user_get_user_preferences` for the
    quota when the site exposes it.
  - `remove_my_file` locates the entry via `core_files_get_files` and tries
    `core_files_delete_files`; stock Moodle only deletes draft areas via web services, so
    on a stock site the tool returns an `unsupported` error and the file must be removed in
    the Moodle web UI.
- Calendar URL actions work on plain iCalendar (RFC 5545) data, because Moodle exposes no
  subscription/import/export web-service functions:
  - `import_calendar_from_url(url, ...)` fetches a remote `.ics` over HTTPS **without any
    Moodle credentials**, parses the VEVENTs (line unfolding, escapes, `DTSTART`/`DTEND`/
    `DURATION`, `TZID` via `zoneinfo`, UTC `Z`, floating = local, `VALUE=DATE`, cancelled
    events skipped), skips events that already exist (same name + start) and creates the
    rest in batches through `core_calendar_create_calendar_events` as user events (or
    course events when `courseid` is given).
  - `export_calendar_ics(...)` renders the events from `core_calendar_get_calendar_events`
    as a folded/escaped VCALENDAR (optionally saved to disk).
  - `get_calendar_export_url(...)` builds Moodle's native subscription URL exactly like
    the export page does (`/calendar/export_execute.php?userid=…&authtoken=…&preset_what=…
    &preset_time=…`). The authtoken comes from `core_calendar_get_calendar_export_token`
    (the permanent calendar access token; user preferences are only a fallback for older
    Moodle versions), and the URL is verified with a credential-free GET. `preset_time`
    supports `thisweek`/`thismonth`/`monthnext`/`recentupcoming`/`custom` (`custom` adds
    `timeperiodstart`/`timeperiodend`; passing `start`/`end` implies `custom`). When the
    site does not expose the token at all, the MCP server hosts the export itself: an
    ASGI wrapper serves the current calendar at `GET /calendar.ics` (regenerated on
    request, at most once per minute; stale copy served if Moodle is unreachable) and the
    tool returns that URL — using the LAN IP when the server is bound to 0.0.0.0 (network
    access enabled), else 127.0.0.1. `export_calendar_ics` also refreshes this served
    copy. Anyone who can reach the URL can read the calendar events.

## How browser sign-in works

The GUI can open a temporary headed Chromium browser and navigate to Moodle's Microsoft
authentication route. Playwright:

1. Creates a temporary browser context.
2. Optionally restores an existing Moodle session cookie.
3. Watches for Moodle's authenticated user state.
4. Copies the `MoodleSession` cookie from the Moodle origin.
5. Returns that cookie to the GUI.

This is session reuse, not credential capture or password handling. The browser may perform
Microsoft sign-in normally, and Moodle remains responsible for issuing the session and sesskey.

## Security boundaries

- Requests are constrained to the configured Moodle origin.
- Session cookies are not forwarded to external hosts; wstoken requests send no cookie at all.
- Redirect targets are checked before cross-site access (QR-login redemption never follows the
  `moodlemobile://` redirect — the token is only read from the `Location` header).
- State-changing operations require Moodle-issued keys and normal Moodle permissions.
- The session key is parsed and sent internally.
- The wstoken ciphertext is stored in `Config/wstoken.json`; its random AES-256-GCM key is stored
  separately in the operating system's credential store. There is no plaintext or weak-crypto
  fallback: if a supported secure credential store is unavailable, the token is not persisted.
  Legacy plaintext and device-MAC-encrypted files are read for migration and rewritten using the
  OS-protected key. The token is never logged, displayed, or sent to non-Moodle hosts.
- HTTP 401, login redirects, missing keys, `invalidkey`/`invalidtoken`, unexpected redirects, and
  Moodle permission errors are surfaced to the caller.

## MCP-facing behavior

MCP tools and MCP clients do not need sesskey arguments. The relevant calendar and upload tools
remain scoped to the current signed-in session.

The session cookie must still be refreshed when it expires. The UI asks for a new cookie or browser
sign-in then. The wstoken does not expire on its own; it only becomes invalid when revoked or when
the Moodle password changes, in which case the QR login is repeated once.

## Validation status

The session-key extraction, calendar session AJAX calls, calendar form submission, and assignment
file flow have unit-level mocked coverage where tests exist. Assignment uploading and form field
names have not yet been validated against a live Moodle account or a live assignment page.

The live-site assumptions that require verification are:

- The exact assignment form field name and submit button.
- The shape of `M.form_filemanager.init(...)` in the live Moodle version.
- The repository ID and context data exposed by the live file manager.
- The repository upload JSON response.
- The assignment form redirect behavior after saving a draft.
- Whether `replace_existing=true` correctly removes all existing draft files.

## Maintenance guidance

If Moodle changes the HTML or JavaScript shape, first update:

- `_extract_sesskey()` for key extraction.
- `_moodle_form_values()` for form field parsing.
- `_moodle_form_submitter()` for assignment save-button detection.
- `_find_filemanager_config()` for file-manager configuration extraction.
- `_moodle_context_id()` for context extraction.
- `_assignment_draft_request()` for draft-file AJAX behavior.

Do not solve a Moodle HTML/API change by inventing or disabling a sesskey. Preserve the session
cookie, obtain the current key from Moodle, and submit only same-origin requests.
