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

Prebuilt executables are available on the
[GitHub Releases page](https://github.com/User14562/MoodleMCP/releases). Windows may show a
SmartScreen warning because the executable is unsigned. The executables include Chromium for
browser sign-in.

On macOS, download `MoodleMCP-macos.dmg`, open it, and drag **MoodleMCP** onto the
**Applications** folder in the window that opens. Because the app is unsigned, the first launch
is blocked by Gatekeeper: right-click the app in Applications and choose **Open** (or run
`xattr -dr com.apple.quarantine /Applications/MoodleMCP.app` in Terminal) once.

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
- The resulting `wstoken` is stored encrypted in `Config/wstoken.json` and reused on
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

On first start, MoodleMCP creates `Cache/` and `Config/` beside the source project
or executable. Both folders are excluded from Git. The local search index, OCR models,
and temporary application files go in `Cache/`; settings and the encrypted token go in
`Config/`. The selected port, network-access toggle, and auto-start toggle are saved
automatically. Existing local token and index data are migrated where possible. The
token's AES key is kept in the operating system's credential store.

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
  (who uploaded the file), `filesize` and `mimetype`. Activity modules (e.g. `modtype="quiz"` or
  `"chat"`) may include an `instance` field — the activity's instance id (quiz id, chat id, …)
  used by the corresponding activity tools such as `quiz_info` or `chat_login`.
- `list_folder_files(module_id)` — list the files inside a sub-folder (pass the `course_module_id`
  from `list_section_files`), likewise with `timemodified`/`author`/`uploaded_by` per file.
- `get_assignment_details(module_id)` — assignment instructions, files (with upload metadata),
  status, the course `participants` list, and your own `submissions` with the uploaded files
  (other participants' submissions are not exposed to student tokens).
- `download_file(url, save_dir="", filename="")` — download a file to disk (a module link or a direct
  `pluginfile.php` URL both work). The URL must use HTTPS on the configured Moodle site; other hosts
  are rejected. `save_dir` is created if it does not exist; defaults to the current working directory.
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

- `search(query, course_id=None, max_results=50, include_file_content=False, max_files=25)` —
  full-text search across your enrolled courses: course names, course teacher names, section
  titles/summaries, activity names/descriptions and file names. With `include_file_content=true`
  the extracted TEXT of the course files (PDF/DOC/DOCX/PPTX/XLSX/ODT/HTML/TXT, images via OCR) is
  searched too — fast via the local index when it is filled, otherwise up to `max_files` files
  are downloaded and scanned directly.
- `build_index(course_id=None, max_files=400, force=False)` — build/update the local semantic
  index (`Cache/index.sqlite3`) of all course file texts (chunked, hashed embeddings +
  BM25; incremental, unchanged files are skipped). `index_status()` — counts and per-course
  coverage. `semantic_search(query, course_id=None, top_k=10, min_score=0.05)` — meaning-based
  search over the index (embedding cosine + BM25 blend, no external API needed).
- `read_file_text(url, max_chars=30000, module_id=None)` — extract readable text from a Moodle
  file in memory (TXT/HTML/DOC/DOCX/PPTX/XLSX/ODT/PDF/images). Scanned PDFs and images without a text
  layer are OCR'd automatically (300 dpi; Tesseract engine when installed, otherwise pure-Python
  EasyOCR — `pip install easyocr torch`, models download on first use). `convert_file_to_pdf(url, save_dir="",
  filename="", module_id=None)` — download a file and convert it to PDF (DOCX etc. via
  LibreOffice headless; PDFs are saved as-is).
- `list_books(course_id=None)`, `list_book_chapters(module_id)`, `get_book_chapter(module_id,
  chapter_id, max_chars=100000)`, `search_book(module_id, query, max_results=30)` — read Moodle
  book activities (modtype_book): chapter list, single chapter text, full-book search.
- `list_publications(course_id=None)`, `get_publication_files(module_id, student_name)` — read a
  publication activity's (modtype_publication) submission files of a named student with full
  file info (the student name is resolved to the Moodle user id first), and
  `list_publication_submitters(module_id, max_users=100)` — who has files. Publications are
  read-only via the wstoken: the plugin exposes no save web service, so students upload in the
  Moodle web UI.

- `list_my_files(path="/", recursive=False)` — list files/folders in the "My files" private
  area. `my_files_storage()` — file/folder counts and used bytes (plus quota when exposed).
  `upload_my_file(file_path, path="/", filename="")` — upload a local file into My files
  (draft upload, then moved into the private area; Moodle enforces the quota).
  `remove_my_file(path)` — remove a file (confirm with the user first; stock Moodle web
  services cannot delete private files, so this reports that and the file has to be removed
  in the Moodle UI).
- `profile_get(user_id=0)` — read your own profile (default) or another profile visible to your
  Moodle account. `profile_search(query, limit=20)` — search profiles visible through Moodle's
  user directory. Both use Moodle web services and respect its visibility permissions.
  `profile_update(fields={...})` — update supported fields on your own profile only, using the
  wstoken. Moodle's `core_user_update_users` requires the token's account to have the
  `moodle/user:update` capability; Moodle enforces its supported fields and validation. Custom
  profile fields can be passed as a `customfields` map, and `picture_file_path` uploads a new
  profile image. `profile_update_preferences(preferences, emailstop=None)` updates only your own
  user preferences through Moodle's dedicated web service; use `null` to remove a preference.
  Moodle's standard token API does not expose every edit-profile control (for example, some
  website/instant-messaging fields); those require a site-specific web service.
