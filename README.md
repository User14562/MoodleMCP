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

The small GUI window opens. Sign in with Microsoft in the temporary browser window to import your
Moodle session automatically. Alternatively, paste your `MoodleSession` cookie — either the full
`MoodleSession=abc123` pair or just the raw value (`abc123`). The session is checked automatically.

As an additional sign-in method, paste the QR login link from the Moodle app
(`moodlemobile://https://moodle-hnbk.de?qrlogin=…&userid=…`) into the wstoken field — it is shown in
plain text and redeemed **automatically**, like the cookie check. The one-time `qrlogin` key is
exchanged once via `admin/tool/mobile/launch.php` for a durable web-service token (`wstoken`), which
is stored in `~/.moodle_mcp_wstoken.json` (mode `0600`) and reused on every start — no browser login
and no re-login until the token is revoked. The wstoken is obtained only via the QR code. When a
wstoken is set, the tools use Moodle's REST web services (`/webservice/rest/server.php`) with the
token instead of the session cookie.

QR keys are single-use, expire after a few minutes, and are bound to the public IP of the device that
generated the QR code — so paste a fresh QR link immediately, with both devices on the same network
(same public IP / same WLAN). A rejected key shows up as `invalidkey` with the HTTP status and a
redacted server message in the log.

Once the cookie is valid, select a port from 8765-8775 (8765 by default) and click **Start server**.
The endpoint is shown in the window; use **Copy endpoint** to copy it for your MCP client:

```
http://127.0.0.1:8765/mcp
```

Any MCP client can now connect to that URL. Click **Stop server** (or close the window) to shut it down.

### MCP tools

The server exposes course/file browsing, assignment, upload, and calendar tools to
the connected AI agent:

- `list_courses()` — list all Moodle courses visible to you (returns id + name). Call this first.
- `list_course_sections(course_id)` — list the sections (folders) of a course.
- `list_section_files(course_id, section_id)` — list the files inside one section. Modules with
  `modtype="folder"` are sub-folders.
- `list_folder_files(module_id)` — list the files inside a sub-folder (pass the `course_module_id`
  from `list_section_files`).
- `download_file(url, save_dir="", filename="")` — download a file to disk (a module link or a direct
  `pluginfile.php` URL both work). `save_dir` is created if it does not exist; defaults to the current
  working directory.
- `get_calendar_events(start="", end="", courseid=None, eventtype=None, eventids=None, query=None)` —
  find calendar events by date range and optional filters.
- `create_calendar_event(...)`, `update_calendar_event(...)`, and `delete_calendar_event(eventid)` —
  manage Moodle calendar events. Confirm with the user before deleting an event.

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
