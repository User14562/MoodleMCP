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

The small GUI window opens. In the cookie field, paste your `MoodleSession` cookie — either the full
`MoodleSession=abc123` pair or just the raw value (`abc123`). Click **Paste from clipboard** to grab it
from the clipboard, then click **Check** to verify the cookie against the Moodle dashboard.

Once the cookie is valid, click **Start server**. The server starts on `127.0.0.1:8765` and the
endpoint is shown in the window:

```
http://127.0.0.1:8765/mcp
```

Any MCP client can now connect to that URL. Click **Stop server** (or close the window) to shut it down.

### MCP tools

The server exposes five tools to the connected AI agent:

- `list_courses()` — list all Moodle courses visible to you (returns id + name). Call this first.
- `list_course_sections(course_id)` — list the sections (folders) of a course.
- `list_section_files(course_id, section_id)` — list the files inside one section. Modules with
  `modtype="folder"` are sub-folders.
- `list_folder_files(module_id)` — list the files inside a sub-folder (pass the `course_module_id`
  from `list_section_files`).
- `download_file(url, save_dir="", filename="")` — download a file to disk (a module link or a direct
  `pluginfile.php` URL both work). `save_dir` is created if it does not exist; defaults to the current
  working directory.

A typical workflow for the agent: `list_courses` → `list_course_sections` → `list_section_files`
→ (optionally `list_folder_files`) → `download_file`.

## Moodle calendar MCP server (stdio)

The separate `moodle_calendar_mcp_server.py` entry point provides exactly five calendar tools:
`list_courses`, `get_calendar_events`, `create_calendar_event`, `update_calendar_event`, and
`delete_calendar_event`. It uses Moodle's REST web services and the MCP stdio transport; the
existing GUI-based course/file server remains unchanged.

Configure the Moodle web-service credentials in the environment before starting the server:

```powershell
$env:MOODLE_URL = "https://moodle.example.org"
$env:MOODLE_TOKEN = "your-web-service-token"
python moodle_calendar_mcp_server.py
```

`MOODLE_WS_FORMAT` is optional and defaults to `json`. Add this script as an MCP stdio server in
your MCP client, passing `MOODLE_URL` and `MOODLE_TOKEN` in that client's environment configuration.
All calendar date/time arguments require an ISO-8601 timezone offset, for example
`2026-11-27T14:00:00+01:00`.

## Notes

- The session cookie is stored in memory only and is never written to disk.
- If a tool returns `{"error": ...}` with a 'Not authenticated' / HTTP 401 message, the cookie has
  expired — paste a fresh one into the window and click **Check**.