- `notifications_list(query="", read="all", limit=20, offset=0)` — list your system notifications,
  optionally filter by read status (`all`, `read`, or `unread`) and search their subject/body.
  Text search applies to the fetched page. `notifications_mark_read(notificationid)` marks one
  notification as read. Moodle does not expose a supported web-service function to delete system
  notifications, so they cannot be deleted through these tools.
- Quiz tools:
  Preferred high-level workflow: `quiz_open(quizid=None, attemptid=None)` opens or starts
  an attempt and returns compact questions without raw HTML. `quiz_set_answer(attemptid,
  slot, answer)` accepts simple structures such as `{"type":"code","value":"..."}`,
  `{"type":"text","value":"..."}`, `{"type":"number","value":42}`,
  `{"type":"choice","value":"A"}`, `{"type":"choices","values":["A","C"]}` or
  `{"fields":[{"name":"q1:1_answer","value":"..."}]}`.
  `quiz_check(attemptid)` checks answers with `finishattempt=false`.
  `quiz_feedback(attemptid)` and `quiz_review(attemptid)` return compact feedback.
  `quiz_submit(attemptid, confirm=true)` is the explicit final submission action.

  Low-level tools remain available:
  `quiz_info(quizid)` and `quiz_list_attempts(quizid)` inspect access and attempts.
  `quiz_start_attempt(quizid)` starts a new attempt.
  `quiz_get_attempt_access_information(quizid)`, `quiz_get_attempt_data(attemptid, page=0)`
  and `quiz_get_attempt_summary(attemptid)` inspect and read a running attempt.
  `quiz_get_answer_fields(attemptid, page=0)` extracts exact Moodle answer names and
  choices from text, numeric, choice, multi-choice, dropdown, textarea, cloze,
  CodeRunner and other HTML-form-based question types.
  `quiz_save_attempt(quizid, attemptid, data)` saves answer fields without submitting.
  `quiz_save_answers(quizid, attemptid, answers)` is the generic answer adapter for
  text-based and choice-based question types.
  `quiz_check_answer(attemptid, data)` checks/performs per-question grading with
  `finishattempt=false`, so the overall attempt stays open.
  `quiz_get_attempt_feedback(attemptid, page=0)` reads the current question feedback
  while an attempt is running.
  `quiz_get_attempt_review(attemptid, page=0)` reviews a finished attempt.
  `quiz_finish_attempt(...)` and `quiz_submit_attempt(...)` submit for grading; both
  call Moodle with `finishattempt=true` and require `confirm=true`.

  For `quizid`, use the Moodle quiz instance id (the `instance` field from
  `core_course_get_contents` / course listings), not the course-module `id` from the
  `/mod/quiz/view.php?id=...` URL. Answer fields from `quiz_get_attempt_data` must be
  passed to `quiz_save_attempt` with their exact Moodle field names.

A typical workflow for the agent: `list_courses` → `list_course_sections` → `list_section_files`
→ (optionally `list_folder_files`) → `download_file`.

Calendar tools are part of the same Streamable HTTP MCP server at `http://127.0.0.1:8765/mcp`.
Use the existing `list_courses()` tool to find course ids. Calendar tools and assignment uploads use
the active Moodle session cookie and Moodle's normal permission checks; they do not require a
web-service token or manually supplied session key. Moodle's session key is fetched automatically
for requests that require it. Uploads save a draft via the wstoken; `upload_assignment_file(..., submit_for_grading=true)`
additionally submits the draft for grading (mod_assign_submit_for_grading). Pass `url=...`
instead of `file_path=...` to submit a link: the server converts it automatically into a small
HTML file that opens the URL (meta refresh + JS redirect + clickable link) and uploads that
HTML file as the submission.
Calendar date/time arguments require an ISO-8601 timezone offset and minute precision, for example
`2026-11-27T14:00:00+01:00`. Calendar event repeats are weekly.

### MCP prompts

Besides tools, the server exposes MCP **prompts** (visible to the client via `prompts/list`, invoked
via `prompts/get`) — pre-built workflows that steer the agent through multi-step tasks:

- `klausur_zusammenfassung(topic, course_id=None)` — summarizes one topic of a Moodle course for an
  exam: searches for practice/old exams, solutions/grading rubrics, study notes/AI-assistant prompts,
  then all documents on the topic sorted by upload date (`timemodified`), and finally assesses the
  topic's progress in the course (what is covered early/late, gaps, open exam questions, study plan).
  `course_id` is the numeric id from `list_courses()`; omit it to let the agent pick the course.

The same guidance is also part of the server-level `instructions` sent to the client on connect.

## Notes

- The session cookie is stored in memory only and is never written to disk. The wstoken (QR login)
  is a password equivalent: its AES-256-GCM ciphertext is stored in `Config/wstoken.json`, while
  the encryption key is stored in the OS credential manager. It is never logged or displayed and
  can be removed with the **Forget** button.
- If a tool returns `{"error": ...}` with a 'Not authenticated' / HTTP 401 message, the cookie has
  expired — paste a fresh one into the window. With wstoken sign-in, an `invalidtoken` error means
  the token was revoked (or the password changed) — sign in via the QR code once more.
