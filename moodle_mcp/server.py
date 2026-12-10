"""MCP server bootstrap: server thread, Tkinter UI, main entry point."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
from pathlib import Path

from .state import (
    State,
    _LOGGER,
    _LOG_HANDLER,
    _lan_ipv4_addresses,
    _extract_logged_in_user,
    _extract_profile_name,
)
from .core import (
    ws_site_info,
    _apply_ws_site_info,
    _save_wstoken,
    _load_saved_wstoken,
    _clear_saved_wstoken,
    parse_qr_login,
    exchange_qr_login,
    fetch_profile_qr_data_uri,
    decode_qr_image,
    qr_login_link_from_profile,
    redeem_profile_qr_login,
    _normalize_cookie,
    _get,
    _same_origin_url,
    _ws_user_context_id,
)
from .paths import ICONS_DIR, ensure_app_dirs
from .settings import load_settings, save_settings
from .tools import register_all_tools
from .prompts import register_prompts
from .tools.calendar import _CalendarIcsASGIWrapper
from .updater import (
    check_for_update,
    download_update,
    apply_update,
    restart_application,
    get_current_version,
)
from .ui_theme import (
    Button,
    Checkbutton,
    CollapsibleCard,
    Combobox,
    Entry,
    Frame,
    Label,
    LabelFrame,
    Palette,
    ScrolledText,
    Separator,
    THEME_PREFS,
    apply_theme,
    bs,
    create_root,
    pad,
)

class MCPServerThread(threading.Thread):
    def __init__(self, port: int, host: str, on_ready, on_error, on_stopped):
        super().__init__(daemon=True)
        self.port = port
        self.host = host
        self.on_ready = on_ready      # called with (host, port) when serving
        self.on_error = on_error      # called with an error message
        self.on_stopped = on_stopped
        self.stop_requested = threading.Event()
        self.uvicorn_server = None

    def stop(self):
        self.stop_requested.set()
        srv = self.uvicorn_server
        if srv is not None:
            srv.should_exit = True

    def run(self):
        try:
            import uvicorn
            from mcp.server.mcpserver import MCPServer

            server = MCPServer(
                name="Moodle MCP",
                title="Moodle MCP Server",
                description=(
                    "Browse Moodle courses, read course activities, manage calendar "
                    "events and download files."
                ),
                instructions=(
                    "Typical workflow:\n"
                    "1. Call list_courses (no arguments) to get the course ids.\n"
                    "2. Call list_course_sections(course_id=...) to see the sections of a course, "
                    "then list_section_files(course_id=..., section_id=...) to see the "
                    "files/activities inside one section. Modules with "
                    "type='folder' are sub-folders: call list_folder_files(module_id=...) "
                    "on them to list the files they contain.\n"
                    "3. Call download_file(module_id=..., save_dir=...) with the numeric "
                    "'course_module_id' from the results above to save a file to disk; "
                    "pass save_dir to choose where the file is stored (it is created if "
                    "it does not exist). Only for files listed by list_folder_files, pass "
                    "url=... with the file's 'url' instead.\n"
                    "4. Use read_file_text(module_id=...) (or url=... for folder files) "
                    "for supported text extraction (TXT/HTML/DOC/DOCX/PPTX/XLSX/ODT/PDF/images "
                    "via OCR), convert_file_to_pdf(module_id=..., save_dir=...) to save a "
                    "DOCX etc. as PDF, and "
                    "get_assignment_details(module_id=...) for assignment instructions, "
                    "visible submission status, files and rubric criteria.\n"
                    "All id arguments (course_id, section_id, module_id, eventid) must be "
                    "the numeric ids returned by the listing tools — never pass a URL or "
                    "a file path where an id is expected, and never invent URLs.\n"
                    "5. upload_assignment_file(module_id=..., file_path=...) saves a "
                    "file as a draft via the wstoken; with submit_for_grading=true it "
                    "is also submitted for grading (mod_assign_submit_for_grading). "
                    "Pass url=... instead of file_path to submit a LINK: the server "
                    "converts it automatically into a small HTML file that opens the "
                    "URL (meta refresh + JS + fallback link) and uploads that HTML "
                    "file as the submission. "
                    "Moodle still enforces the assignment's upload and submission "
                    "permissions.\n"
                    "6. Calendar tools use list_courses for course ids; Moodle enforces "
                    "the account's calendar permissions. Calendar date/time inputs must "
                    "be ISO-8601 with an explicit timezone offset. Confirm with the user "
                    "before deleting an event. import_calendar_from_url imports events "
                    "from a remote .ics URL, export_calendar_ics downloads the calendar "
                    "as an .ics file, and get_calendar_export_url returns Moodle's "
                    "native calendar subscription URL.\n"
                    "7. Use search(query=...) to find text across your courses — course, "
                    "section and activity names, descriptions and file names; with "
                    "include_file_content=true also INSIDE files (PDF/DOCX/…): the global "
                    "content search uses the local semantic index automatically (a bounded "
                    "index is built on first use) and merges keyword + embedding hits; "
                    "only files not yet indexed are scanned directly. "
                    "Use 2-4 specific keywords per query: words are "
                    "AND-combined (each must occur), results are ranked best-first "
                    "(names before content), and pass course_id=... to narrow the scope. "
                    "Repeated searches are fast (course structure is cached briefly). "
                    "build_index() builds a fast local semantic index of all course file "
                    "texts, index_status() shows it, and semantic_search(query=...) runs "
                    "meaning-based queries over that index.\n"
                    "8. Book activities (modtype 'book'): list_books() / "
                    "list_book_chapters(module_id=...) give the chapter list, "
                    "get_book_chapter(module_id=..., chapter_id=...) reads one chapter, "
                    "search_book(module_id=..., query=...) searches the whole book.\n"
                    "9. Publication activities (modtype 'publication') are read-only via the "
                    "wstoken (the plugin exposes no save web service): list_publications() "
                    "finds them, get_publication_files(module_id=..., student_name=...) "
                    "returns one student's submission files with full file info (pass the "
                    "student's full name), list_publication_submitters(module_id=...) shows "
                    "who has files. Students upload in the Moodle web UI.\n"
                    "10. list_my_files / my_files_storage / upload_my_file / remove_my_file "
                    "read and manage the 'My files' private area.\n"
                    "11. Quiz tools use the Moodle quiz instance id (the 'instance' value "
                    "returned for modtype 'quiz'), not the course-module URL id: "
                    "preferred workflow: quiz_open(quizid/attemptid), quiz_set_answer, "
                    "quiz_check, quiz_feedback, quiz_submit(confirm=true), quiz_review. "
                    "Low-level tools: quiz_info, quiz_list_attempts, quiz_start_attempt, "
                    "quiz_get_attempt_access_information, quiz_get_attempt_data, "
                    "quiz_get_attempt_summary, quiz_get_answer_fields, "
                    "quiz_save_attempt, quiz_save_answers, quiz_check_answer, "
                    "quiz_get_attempt_feedback, quiz_submit_attempt and "
                    "quiz_get_attempt_review read or manage attempts. "
                    "quiz_get_attempt_data(attemptid, page=0) returns the questions and "
                    "HTML. quiz_get_answer_fields(attemptid, page=0) extracts exact field "
                    "names and choices for text, numeric, radio, checkbox, select, textarea, "
                    "cloze and CodeRunner questions. Pass exactly those fields and values "
                    "to quiz_save_answers or quiz_save_attempt. quiz_submit_attempt and "
                    "quiz_finish_attempt are state-changing and require confirm=true.\n"
                    "12. The server also exposes MCP prompts (prompts/list, prompts/get): "
                    "'klausur_zusammenfassung' walks the agent through summarizing one "
                    "course topic for an exam — find practice/old exams, "
                    "solutions/grading rubrics, study notes/AI prompts, then all topic "
                    "documents sorted by upload date, and assess the topic's progress "
                    "in the course. Invoke it when the user wants exam prep for a topic.\n"
                    "MCP tool access is kept in memory and can be viewed in the UI. "
                    "The access log does not include tokens, arguments, or Moodle content.\n"
                    "Use profile_get(user_id=0) to inspect your own profile or another "
                    "accessible profile by id, and profile_search(query=...) to find profiles. "
                    "These are read-only except profile_update(fields={...}), which only "
                    "updates your own profile via core_user_update_users and requires Moodle's "
                    "moodle/user:update capability for the wstoken. "
                    "profile_update_preferences(preferences, emailstop=None) updates your own "
                    "user preferences through core_user_update_user_preferences. The standard "
                    "token API does not expose every edit-profile form field; do not claim an "
                    "unsupported field was changed.\n"
                    "If a tool returns {'error': ...}, show that message to the user. "
                    "All tools authenticate with the web-service token (wstoken) over "
                    "Moodle's REST API; a 'missing_wstoken' or 'invalidtoken' error means "
                    "the token is missing or was revoked — enter the Moodle session key "
                    "in the server window again to create a new wstoken."
                ),
            )
            register_all_tools(server)
            register_prompts(server)
            starlette_app = server.streamable_http_app(stateless_http=True, json_response=True)
            State.server_host = self.host
            State.server_port = self.port
            asgi_app = _CalendarIcsASGIWrapper(starlette_app)

            config = uvicorn.Config(
                asgi_app,
                host=self.host,
                port=self.port,
                log_level="warning",
                log_config=None,
                timeout_graceful_shutdown=5,
            )
            srv = uvicorn.Server(config)
            self.uvicorn_server = srv                # expose for the Stop button
            if self.stop_requested.is_set():
                srv.should_exit = True
            self.on_ready(self.host, self.port)      # notify UI before blocking
            srv.run()                              # blocks until the server stops
            self.on_stopped()
        except Exception as e:  # noqa: BLE001
            import traceback
            self.on_error(f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}")


# Tkinter UI
# ---------------------------------------------------------------------------
def _set_app_user_model_id(app_id: str = "MoodleMCP.Server") -> None:
    """Set an explicit AppUserModelID for the process (Windows only).

    Without one the taskbar associates the button with python(w).exe and
    shows the generic interpreter icon (pinned shortcuts, shell icon cache)
    instead of the window icon. Must be called before tk.Tk().
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _set_class_icons(root: tk.Tk, ico_path: str) -> None:
    """Set the window-class big/small icons from an .ico file (Windows only).

    Tk's iconbitmap(default=...) only sets the big class icon; some taskbar
    code paths fall back to the small class icon (GCLP_HICONSM), which would
    otherwise stay 0 and show the generic executable icon.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                      wintypes.INT, wintypes.INT, wintypes.UINT]
        set_class = getattr(user32, "SetClassLongPtrW", None) or user32.SetClassLongW
        set_class.argtypes = [wintypes.HWND, wintypes.INT, wintypes.HANDLE]
        set_class.restype = wintypes.HANDLE
        root.update_idletasks()
        frame = root.frame()
        hwnd = int(frame, 16) if frame else int(root.winfo_id())
        GCLP_HICON = -14
        GCLP_HICONSM = -34
        LR_LOADFROMFILE = 0x10
        IMAGE_ICON = 1
        for index, size in ((GCLP_HICON, 32), (GCLP_HICONSM, 16)):
            hicon = user32.LoadImageW(None, ico_path, IMAGE_ICON, size, size, LR_LOADFROMFILE)
            if hicon:
                set_class(hwnd, index, hicon)
    except Exception:
        pass


def _set_window_icon(root: tk.Tk):
    """Set the window icon from the icons/ folder next to this script.

    Prefers a real .ico via iconbitmap (native on Windows); falls back to
    PhotoImage + iconphoto, which detects the format by content, so a PNG
    stored under an .ico name still loads. Files with 'glass' in the name
    win over the rest. Returns the PhotoImage reference (it must stay alive
    for the icon to persist) or None when no icon could be set.
    """
    icons_dir = str(ICONS_DIR)
    if not os.path.isdir(icons_dir):
        return None
    candidates = []
    for name in os.listdir(icons_dir):
        path = os.path.join(icons_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "rb") as handle:
                is_ico = handle.read(4) == b"\x00\x00\x01\x00"
        except OSError:
            continue
        candidates.append((name, path, is_ico))
    # glass artwork first, real .ico before plain image files, then by name
    candidates.sort(key=lambda item: (0 if "glass" in item[0].lower() else 1,
                                      0 if item[2] else 1, item[0]))
    for _name, path, is_ico in candidates:
        try:
            if is_ico:
                root.iconbitmap(default=path)  # icon for future toplevels
                root.iconbitmap(path)           # icon for this window
                _set_class_icons(root, path)    # class icons for the taskbar
                return None
            photo = tk.PhotoImage(file=path)
            root.iconphoto(True, photo)
            return photo
        except tk.TclError:
            continue
    return None


class App:
    def __init__(self, root: tk.Tk, style=None):
        self.root = root
        self.style = style
        self.palette = Palette(style)
        self._status_kind = "muted"
        self._update_status_kind = "muted"
        self._muted_labels = []
        if style is not None:
            try:
                style.on_theme_change(self._on_theme_change, call_now=False)
            except Exception:
                pass
        settings = load_settings()
        self._settings = settings
        self.network_enabled = settings["network_enabled"]
        self.auto_update_check = settings.get("auto_update_check", True)
        self.theme_pref = settings.get("theme", "system")
        root.title("Moodle MCP Server")
        self.icon_photo = _set_window_icon(root)

        self._build_header()
        self._build_signin_card()
        self._build_token_card()
        self._build_server_card()
        self._build_update_card()
        self._build_footer()
        self._build_log_card()

        self.cookie_var.trace_add("write", lambda *_: self._on_cookie_change())
        self.server_thread = None
        self.uvicorn_server = None
        self.endpoint_url = ""
        self.restart_after_stop = False
        self.cookie_check_after_id = None
        self.browser_login_thread = None
        self.browser_login_cancel = None
        self.token_login_thread = None
        self.root.after(500, self._append_access_logs)

        saved_token = _load_saved_wstoken()
        if saved_token:
            State.wstoken = saved_token
            self._log("Found a saved wstoken; checking it against Moodle.")
            self.root.after(700, self._check_saved_token)
        self._refresh_auth_ui()
        if saved_token:
            self._set_status("Checking saved wstoken …", "accent")
        if self.auto_update_check:
            self.root.after(3000, self._on_check_update)

    # -- UI construction ---------------------------------------------------

    def _muted(self, master, text: str, **kwargs) -> Label:
        """A secondary-colored hint label; recolored on theme change."""
        label = Label(master, text=text, anchor="w", justify="left",
                      wraplength=540, foreground=self.palette.muted, **kwargs)
        self._muted_labels.append(label)
        return label

    def _build_header(self):
        header = Frame(self.root, **pad((12, 10, 12, 4)))
        header.pack(fill="x")
        if self.icon_photo is not None:
            Label(header, image=self.icon_photo).pack(side="left", padx=(0, 8))
        Label(header, text="Moodle MCP Server",
              font=("TkDefaultFont", 13, "bold")).pack(side="left")
        self.status = Label(header, text="● No credentials set.", anchor="w")
        self.status.pack(side="left", padx=(12, 0))
        theme_box = Frame(header, **pad(0))
        theme_box.pack(side="right")
        Label(theme_box, text="Theme:").pack(side="left", padx=(0, 4))
        self.theme_var = tk.StringVar(value=self.theme_pref.capitalize())
        self.theme_picker = Combobox(
            theme_box, textvariable=self.theme_var,
            values=tuple(p.capitalize() for p in THEME_PREFS),
            state="readonly", width=8)
        self.theme_picker.pack(side="left")
        self.theme_picker.bind("<<ComboboxSelected>>", self._on_theme_pref_change)

    def _build_signin_card(self):
        self.cookie_group = CollapsibleCard(
            self.root, text="Sign in (Moodle session key)",
            **pad((10, 4, 10, 10)))
        self.cookie_group.pack(fill="x", padx=12, pady=(0, 8))
        body = self.cookie_group.body

        Label(body, text="Paste only the session key:", anchor="w").pack(fill="x")
        self.cookie_var = tk.StringVar()
        cookie_frame = Frame(body, **pad(0))
        cookie_frame.pack(fill="x", pady=(2, 0))
        self.cookie_entry = Entry(
            cookie_frame, textvariable=self.cookie_var, show="*",
            font=("TkDefaultFont", 10))
        self.cookie_entry.pack(side="left", fill="x", expand=True)
        self.paste_cookie_btn = Button(
            cookie_frame, text="Paste from clipboard", command=self._paste_cookie)
        self.paste_cookie_btn.pack(side="left", padx=(6, 0))

        sign_in_frame = Frame(body, **pad(0))
        sign_in_frame.pack(fill="x", pady=(6, 0))
        self.browser_login_btn = Button(
            sign_in_frame, text="Sign in with Microsoft (automatic)",
            command=self._start_browser_login)
        self.browser_login_btn.pack(side="left")
        self._muted(
            body,
            "Browser sign-in imports the session automatically; you can also "
            "paste the key above. The cookie is used once to fetch the QR code — "
            "afterwards all tools run via the wstoken and this card is disabled "
            "and collapsed.").pack(fill="x", pady=(6, 0))

    def _build_token_card(self):
        card = LabelFrame(self.root, text="Web-service token (wstoken)", **pad(10))
        card.pack(fill="x", padx=12, pady=(0, 8))
        row = Frame(card, **pad(0))
        row.pack(fill="x")
        self.token_status = Label(
            row, text="wstoken: none stored", anchor="w", wraplength=440)
        self.token_status.pack(side="left", fill="x", expand=True)
        self.forget_token_btn = Button(
            row, text="Remove", command=self._forget_token)
        self.forget_token_btn.pack(side="right", padx=(6, 0))
        self._muted(
            card,
            "Created automatically from the profile QR code: with the session "
            "key, the QR code embedded in /user/profile.php (#qrcode data-URI "
            "image) is fetched, decoded and redeemed via "
            "tool_mobile_get_tokens_for_qr_login — the key was created from "
            "this PC's IP, so it matches. QR keys are single-use and expire "
            "after a few minutes; the wstoken itself stays valid until revoked "
            "and is encrypted in Config/; its encryption key is held by the "
            "operating system. Once the wstoken is verified, all tools use "
            "Moodle's REST web services and the server starts automatically."
            ).pack(fill="x", pady=(6, 0))

    def _build_server_card(self):
        card = LabelFrame(self.root, text="Server", **pad(10))
        card.pack(fill="x", padx=12, pady=(0, 8))
        self.logged_in_label = Label(card, text="Logged in as:  —", anchor="w")
        self.logged_in_label.pack(fill="x")
        endpoint_frame = Frame(card, **pad(0))
        endpoint_frame.pack(fill="x", pady=(4, 0))
        self.url_label = Label(endpoint_frame, text="MCP endpoint:  —",
                               anchor="w", foreground=self.palette.accent)
        self.url_label.pack(side="left", fill="x", expand=True)
        self.copy_endpoint_btn = Button(
            endpoint_frame, text="Copy endpoint", command=self._copy_endpoint,
            state="disabled")
        self.copy_endpoint_btn.pack(side="right", padx=(6, 0))
        self._muted(card, "Any MCP client (Claude Desktop, Cursor, etc.) can "
                          "connect to the URL above.").pack(fill="x", pady=(6, 0))

    def _build_update_card(self):
        card = LabelFrame(self.root, text="Updates (GitHub)", **pad(10))
        card.pack(fill="x", padx=12, pady=(0, 8))
        self.update_status = Label(
            card, text=f"Version: {get_current_version()}", anchor="w",
            foreground=self.palette.muted, wraplength=540, justify="left")
        self.update_status.pack(fill="x")
        row = Frame(card, **pad(0))
        row.pack(fill="x", pady=(6, 0))
        self.check_update_btn = Button(
            row, text="Check for updates", command=self._on_check_update)
        self.check_update_btn.pack(side="left")
        self.install_update_btn = Button(
            row, text="Update now", command=self._on_install_update,
            state="disabled")
        self.install_update_btn.pack(side="left", padx=(6, 0))
        self.auto_update_var = tk.BooleanVar(value=self.auto_update_check)
        Checkbutton(row, text="Check at startup", variable=self.auto_update_var,
                    command=self._on_auto_update_change).pack(side="right")
        self._pending_update = None
        self._update_check_thread = None
        self._update_download_thread = None

    def _build_footer(self):
        Separator(self.root).pack(fill="x", padx=12, pady=(0, 8))
        btn_frame = Frame(self.root, **pad((12, 0, 12, 8)))
        btn_frame.pack(fill="x")
        self.start_btn = Button(btn_frame, text="Start server",
                                command=self._toggle_server, state="disabled",
                                **bs("success"))
        self.start_btn.pack(side="left")
        self.auto_start_var = tk.BooleanVar(
            value=self._settings["auto_start_server"])
        Checkbutton(btn_frame, text="Auto start server",
                    variable=self.auto_start_var,
                    command=self._on_auto_start_change).pack(
            side="left", padx=(12, 0))
        self.network_btn = Button(
            btn_frame,
            text=("Disable network access" if self.network_enabled
                  else "Enable network access"),
            command=self._toggle_network_access, **bs("outline-warning"))
        self.network_btn.pack(side="right")
        port_frame = Frame(btn_frame, **pad(0))
        port_frame.pack(side="right", padx=(0, 8))
        Label(port_frame, text="Port:").pack(side="left", padx=(0, 4))
        self.port_var = tk.StringVar(value=str(self._settings["port"]))
        self.port_dropdown = Combobox(
            port_frame, textvariable=self.port_var,
            values=tuple(str(port) for port in range(8765, 8776)),
            state="readonly", width=6)
        self.port_dropdown.pack(side="left")
        self.port_dropdown.bind(
            "<<ComboboxSelected>>", self._on_app_settings_change)

    def _build_log_card(self):
        card = LabelFrame(self.root, text="Log", **pad((10, 4, 10, 10)))
        card.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        if ScrolledText is not None:
            scroller = ScrolledText(card, height=8, wrap="word", auto_hide=True,
                                    bootstyle="round", font=("TkFixedFont", 9))
            scroller.pack(fill="both", expand=True)
            self.log_text = scroller.text
        else:
            box = Frame(card, **pad(0))
            box.pack(fill="both", expand=True)
            self.log_text = tk.Text(box, height=8, font=("TkFixedFont", 9),
                                    wrap="word", state="disabled")
            scrollbar = ttk.Scrollbar(box, command=self.log_text.yview)
            self.log_text.config(yscrollcommand=scrollbar.set)
            self.log_text.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")
        self.log_text.config(state="disabled")
        self._access_log_sequence = 0

    # -- theming -----------------------------------------------------------

    def _set_status(self, text: str, kind: str = "muted"):
        """Status pill in the header; kind: accent/ok/warn/err/muted."""
        self._status_kind = kind
        self.status.config(text="● " + text, foreground=self.palette.get(kind))

    def _set_update_status(self, text: str, kind: str = "muted"):
        self._update_status_kind = kind
        self.update_status.config(text=text, foreground=self.palette.get(kind))

    def _on_theme_change(self, *_args):
        self.palette.refresh()
        self.status.config(foreground=self.palette.get(self._status_kind))
        self.update_status.config(
            foreground=self.palette.get(self._update_status_kind))
        self.url_label.config(foreground=self.palette.accent)
        for label in self._muted_labels:
            label.config(foreground=self.palette.muted)

    def _on_theme_pref_change(self, *_args):
        pref = self.theme_var.get().lower()
        if pref in THEME_PREFS:
            self.theme_pref = pref
            apply_theme(self.style, pref)
            self._save_app_settings()

    def _log(self, msg: str):
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"{msg}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _append_access_logs(self):
        for sequence, message in _LOG_HANDLER.get_messages_since(
                self._access_log_sequence):
            self._access_log_sequence = sequence
            self._log(message)
        self.root.after(500, self._append_access_logs)

    def _paste_cookie(self):
        try:
            self.cookie_var.set(self.root.clipboard_get().strip())
        except tk.TclError:
            pass

    def _token_status_text(self) -> str:
        if State.token_user:
            text = f"wstoken: valid — {State.token_user}"
            if State.userid:
                text += f" (userid {State.userid})"
            if State.token_site:
                text += f", site {State.token_site}"
            if State.token_functions is not None:
                text += f", {State.token_functions} web-service functions"
            return text
        if State.wstoken:
            return "wstoken: stored, not verified yet"
        return "wstoken: none stored"

    def _credentials(self) -> list[str]:
        parts = []
        if State.token_user:
            parts.append(f"wstoken ({State.token_user})")
        if State.logged_in_user:
            parts.append(f"cookie ({State.logged_in_user})")
        return parts

    def _update_start_btn(self):
        if self.server_thread is None:
            self.start_btn.config(
                state="normal" if State.token_user else "disabled")

    def _set_cookie_group_state(self, state: str):
        """Enable/disable the session-cookie card body (entry, paste, sign-in).

        Only the body is walked so the collapse toggle in the card header
        stays usable.
        """
        def walk(widget):
            for child in widget.winfo_children():
                try:
                    child.config(state=state)
                except tk.TclError:
                    pass
                walk(child)
        walk(self.cookie_group.body)
        if (state == "normal" and self.browser_login_thread
                and self.browser_login_thread.is_alive()):
            self.browser_login_btn.config(state="disabled")

    def _refresh_auth_ui(self):
        creds = self._credentials()
        if creds:
            self._set_status("Signed in via " + " + ".join(creds), "ok")
            names = []
            if State.token_user:
                names.append(State.token_user)
            if State.logged_in_user:
                names.append(State.logged_in_user)
            self.logged_in_label.config(text="Logged in as: " + " / ".join(names))
        else:
            self._set_status("No valid credentials set.", "muted")
            self.logged_in_label.config(text="Logged in as: —")
        self.token_status.config(text=self._token_status_text())
        # Once the wstoken is verified, the session key is no longer needed:
        # gray out the card and collapse it (progressive disclosure).
        if self.server_thread is None:
            key_unneeded = bool(State.wstoken and State.token_user)
            self._set_cookie_group_state("disabled" if key_unneeded else "normal")
            if key_unneeded:
                self.cookie_group.set_collapsed(True)

        # "Remove" is only usable while a wstoken is stored and the server
        # is not running; otherwise it is grayed out.
        if State.wstoken and self.server_thread is None:
            self.forget_token_btn.config(state="normal")
        else:
            self.forget_token_btn.config(state="disabled")

        self._update_start_btn()

    def _start_profile_qr_login(self):
        """Fetch the QR from the profile page (cookie) and redeem it for a wstoken."""
        if self.token_login_thread and self.token_login_thread.is_alive():
            return
        if not State.cookie:
            self._set_status("Fetching the profile QR code needs the Moodle session key first.", "err")
            return
        self._set_status("Fetching QR code from the profile page …", "accent")
        self._log("Profile-QR sign-in started.")
        self.token_login_thread = threading.Thread(
            target=self._token_login_worker, args=(redeem_profile_qr_login,),
            daemon=True)
        self.token_login_thread.start()

    def _token_login_worker(self, obtain):
        token = ""
        error = None
        try:
            # The wstoken is obtained only via the QR login code.
            token = obtain()
            if not token:
                raise ValueError("No token received.")
            State.wstoken = token
            _apply_ws_site_info(ws_site_info())
            _save_wstoken(token)
        except Exception as e:  # noqa: BLE001
            error = str(e)
            State.wstoken = ""
            State.token_user = ""
            State.token_site = ""
            State.token_functions = None

        def done():
            self.token_login_thread = None
            if not error:
                # The cookie was only needed to fetch the QR code; from now on
                # every function uses the wstoken, so drop the cookie.
                State.cookie = ""
                self.cookie_var.set("")
            self._refresh_auth_ui()
            if error:
                self._set_status("QR sign-in failed: " + error, "err")
                self._log("QR sign-in failed: " + error)
            else:
                self._log("Web-service token valid — " + self._token_status_text())
                self._maybe_auto_start_server()

        try:
            self.root.after(0, done)
        except tk.TclError:
            pass

    def _check_saved_token(self):
        """Validate the wstoken loaded from the local config file at startup."""
        if not State.wstoken:
            return
        self._set_status("Checking saved wstoken …", "accent")

        def worker():
            try:
                _apply_ws_site_info(ws_site_info())
                self.root.after(0, lambda: (
                    self._refresh_auth_ui(),
                    self._log("Saved wstoken valid — " + self._token_status_text()),
                    self._maybe_auto_start_server()))
            except Exception as e:  # noqa: BLE001
                error = str(e)
                State.wstoken = ""
                State.token_user = ""
                State.token_site = ""
                State.token_functions = None
                _clear_saved_wstoken()
                self.root.after(0, lambda: (
                    self._refresh_auth_ui(),
                    self._log("Saved wstoken check failed: " + error)))

        threading.Thread(target=worker, daemon=True).start()

    def _forget_token(self):
        State.wstoken = ""
        State.token_user = ""
        State.token_site = ""
        State.token_functions = None
        _clear_saved_wstoken()
        self._log("Stored wstoken removed.")
        self._refresh_auth_ui()

    def _start_browser_login(self):
        if self.browser_login_thread and self.browser_login_thread.is_alive():
            return
        self.browser_login_cancel = threading.Event()
        self.browser_login_btn.config(state="disabled")
        self._set_status("Complete Microsoft sign-in in the temporary browser window.", "accent")
        self._log("Starting temporary browser for Moodle Microsoft sign-in.")
        self.browser_login_thread = threading.Thread(
            target=self._browser_login_worker,
            args=(self.browser_login_cancel,),
            daemon=True)
        self.browser_login_thread.start()

    def _browser_login_worker(self, cancel_event):
        cookie = None
        error = None
        try:
            from playwright.sync_api import Error as PlaywrightError
            from playwright.sync_api import sync_playwright
        except ImportError:
            error = (
                "Browser sign-in requires Playwright. Install it with "
                "'python -m pip install playwright' and "
                "'python -m playwright install chromium'.")
        else:
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=False)
                    try:
                        context = browser.new_context()
                        existing_cookie = State.cookie.split(";", 1)[0].strip()
                        cookie_name, separator, cookie_value = (
                            existing_cookie.partition("="))
                        has_existing_session = (
                            cookie_name == "MoodleSession"
                            and bool(separator and cookie_value))
                        if has_existing_session:
                            context.add_cookies([{
                                "name": cookie_name,
                                "value": cookie_value,
                                "url": State.base_url,
                            }])
                        page = context.new_page()
                        page.goto(
                            f"{State.base_url}/auth/oidc/?source=loginpage",
                            wait_until="domcontentloaded",
                            timeout=60000)

                        while not cancel_event.is_set():
                            if page.is_closed():
                                error = "Sign-in browser was closed before login completed."
                                break
                            try:
                                user_id = page.evaluate(
                                    "() => window.M?.cfg?.userId ?? 0")
                            except PlaywrightError:
                                user_id = 0
                            if isinstance(user_id, int) and user_id > 0:
                                session_cookie = next(
                                    (item for item in context.cookies(State.base_url)
                                     if item["name"] == "MoodleSession"),
                                    None)
                                if session_cookie:
                                    cookie = (
                                        f"{session_cookie['name']}="
                                        f"{session_cookie['value']}")
                                else:
                                    error = (
                                        "Moodle confirmed sign-in, but its "
                                        "MoodleSession cookie was not found.")
                                break
                            time.sleep(0.5)
                    finally:
                        browser.close()
            except Exception as e:  # noqa: BLE001
                error = f"Browser sign-in failed: {e}"

        if cancel_event.is_set():
            return
        try:
            self.root.after(
                0, lambda: self._complete_browser_flow(cookie, error))
        except tk.TclError:
            pass

    def _complete_browser_flow(self, cookie, error):
        browser_state = "disabled" if self.server_thread is not None else "normal"
        self.browser_login_btn.config(state=browser_state)
        if cookie:
            # The field holds only the bare key (without 'MoodleSession=').
            self.cookie_var.set(cookie.partition("=")[2] or cookie)
        if error:
            self._set_status(error, "err")
            self._log(error)
            return
        if cookie:
            self._log("Microsoft sign-in succeeded; imported the Moodle session cookie.")
        else:
            message = "Browser sign-in ended without an authenticated Moodle session."
            self._set_status(message, "err")
            self._log(message)

    def _on_cookie_change(self, *_):
        State.cookie = _normalize_cookie(self.cookie_var.get())
        State.logged_in_user = ""
        self._refresh_auth_ui()
        if self.cookie_check_after_id is not None:
            self.root.after_cancel(self.cookie_check_after_id)
            self.cookie_check_after_id = None
        if not State.cookie:
            if not State.token_user:
                self._set_status("No credentials set.", "muted")
            return
        self._set_status("Checking Moodle session cookie …", "accent")
        self.cookie_check_after_id = self.root.after(700, self._check_cookie)

    def _check_cookie(self):
        """Verify the cookie by loading the dashboard in a background thread."""
        self.cookie_check_after_id = None
        if not State.cookie:
            if not State.token_user:
                self._set_status("No credentials set.", "muted")
            return
        checked_cookie = State.cookie
        self._set_status("Checking cookie …", "accent")

        def worker():
            try:
                r = _get(f"{State.base_url}/my/")
                if r.status_code >= 400:
                    raise RuntimeError(
                        f"Moodle answered HTTP {r.status_code} for the dashboard — "
                        "the cookie was not accepted."
                    )
                who = _extract_logged_in_user(r.text)
                if who == "?":
                    # Moodle 4.x/5.x boost shows only the avatar in the navbar;
                    # the own profile page heading carries the full name.
                    profile = _get(f"{State.base_url}/user/profile.php")
                    if profile.status_code >= 400:
                        raise RuntimeError(
                            f"Moodle answered HTTP {profile.status_code} for the profile "
                            "page — the cookie was not accepted."
                        )
                    who = _extract_profile_name(profile.text)
                if who == "?":
                    raise RuntimeError(
                        "Login could not be confirmed: Moodle did not report a "
                        "logged-in user for this cookie."
                    )
                if State.cookie != checked_cookie:
                    return
                State.logged_in_user = who
                self.root.after(0, lambda: self._cookie_check_succeeded(who))
            except RuntimeError as e:
                if State.cookie != checked_cookie:
                    return
                State.logged_in_user = ""
                error = str(e)
                self.root.after(0, lambda: (
                    self._refresh_auth_ui(),
                    self._set_status("Cookie not valid: " + error, "err"),
                    self._log("Cookie check failed: " + error)))
            except Exception as e:  # noqa: BLE001
                if State.cookie != checked_cookie:
                    return
                State.logged_in_user = ""
                error = str(e)
                self.root.after(0, lambda: (
                    self._refresh_auth_ui(),
                    self._set_status(f"Check error: {error}", "err"),
                    self._log(f"Cookie check error: {error}")))

        threading.Thread(target=worker, daemon=True).start()

    def _cookie_check_succeeded(self, who):
        self._refresh_auth_ui()
        self._log(f"Cookie check OK: logged in as {who}")
        self._maybe_auto_start_server()
        if not State.wstoken:
            # No durable token yet: pull the QR from the profile page (same IP,
            # so the qrlogin key matches) and redeem it for a wstoken.
            self._start_profile_qr_login()

    def _on_auto_start_change(self):
        self._save_app_settings()
        self._maybe_auto_start_server()

    def _on_app_settings_change(self, *_):
        self._save_app_settings()

    def _save_app_settings(self):
        try:
            save_settings(
                auto_start_server=self.auto_start_var.get(),
                network_enabled=self.network_enabled,
                port=int(self.port_var.get()),
                auto_update_check=self.auto_update_var.get(),
                theme=self.theme_pref,
            )
        except (OSError, ValueError) as exc:
            message = f"Could not save settings: {exc}"
            self._set_status(message, "err")
            self._log(message)

    def _maybe_auto_start_server(self):
        if (
            self.auto_start_var.get()
            and State.token_user
            and self.server_thread is None
        ):
            self._log("Auto start enabled; starting MCP server.")
            self._start_server()

    def _start_server(self):
        if self.server_thread is not None:
            return
        port = int(self.port_var.get())
        bind_host = "0.0.0.0" if self.network_enabled else "127.0.0.1"
        display_host = self._lan_endpoint_ip() if self.network_enabled else bind_host
        self.start_btn.config(text="Stop server", state="normal")
        self._set_cookie_group_state("disabled")
        self.forget_token_btn.config(state="disabled")
        self.network_btn.config(state="normal")
        self.port_dropdown.config(state="disabled")
        self._log(f"Starting MCP server on {display_host}:{port} …")
        self.endpoint_url = f"http://{display_host}:{port}/mcp"
        self.url_label.config(
            text=f"MCP endpoint:  {self.endpoint_url}")
        self.copy_endpoint_btn.config(state="normal")

        def on_ready(_host, port_):
            self.root.after(0, lambda: (
                self._log(
                    f"Server is up. Endpoint: "
                    f"http://{display_host}:{port_}/mcp"),
                self._set_status("Running.", "ok")))

        def on_error(msg):
            self.root.after(0, lambda: (
                self._log("ERROR:\n" + msg),
                self._server_start_failed()))

        def on_stopped():
            self.root.after(0, self._server_stopped)

        self.server_thread = MCPServerThread(
            port, bind_host, on_ready, on_error, on_stopped)
        self.server_thread.start()

    def _toggle_server(self):
        if self.server_thread is not None:
            self._stop_server()
        else:
            self._start_server()

    def _copy_endpoint(self):
        if not self.endpoint_url:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.endpoint_url)
        except tk.TclError as e:
            self._set_status(f"Could not copy endpoint: {e}", "err")
            self._log(f"Could not copy endpoint: {e}")
            return
        self._set_status("MCP endpoint copied to clipboard.", "ok")

    def _lan_endpoint_ip(self):
        try:
            addresses = _lan_ipv4_addresses()
        except OSError:
            addresses = []
        return addresses[0] if addresses else "127.0.0.1"

    def _toggle_network_access(self):
        self.network_enabled = not self.network_enabled
        if self.network_enabled:
            self.network_btn.config(text="Disable network access")
            self._log("Network access enabled for the MCP server.")
        else:
            self.network_btn.config(text="Enable network access")
            self._log("Network access disabled; the MCP server will use localhost.")

        self._save_app_settings()
        if self.server_thread is not None:
            self.restart_after_stop = True
            self._stop_server()

    # -- Updater -----------------------------------------------------------

    def _on_auto_update_change(self):
        self.auto_update_check = self.auto_update_var.get()
        self._save_app_settings()

    def _on_check_update(self):
        if self._update_check_thread and self._update_check_thread.is_alive():
            return
        self.check_update_btn.config(state="disabled")
        self._set_update_status("Checking GitHub for updates …", "accent")
        self._update_check_thread = threading.Thread(
            target=self._check_update_worker, daemon=True)
        self._update_check_thread.start()

    def _check_update_worker(self):
        result = check_for_update()
        try:
            self.root.after(0, lambda: self._check_update_done(result))
        except tk.TclError:
            pass

    def _check_update_done(self, result):
        self.check_update_btn.config(state="normal")
        if result.get("error"):
            self._set_update_status(f"Update check failed: {result['error']}", "err")
            self._log(f"Update check failed: {result['error']}")
            return
        current = result.get("current_version", "?")
        if result.get("update_available"):
            latest = result.get("latest_version", "?")
            self._pending_update = result
            self.install_update_btn.config(state="normal")
            self._log(f"Update available from GitHub: {latest} (current: {current})")
            if (result.get("mode") == "frozen" and result.get("download_url")
                    and not result.get("downloaded")):
                # Auto-download the update asset into Cache/update/ so the
                # install step is instant and works offline.
                self._set_update_status(
                    f"Update available: {latest} — downloading to Cache …", "warn")
                self._start_update_download(result)
            elif result.get("downloaded"):
                self._set_update_status(
                    f"Update {latest} ready in Cache/update — click Update now "
                    f"to install (current: {current})", "warn")
            else:
                self._set_update_status(
                    f"Update available: {latest} (current: {current})", "warn")
        else:
            self._set_update_status(f"Up to date — {current}", "ok")
            self.install_update_btn.config(state="disabled")
            self._pending_update = None

    def _start_update_download(self, result):
        if (self._update_download_thread
                and self._update_download_thread.is_alive()):
            return
        self._update_download_thread = threading.Thread(
            target=self._download_update_worker, args=(result,), daemon=True)
        self._update_download_thread.start()

    def _download_update_worker(self, result):
        dl = download_update(result)
        try:
            self.root.after(0, lambda: self._download_update_done(dl))
        except tk.TclError:
            pass

    def _download_update_done(self, dl):
        if dl.get("error"):
            self._set_update_status(
                f"Update download failed: {dl['error']}", "err")
            self._log(f"Update download failed: {dl['error']} "
                      "(install will retry the download)")
            return
        if dl.get("status") in ("downloaded", "already_downloaded"):
            latest = dl.get("latest_version", "?")
            self._set_update_status(
                f"Update {latest} saved in Cache/update — click Update now "
                "to install", "warn")
            self._log(f"Update {latest} cached at {dl.get('path')}")
            if self._pending_update is not None:
                self._pending_update["downloaded"] = True
                self._pending_update["downloaded_path"] = dl.get("path", "")

    def _on_install_update(self):
        if not self._pending_update:
            return
        from tkinter import messagebox
        latest = self._pending_update.get("latest_version", "?")
        if getattr(sys, "frozen", False) and sys.platform == "darwin":
            question = (f"Open the downloaded update {latest} (.dmg) from "
                        "Cache/update and install it manually?")
        else:
            question = (f"Update MoodleMCP to {latest}?\n\n"
                        "The application will restart automatically.")
        if not messagebox.askyesno("Install update", question):
            return
        self.install_update_btn.config(state="disabled")
        self.check_update_btn.config(state="disabled")
        self._set_update_status(f"Installing update {latest} …", "accent")
        self._log(f"Installing update {latest} from GitHub …")
        if self.server_thread is not None:
            self._stop_server()

        def worker():
            result = apply_update(self._pending_update)
            try:
                self.root.after(0, lambda: self._install_update_done(result))
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _install_update_done(self, result):
        if result.get("error"):
            self._set_update_status(f"Update failed: {result['error']}", "err")
            self._log(f"Update failed: {result['error']}")
            self.install_update_btn.config(state="normal")
            self.check_update_btn.config(state="normal")
            return
        if result.get("status") == "dmg_opened":
            # macOS: the downloaded .dmg was opened; install is manual.
            self._set_update_status(
                f"Update .dmg opened: {result.get('path', '')} — install manually",
                "ok")
            self._log(result.get("message", "Update .dmg opened."))
            self.install_update_btn.config(state="normal")
            self.check_update_btn.config(state="normal")
            return
        if result.get("restart_required"):
            self._set_update_status("Update installed — restarting …", "ok")
            self._log("Update installed. Restarting application …")
            self.root.after(800, self._restart_app)
        else:
            # Frozen mode: apply_update exits the process via the helper
            # script, so this line is only reached if the exit was aborted.
            self._set_update_status("Update started — the app will restart.", "ok")

    def _restart_app(self):
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        restart_application()

    def _server_stopped(self):
        self.server_thread = None
        self.uvicorn_server = None
        self.start_btn.config(text="Start server")
        self._refresh_auth_ui()
        self.port_dropdown.config(state="readonly")
        self.url_label.config(text="MCP endpoint:  —")
        self.endpoint_url = ""
        self.copy_endpoint_btn.config(state="disabled")
        self._set_status("Stopped.", "muted")
        if self.restart_after_stop:
            self.restart_after_stop = False
            self.root.after(100, self._start_server)

    def _server_start_failed(self):
        self.server_thread = None
        self.uvicorn_server = None
        self.restart_after_stop = False
        self.start_btn.config(text="Start server")
        self._refresh_auth_ui()
        self.port_dropdown.config(state="readonly")
        self.url_label.config(text="MCP endpoint:  —")
        self.endpoint_url = ""
        self.copy_endpoint_btn.config(state="disabled")
        self._set_status("Failed to start server.", "err")

    def _stop_server(self):
        if self.server_thread is not None:
            self.server_thread.stop()
            self._log("Stopping server …")
        self.start_btn.config(text="Stop server", state="disabled")

    def _on_close(self, *_):
        if self.browser_login_cancel is not None:
            self.browser_login_cancel.set()
        if self.server_thread is not None:
            self.server_thread.stop()
        self.root.destroy()


def main():
    _set_app_user_model_id()  # taskbar: bind the button to this app, not pythonw.exe
    root, style = create_root(load_settings().get("theme", "system"))
    try:
        ensure_app_dirs()
    except OSError as exc:
        from tkinter import messagebox
        root.withdraw()
        messagebox.showerror(
            "Moodle MCP Server",
            f"Cannot create Cache and Config folders in the application directory:\n{exc}",
        )
        root.destroy()
        return
    try:
        app = App(root, style)
    except OSError as exc:
        from tkinter import messagebox
        root.withdraw()
        messagebox.showerror(
            "Moodle MCP Server",
            f"Cannot read or save settings in Config/:\n{exc}",
        )
        root.destroy()
        return
    root.protocol("WM_DELETE_WINDOW", app._on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
