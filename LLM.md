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

The GUI accepts one of:

- An existing `MoodleSession` cookie, in full `MoodleSession=<value>` form or as the raw value.
- A Microsoft browser sign-in session, from which Playwright copies the Moodle session cookie.

The cookie is stored in process memory in `State.cookie`. It is not written to disk. It is attached
to Moodle requests through `_session()` and `_headers()`.

The previous web-service-token field and token-import flow have been removed from the UI and code.
No `wstoken` or REST `/webservice/` upload flow is used by the current calendar or assignment
implementation.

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
- Session cookies are not forwarded to external hosts.
- Redirect targets are checked before cross-site access.
- State-changing operations require Moodle-issued keys and normal Moodle permissions.
- The session key is parsed and sent internally.
- No web-service token is stored or displayed.
- HTTP 401, login redirects, missing keys, unexpected redirects, and Moodle permission errors are
  surfaced to the caller.

## MCP-facing behavior

MCP tools and MCP clients do not need sesskey arguments. The relevant calendar and upload tools
remain scoped to the current signed-in session.

The session must still be refreshed when it expires. The UI asks for a new cookie or browser
sign-in; this is an authentication refresh, not a newly added token workflow.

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
