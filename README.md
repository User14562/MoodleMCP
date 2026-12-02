# Moodle MCP Server

A tiny [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) server that lets an AI agent
list your Moodle courses, browse the folders/files inside a course, and download files.

It reuses your existing browser login session (the `MoodleSession` cookie you get after signing in
through Microsoft), so no separate login code is needed. The server runs locally and exposes an MCP
endpoint that any MCP client (Claude Desktop, Cursor, etc.) can connect to.

## Requirements

- Python 3.11+
- `tkinter` (the GUI) — on Debian/Ubuntu install the `python3-tk` system package
- The dependencies in `requirements.txt`:

  ```bash
  pip install -r requirements.txt
  ```

## Usage

Run the script:

```bash
python moodle_mcp_server.py
```

Prebuilt Windows and macOS downloads are available on the
[GitHub Releases page](https://github.com/User14562/MoodleMCP/releases). Choose the macOS DMG
matching your Mac's processor (Apple Silicon or Intel). These builds are unsigned; macOS may
require opening the app via Finder's **Open** command the first time.

The small GUI window opens. Sign in with Microsoft in the temporary browser window to import your
Moodle session automatically. Alternatively, paste your `MoodleSession` cookie — either the full
`MoodleSession=abc123` pair or just the raw value (`abc123`). The session is checked automatically.

As an additional sign-in method there is a **web-service token (wstoken)** section — no text field,
no manual copying. The wstoken is obtained only via the QR code:

- Click **Fetch QR from profile & redeem** (or let it run automatically once after a successful
  cookie/browser sign-in when no wstoken is stored yet). With the session cookie, the server reads
  the mobile-app QR code that Moodle embeds in your profile page (`/user/profile.php`,
  `<div id="qrcode">` with a `data:image/png;base64,…` image — one GET, no sesskey needed),
  decodes it (needs `zxing-cpp` + `numpy`; `opencv-python-headless` works as a fallback), and
  redeems the contained `qrlogin` key
  once via the `tool_mobile_get_tokens_for_qr_login` AJAX web-service call
  (`POST /lib/ajax/service.php`, MoodleMobile user agent; on old Moodle versions via the legacy
  `admin/tool/mobile/launch.php` redirect). The key was created from this PC's IP, so the IP
  check always matches.
- The section shows the token status: **Verify** re-checks it via `core_webservice_get_site_info`
  and displays user, userid, site name and the number of available web-service functions;
  **Remove** deletes the stored token.
- The resulting `wstoken` is stored in `~/.moodle_mcp_wstoken.json` (mode `0600`) and reused on
  every start — no re-login until the token is revoked (or the password changes; then fetch the QR
  once more). When a wstoken is set, the tools use Moodle's REST web services
  (`/webservice/rest/server.php`) with the token instead of the session cookie.

QR keys are single-use and expire after a few minutes. A rejected key shows up as `invalidkey` with
the HTTP status and a redacted server message in the log.

Once the cookie is valid, select a port from 8765-8775 (8765 by default) and click **Start server**.
The endpoint is shown in the window; use **Copy endpoint** to copy it for your MCP client:

```
http://127.0.0.1:8765/mcp
```

Any MCP client can now connect to that URL. Click **Stop server** (or close the window) to shut it down.

### MCP tools

The server exposes course/file browsing, assignment, upload, and calendar tools to
the connected AI agent:

- `list_courses()` — list all Moodle courses visible to you (returns id + name + `teachers`:
  the course teachers, i.e. enrolled users with a non-student role — so courses are also
  findable by teacher name, e.g. `search("Carbone")`). Call this first.
- `list_course_sections(course_id)` — list the sections (folders) of a course.
- `list_section_files(course_id, section_id)` — list the files inside one section. Modules with
  `modtype="folder"` are sub-folders. Each file entry includes the upload metadata from Moodle:
  `timecreated`/`timemodified` (unix epoch and `*_iso` ISO-8601 UTC), `author`/`uploaded_by`
  (who uploaded the file), `filesize` and `mimetype`.
- `list_folder_files(module_id)` — list the files inside a sub-folder (pass the `course_module_id`
  from `list_section_files`), likewise with `timemodified`/`author`/`uploaded_by` per file.
- `get_assignment_details(module_id)` — assignment instructions, files (with upload metadata),
  status, the course `participants` list, and your own `submissions` with the uploaded files
  (other participants' submissions are not exposed to student tokens).
- `download_file(url, save_dir="", filename="")` — download a file to disk (a module link or a direct
  `pluginfile.php` URL both work). `save_dir` is created if it does not exist; defaults to the current
  working directory.
- `get_calendar_events(start="", end="", courseid=None, eventtype=None, eventids=None, query=None)` —
  find calendar events by date range and optional filters.
- `create_calendar_event(...)`, `update_calendar_event(...)`, and `delete_calendar_event(eventid)` —
  manage Moodle calendar events. Confirm with the user before deleting an event.

- `import_calendar_from_url(url, courseid=None, max_events=500)` — import events from a remote
  `.ics` URL (fetched without Moodle credentials; events that already exist with the same
  name/start are skipped). `export_calendar_ics(start, end, courseid, save_dir, filename)` —
  download the calendar as an RFC 5545 `.ics` file. `get_calendar_export_url(preset_what,
  preset_time, start=None, end=None)` — an iCal subscription URL: Moodle's native export
  URL when the site exposes the export token via web services, otherwise a URL served by
  this MCP server itself (`http://<host>:<port>/calendar.ics`, refreshed on request at
  most once per minute; `start`/`end` choose its range, default 90 days back through 365
  days ahead). The native URL is built exactly like the Moodle export page does
  (`/calendar/export_execute.php?userid=…&authtoken=…&preset_what=…&preset_time=…`, token
  from `core_calendar_get_calendar_export_token`; `preset_time` also supports `monthnext`
  and `custom`, the latter with `start`/`end`). Anyone with the URL can read the calendar.

- `search(query, course_id=None, max_results=50)` — full-text search across your enrolled
  courses: course names, course teacher names, section titles/summaries, activity
  names/descriptions and file names.

- `list_my_files(path="/", recursive=False)` — list files/folders in the "My files" private
  area. `my_files_storage()` — file/folder counts and used bytes (plus quota when exposed).
  `upload_my_file(file_path, path="/", filename="")` — upload a local file into My files
  (draft upload, then moved into the private area; Moodle enforces the quota).
  `remove_my_file(path)` — remove a file (confirm with the user first; stock Moodle web
  services cannot delete private files, so this reports that and the file has to be removed
  in the Moodle UI).

A typical workflow for the agent: `list_courses` → `list_course_sections` → `list_section_files`
→ (optionally `list_folder_files`) → `download_file`.

Calendar tools are part of the same Streamable HTTP MCP server at `http://127.0.0.1:8765/mcp`.
Use the existing `list_courses()` tool to find course ids. Calendar tools and assignment uploads use
the active Moodle session cookie and Moodle's normal permission checks; they do not require a
web-service token or manually supplied session key. Moodle's session key is fetched automatically
for requests that require it. Uploads save a draft only and never submit it for grading.
Calendar date/time arguments require an ISO-8601 timezone offset and minute precision, for example
`2026-11-27T14:00:00+01:00`. Calendar event repeats are weekly.

## Notes

- The session cookie is stored in memory only and is never written to disk. The wstoken (QR login)
  is a password equivalent: it is stored only in `~/.moodle_mcp_wstoken.json` with mode `0600`, is
  never logged or displayed, and can be removed with the **Forget** button.
- If a tool returns `{"error": ...}` with a 'Not authenticated' / HTTP 401 message, the cookie has
  expired — paste a fresh one into the window. With wstoken sign-in, an `invalidtoken` error means
  the token was revoked (or the password changed) — sign in via the QR code once more.
