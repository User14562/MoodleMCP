# Moodle MCP Server

A local [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) server that gives an AI
agent direct access to your Moodle account: browse courses and files, search everything, read
documents, work through quizzes, manage your calendar, send messages, and more.

```
AI agent (Claude Desktop, Cursor, …)  ──MCP/HTTP──▶  MoodleMCP (local, port 8765)
                                                          │ wstoken / session cookie
                                                          ▼
                                                    your Moodle (moodle-hnbk.de …)
```

- One Streamable HTTP endpoint, default `http://127.0.0.1:8765/mcp` — connect any MCP client to it.
- A wide range of MCP tools covering courses, files, search, assignments, quizzes, calendar,
  messages, notifications, profile, private files, books, forums, wikis, chats and
  publications. (Updates are handled in the GUI, not via tools.)
- Authenticates with **your own** Moodle login — no separate credentials, no shared accounts.
  Moodle's server-side permissions apply to every call.
- Small Tkinter GUI for sign-in and server control; prebuilt Windows and macOS builds on
  [GitHub Releases](https://github.com/User14562/MoodleMCP/releases).

## Features at a glance

| Area | What you can do |
|---|---|
| Courses & files | List courses → sections → files/folders, download files, extract text from PDF/DOCX/PPTX/XLSX/ODT/HTML/TXT (OCR for scanned files/images), convert documents to PDF |
| Search | Full-text search over all courses — names, descriptions, file names **and file contents**; multi-word AND queries, ranked results, fast repeated searches via a short-lived server-side cache; optional local semantic index (BM25 + hashed embeddings, fully offline) |
| Assignments | Read instructions/rubrics/status, upload files or links as drafts, submit for grading |
| Quizzes | Full attempt workflow: open, set answers, check, feedback, review, submit |
| Calendar | List/create/update/delete events, import remote `.ics`, export `.ics` or get a subscription URL |
| Messages | List conversations and messages, send messages, list/mark-read system notifications |
| Profile & users | Read/search visible profiles, update your own profile and preferences |
| My files | List, upload and remove files in the private "My files" area |
| Activities | Books (chapters + full-text search), forums, wikis, chats, publication submissions |
| Self-update | The GUI checks GitHub at startup, auto-downloads new releases into `Cache/update/` and installs them on demand |

## Requirements

- Python 3.11+
- `tkinter` for the GUI — on Debian/Ubuntu install the system package `python3-tk`
- Python dependencies:

  ```bash
  pip install -r requirements.txt
  ```

Optional, auto-detected when present: `pypdf` (PDF text layer), Tesseract **or** EasyOCR
(`pip install easyocr torch`) for OCR of scans/images, LibreOffice (`soffice`) for DOCX→PDF
conversion, `zxing-cpp` + `numpy` (fallback: `opencv-python-headless`) for QR decoding.

## Quick start

```bash
git clone <this repo>
cd MoodleMCP
pip install -r requirements.txt
python moodle_mcp_server.py        # or: python -m moodle_mcp
```

1. The GUI window opens. Sign in — either let the temporary browser window do the Microsoft
   sign-in (the `MoodleSession` cookie is imported automatically), or paste your
   `MoodleSession` cookie (full `MoodleSession=abc123` pair or just the raw value).
2. After the cookie check, the server automatically fetches the mobile-app QR code from your
   Moodle profile page, decodes it and redeems it once — this produces the durable
   **web-service token (wstoken)** used by all REST-based tools. No manual copying involved.
3. Pick a port (8765–8775, default 8765) and click **Start server**. Use **Copy endpoint** to
   grab the URL.

Prebuilt executables are on the
[GitHub Releases page](https://github.com/User14562/MoodleMCP/releases) (Windows `.exe` with
bundled Chromium for browser sign-in, macOS `.dmg`). The builds are unsigned: Windows shows a
SmartScreen warning; on macOS right-click the app and choose **Open** once (or
`xattr -dr com.apple.quarantine /Applications/MoodleMCP.app`).

### Connect an MCP client

Add the endpoint to your client's MCP config (e.g. `.mcp.json`):

```json
{
  "mcpServers": {
    "moodle": {
      "url": "http://127.0.0.1:8765/mcp",
      "type": "http"
    }
  }
}
```

Any Streamable HTTP MCP client can connect. On `initialize`, the server sends workflow
`instructions`, and it exposes MCP **prompts** (see below). All ids passed to tools
(`course_id`, `section_id`, `module_id`, `eventid`, …) are the numeric ids returned by the
listing tools — never URLs or file paths.

## Authentication

Two layers, used side by side:

- **Session cookie** (`MoodleSession`) — kept in process memory only, never written to disk.
  Used for browser-session features (profile-page QR fetch, sesskey-backed pages).
- **Web-service token (wstoken)** — a durable password-equivalent token for Moodle's REST API
  (`/webservice/rest/server.php`). Obtained **only via QR login**: the server reads the QR code
  that Moodle embeds in your profile page (`/user/profile.php`, `<div id="qrcode">` with a
  base64 `data:image/png` image), decodes it, and redeems the contained one-time `qrlogin` key
  via the unauthenticated AJAX function `tool_mobile_get_tokens_for_qr_login`
  (`POST /lib/ajax/service.php` with a MoodleMobile user agent; legacy fallback:
  `admin/tool/mobile/launch.php` on Moodle < 3.9). Because the key is created from this PC's
  IP, the IP check always matches.

The wstoken is stored as AES-256-GCM ciphertext in `Config/wstoken.json`; the key lives in the
OS credential store. It is reused on every start — no re-login until it is revoked or the
Moodle password changes (then fetch the QR once more). The GUI shows token status (user,
userid, site, number of available web-service functions) with **Verify** and **Remove**.

QR keys are single-use and expire after a few minutes; a rejected key surfaces as `invalidkey`
with a redacted server message in the log.

If a tool returns `{"error": ...}` containing `invalidtoken`, re-do the QR sign-in. A
"Not authenticated" / HTTP 401 error means the cookie expired — sign in again.

## Tools

### Courses & files

- `list_courses()` — your enrolled courses (`id` + `name`); call this first.
- `list_course_sections(course_id)` — the sections of a course.
- `list_section_files(course_id, section_id)` — modules/files inside one section, each with
  `course_module_id`, `modtype`, upload metadata (`timemodified` + `_iso`, `author`,
  `filesize`, `mimetype`); activity modules also carry an `instance` field (e.g. quiz id).
  Modules with `modtype="folder"` are sub-folders.
- `list_folder_files(module_id)` — files inside a folder module.
- `download_file(module_id=…, save_dir=…, filename=…, url=…)` — save a file to disk
  (`save_dir` is created; only HTTPS URLs on the configured Moodle host are accepted).
  Prefer `module_id` (the numeric `course_module_id`); `url` works for folder files.
- `read_file_text(module_id=… / url=…, max_chars=30000)` — extract readable text in memory
  from TXT/HTML/DOC/DOCX/PPTX/XLSX/ODT/PDF; scans and images are OCR'd (300 dpi).
- `convert_file_to_pdf(module_id=… / url=…, save_dir=…)` — DOCX & friends → PDF via
  LibreOffice headless (docx2pdf fallback on Windows); PDFs are saved as-is.

### Search & local index

- `search(query, course_id=None, max_results=50, include_file_content=False, max_files=25)` —
  case-insensitive full-text search across your enrolled courses: course names, section
  titles/summaries, activity names/descriptions, file names — and with
  `include_file_content=true` the **global content search** over the extracted text inside
  files: it uses the local semantic index automatically (building a bounded index on first
  use when empty, then merging keyword-BM25 and embedding-cosine hits) and only scans files
  the index does not cover yet (bounded parallel download-scan, up to `max_files`). The
  result's `file_content_info` reports index usage, chunk count and scanned files.
  - Use 2–4 specific keywords: words are **AND-combined** (each must occur as a substring, so
    `Formel` also matches `Formelsammlung`); exact-phrase matches rank higher.
  - Results are **ranked best-first**: activity/file-name hits before course/section names,
    descriptions and file content.
  - The course structure is cached server-side for 5 minutes, so repeated searches and query
    variants are effectively instant. Narrow with `course_id=…` when you know the course.
- `build_index(course_id=None, max_files=400, force=False)` — build/update the local semantic
  index (`Cache/index.sqlite3`): downloads course files, extracts text, splits into chunks,
  stores hashed bag-of-words/bigram embeddings. Incremental — unchanged files are skipped.
  `search(include_file_content=true)` builds a bounded index automatically on first use;
  call `build_index` explicitly for full coverage of all courses.
- `index_status()` — file/chunk counts, per-course coverage, last build, db path.
- `semantic_search(query, course_id=None, top_k=10, min_score=0.05)` — meaning-based search
  over the index (embedding cosine + BM25 blend; purely local, no external API/key).

### Assignments

- `get_assignment_details(module_id)` — instructions, files, your submission status, rubric.
- `upload_assignment_file(module_id, file_path=… / url=…, replace_existing=False,
  submit_for_grading=False)` — upload a local file (or a link, converted to a small
  auto-redirect HTML file) as a draft; with `submit_for_grading=true` it is also submitted.

### Quizzes

High-level workflow (preferred):

- `quiz_open(quizid=None, attemptid=None)` — open/start an attempt, compact question view.
- `quiz_set_answer(attemptid, slot, answer)` — e.g. `{"type":"text","value":"…"}`,
  `{"type":"choice","value":"A"}`, `{"type":"choices","values":["A","C"]}`,
  `{"type":"number","value":42}`, `{"type":"code","value":"…"}`, or raw
  `{"fields":[{"name":"q1:1_answer","value":"…"}]}`.
- `quiz_check(attemptid)`, `quiz_feedback(attemptid)`, `quiz_review(attemptid)`.
- `quiz_submit(attemptid, confirm=true)` — final submission (requires `confirm=true`).

Low-level tools: `quiz_info`, `quiz_list_attempts`, `quiz_start_attempt`,
`quiz_get_attempt_access_information`, `quiz_get_attempt_data(attemptid, page=0)`,
`quiz_get_attempt_summary`, `quiz_get_answer_fields(attemptid, page=0)`,
`quiz_save_attempt`, `quiz_save_answers`, `quiz_check_answer`,
`quiz_get_attempt_feedback`, `quiz_get_attempt_review`, `quiz_finish_attempt`,
`quiz_submit_attempt` (both with `confirm=true`). Use the quiz **instance id** (`instance`
from the course listing), not the course-module id from `view.php?id=…` URLs.

### Calendar

- `get_calendar_events(start=None, end=None, courseid=None, eventtype=None, eventids=None,
  query=None)` — filter by ISO-8601 range (explicit timezone offset, e.g.
  `2026-11-27T14:00:00+01:00`), course, type or free text.
- `create_calendar_event(name, timestart, eventtype, description="", duration_minutes=0,
  courseid=None)`, `update_calendar_event(…)`, `delete_calendar_event(eventid)`
  (confirm with the user first).
- `import_calendar_from_url(url, courseid=None, max_events=500)` — import a remote `.ics`
  (duplicates by name+start are skipped). `export_calendar_ics(start, end, courseid,
  save_dir, filename)` — download your calendar as `.ics`.
  `get_calendar_export_url(preset_what="all", preset_time="recentupcoming", start=None,
  end=None)` — Moodle's native subscription URL when the site exposes the export token,
  otherwise a URL served by this server itself.

### Messages & notifications

- `messages_list_conversations(limit=20, offset=0)`, `messages_get(conversationid, limit=20)`.
- `messages_send(userid, message)` — send a message (find the `userid` via `profile_search`).
- `messages_mark_read(messageid)`, `messages_delete(conversationid, confirm=true)`.
- `notifications_list(query="", read="all", limit=20, offset=0)` — your system
  notifications, filterable by `read` = `all`/`read`/`unread` and searchable by text.
  `notifications_mark_read(notificationid)`. (Moodle exposes no delete for notifications.)

### Profile & users

- `profile_get(user_id=0)` — your own profile (default) or another visible profile.
- `profile_search(query, limit=20)` — search the visible user directory.
- `profile_update(fields={…}, picture_file_path="")` and
  `profile_update_preferences(preferences, …)` — update only your own profile/preferences
  (needs the account's `moodle/user:update` capability; Moodle validates fields).

### My files (private area)

- `list_my_files(path="/", recursive=False)`, `my_files_storage()`,
  `upload_my_file(file_path, path="/", filename="")`, `remove_my_file(path)`.

### Books, forums, wikis, chats, publications

- Books: `list_books(course_id=None)`, `list_book_chapters(module_id)`,
  `get_book_chapter(module_id, chapter_id, max_chars=100000)`,
  `search_book(module_id, query, max_results=30)`.
- Forums: `forum_info`, `forum_list_discussions`, `forum_get_posts`, `forum_get_post`,
  `forum_add_discussion`, `forum_reply(postid, subject, message)`, `forum_update_post`,
  `forum_delete_own_post`.
- Wikis: `wiki_list_pages`, `wiki_get_page`, `wiki_new_page`,
  `wiki_edit_page(pageid, content, section="")`.
- Chats: `chat_login(chatid)` → `chat_send(chatid, sid, message)`,
  `chat_get_messages(chatid, sid)`, `chat_get_sessions`, `chat_logout`.
- Publications (read-only via wstoken): `list_publications(course_id=None)`,
  `get_publication_files(module_id, student_name)`,
  `list_publication_submitters(module_id, max_users=100)`.

### Self-update (GUI only — not exposed as MCP tools)

The update flow is deliberately driven by the user in the GUI, not by the agent: at startup
("Check at startup") the app compares the running version with the latest GitHub release and,
when an update exists, **automatically downloads the release asset into `Cache/update/`**. The
**Update now** button then installs from that cache: on Windows a helper `apply_update.bat`
waits for the app to exit, swaps in the new `MoodleMCP.exe` and restarts it; on Linux the same
via `apply_update.sh`; on macOS the downloaded `MoodleMCP-macos.dmg` is opened for manual
install; a source checkout updates via git/zip and restarts itself.

## MCP prompts

Besides tools, the server exposes reusable workflow prompts (`prompts/list`, `prompts/get`):

- `klausur_zusammenfassung(topic, course_id=None)` — exam-prep workflow for one course topic:
  finds practice/old exams, solutions/rubrics and study notes via `search`, inspects quizzes,
  collects all topic documents sorted by upload date, and ends with a structured summary,
  an assessment of topic coverage in the course, and a study plan. Omit `course_id` to let
  the agent pick it from `list_courses()`.

The same guidance is sent as server-level `instructions` on connect.

## Configuration & data files

Created next to the source/executable on first start (both git-ignored):

- `Config/settings.json` — port (8765–8775), auto-start, network-access toggle, theme,
  auto-update-check.
- `Config/wstoken.json` — the encrypted web-service token.
- `Cache/` — the search index (`index.sqlite3`), OCR models, temporary files.

The **network-access toggle** is off by default: the server binds `127.0.0.1` only. Enable it
to expose the endpoint on your LAN (`0.0.0.0`) — only do this on a trusted network, the
endpoint carries your full Moodle access.

## Security notes

- The session cookie lives in memory only. The wstoken is encrypted at rest (AES-256-GCM) with
  its key in the OS credential store; tokens are never logged or displayed and can be removed
  from the GUI.
- File downloads are restricted to HTTPS URLs on the configured Moodle host — the session
  cookie/token is never sent anywhere else.
- Destructive tools require an explicit `confirm=true` (`messages_delete`,
  `delete_calendar_event`, `quiz_submit`, `quiz_finish_attempt`, …).
- Everything runs through Moodle's own web services and permission checks — the server cannot
  do anything your account could not do in the browser UI.

## Project layout

```
moodle_mcp_server.py     entry point (python moodle_mcp_server.py / python -m moodle_mcp)
moodle_mcp/
  server.py              Tkinter GUI + MCP server wiring, server instructions
  core.py                auth (cookie, QR login), wstoken REST layer, search, file text extraction
  index.py               local semantic index (SQLite: files + chunks + embeddings)
  tools/                 MCP tool registrations (courses, files, quiz, calendar, messages, …)
  prompts.py             MCP prompt templates
  settings.py            persisted app settings (Config/settings.json)
  paths.py               project-relative paths (Config/, Cache/)
  state.py               runtime state, logging, validation helpers
  crypto.py              wstoken encryption (AES-256-GCM, OS-protected key)
  updater.py             GitHub release check/install
tests/                   unittest suite (python -m unittest discover -s tests)
.github/workflows/       release build (Windows exe, macOS dmg)
```

## Development

```bash
python -m unittest discover -s tests     # run the test suite
python moodle_mcp_server.py              # run with GUI
```

`LLM.md` documents the session/sesskey/QR-login handling in detail for agent-facing docs.
