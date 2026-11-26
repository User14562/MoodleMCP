#!/usr/bin/env python3
"""
Moodle MCP Server
=================
A tiny MCP (Model Context Protocol) server that lets an AI agent list your
Moodle courses, browse the folders/files inside a course, and download files.

It reuses your existing browser login session (the MoodleSession cookie you get
after signing in through Microsoft), so no separate login code is needed here.

Run it:  python moodle_mcp_server.py
"""

from __future__ import annotations

import html as _html
import json
import os
import re
import threading
import tkinter as tk
from bs4 import BeautifulSoup


# ---------------------------------------------------------------------------
# Shared state (the cookie is set from the UI; tools read it live)
# ---------------------------------------------------------------------------
class State:
    cookie = ""            # e.g. "MoodleSession=abc123"
    base_url = "https://moodle-hnbk.de"


def _normalize_cookie(raw: str) -> str:
    """Accept 'MoodleSession=abc123' or just the raw value 'abc123'.

    Returns a proper 'Name=value' cookie pair, or '' for empty input."""
    raw = raw.strip()
    if not raw:
        return ""
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", raw):
        return raw
    return f"MoodleSession={raw}"


def _headers() -> dict:
    return {"Cookie": State.cookie, "User-Agent": "Mozilla/5.0 (moodle-mcp-server)"}


def _session():
    import requests
    s = requests.Session()
    s.headers.update(_headers())
    return s


def _get(url: str, **kw):
    """GET with the session cookie; raises a helpful error if not logged in."""
    import requests
    r = _session().get(url, **kw)
    if r.status_code == 401 or ("login/index.php" in r.url):
        raise RuntimeError(
            "Not authenticated. The MoodleSession cookie is missing or has expired — "
            "paste a fresh one into the UI (both 'MoodleSession=…' and the raw value "
            "work) and click Check.")
    return r


def _strip_tags(s: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _clean_name(raw: str) -> str:
    """Remove Moodle's hidden badge spans (e.g. ' Datei', ' Lektion') and tags."""
    raw = re.sub(r'<span[^>]*class="[^"]*accesshide[^"]*"[^>]*>.*?</span>', "", raw, flags=re.S)
    return _strip_tags(raw)


def fetch_folder_files(module_id: int):
    """Open a folder activity and return the files it contains.

    Each file entry in Moodle's folder view looks like:
        <span class="fp-filename"><a href="...pluginfile.php/...?forcedownload=1">name</a></span>
    (sub-folders, if any, are listed separately and can be opened the same way.)
    """
    page = _get(f"{State.base_url}/mod/folder/view.php?id={module_id}").text
    files = []
    # Each file row:  <span class="fp-filename">\s*<a href="...">name</a>\s*</span>
    # (folder rows have an EMPTY fp-filename span, so the required <a href> skips them.)
    for m in re.finditer(
            r'<span class="fp-filename">\s*<a href="([^"]+)">([^<]*)</a>', page):
        url, rawname = m.group(1), m.group(2)
        name = _strip_tags(rawname)
        if not name:
            continue
        files.append({
            "name": name,
            "url": url,
            "is_file": True,
        })
    return files


def _resolve_file_url(s, url: str) -> str:
    """If `url` is a module link, follow its 303 to the real pluginfile.php URL."""
    if "/pluginfile.php/" in url:
        return url
    r = s.get(url, allow_redirects=False)
    if r.status_code in (301, 302, 303, 307) and r.headers.get("Location"):
        return r.headers["Location"]
    return url


# ---------------------------------------------------------------------------
# Parsing helpers (Moodle HTML)
# ---------------------------------------------------------------------------
def fetch_dashboard() -> str:
    return _get(f"{State.base_url}/my/").text


def parse_courses(page_html: str):
    """Extract (id, name) pairs from the dashboard /my/ page."""
    seen = {}
    for m in re.finditer(r'<a[^>]*title="([^"]+)"[^>]*href="[^"]*course/view\.php\?id=(\d+)"', page_html):
        name, cid = _clean_name(m.group(1)), m.group(2)
        if cid not in seen and name:
            seen[cid] = name
    return [{"id": int(cid), "name": name}
            for cid, name in sorted(seen.items(), key=lambda x: int(x[0]))]


def fetch_course(course_id: int) -> str:
    return _get(f"{State.base_url}/course/view.php?id={course_id}").text


def _find_topics_ul(soup):
    """Return the <ul class="topics" data-for="course_sectionlist"> or None."""
    return soup.find(
        "ul",
        class_="topics",
        attrs={"data-for": "course_sectionlist"},
    )


def _activity_file(activity) -> dict:
    """Build a single file dict from one <div class="activity-item">."""
    # href link inside the activity div
    link = activity.find("a", href=True)
    url = link["href"] if link else None

    # <span class="accesshide">...</span> inside the activity div
    hide_span = activity.find("span", class_="accesshide")
    access_type = hide_span.get_text(strip=True) if hide_span else None

    # module type from the activitytitle class, e.g. "modtype_resource"
    title_div = activity.find("div", class_="activitytitle")
    modtype = None
    if title_div is not None:
        classes = title_div.get("class") or []
        if not isinstance(classes, list):
            classes = [classes]
        for cls in classes:
            m = re.match(r"modtype_(\w+)$", cls)
            if m:
                modtype = m.group(1)
                break

    # module id from the hidden bulk-select checkbox
    checkbox = activity.find("input", attrs={"data-id": True})
    module_id = checkbox.get("data-id") if checkbox else None

    return {
        "name": activity.get("data-activityname"),
        "url": url,
        "type": access_type,
        "modtype": modtype,
        "course_module_id": module_id,
        "is_folder": modtype == "folder",
    }


def extract_course_sections(html: str) -> list:
    """Parse an HTML page and extract the course sections (folders).

    Returns a list of dicts shaped like:
        [{"id": ..., "title": ..., "file_count": ...}, ...]
    """
    soup = BeautifulSoup(html, "html.parser")
    topics_ul = _find_topics_ul(soup)

    sections = []
    if topics_ul is not None:
        for li in topics_ul.find_all("li", attrs={"data-for": "section"}):
            activities = li.find_all(
                "div",
                class_="activity-item",
                attrs={"data-region": "activity-card"},
            )
            sections.append({
                "id": li.get("data-id"),
                "title": li.get("data-sectionname"),
                "file_count": len(activities),
            })

    return sections


def extract_section_files(html: str, section_id) -> list:
    """Parse an HTML page and extract the files inside one section.

    Raises RuntimeError if the section is not found in the page.
    """
    soup = BeautifulSoup(html, "html.parser")
    topics_ul = _find_topics_ul(soup)

    if topics_ul is not None:
        for li in topics_ul.find_all("li", attrs={"data-for": "section"}):
            if li.get("data-id") != str(section_id):
                continue
            files = []
            for activity in li.find_all(
                "div",
                class_="activity-item",
                attrs={"data-region": "activity-card"},
            ):
                files.append(_activity_file(activity))
            return files

    raise RuntimeError(f"Section {section_id} not found in this course.")


# ---------------------------------------------------------------------------
# MCP server thread (runs in the background)
# ---------------------------------------------------------------------------
class MCPServerThread(threading.Thread):
    def __init__(self, port: int, on_ready, on_error):
        super().__init__(daemon=True)
        self.port = port
        self.on_ready = on_ready      # called with (host, port) when serving
        self.on_error = on_error      # called with an error message

    def run(self):
        try:
            import uvicorn
            from mcp.server.mcpserver import MCPServer

            server = MCPServer(
                name="moodle-mcp",
                title="Moodle MCP Server",
                description="List Moodle courses, browse course files, and download them.",
                instructions=(
                    "Typical workflow:\n"
                    "1. Call list_courses (no arguments) to get the course ids.\n"
                    "2. Call list_course_sections(course_id=...) to see the sections "
                    "(folders) of a course. Then call list_section_files(course_id=..., "
                    "section_id=...) to see the files inside one section. Modules with "
                    "type='folder' are sub-folders: call list_folder_files(module_id=...) "
                    "on them to list the files they contain.\n"
                    "3. Call download_file(url=..., save_dir=...) with a file url from "
                    "the results above to save it to disk; pass save_dir to choose where "
                    "the file is stored (it is created if it does not exist).\n"
                    "If a tool returns {'error': ...}, show that message to the user. "
                    "A 'Not authenticated' / HTTP 401 error means the Moodle session "
                    "cookie has expired and must be updated in the UI."
                ),
            )
            register_tools(server)
            starlette_app = server.streamable_http_app(stateless_http=True, json_response=True)

            config = uvicorn.Config(starlette_app, host="127.0.0.1", port=self.port, log_level="warning")
            srv = uvicorn.Server(config)
            self.uvicorn_server = srv                # expose for the Stop button
            self.on_ready("127.0.0.1", self.port)    # notify UI before blocking
            srv.run()                              # blocks until the server stops
        except Exception as e:  # noqa: BLE001
            import traceback
            self.on_error(f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}")


def register_tools(server):
    """Attach the MCP tools to the server object."""

    @server.tool()
    def list_courses() -> str:
        """List all Moodle courses visible to the logged-in user. Call this first
        (no arguments needed) to discover which courses exist and their ids.

        Returns a JSON array, one object per course, e.g.:
            [
                {"id": 1002, "name": "BG Allgemeine Informationen"},
                {"id": 112,  "name": "BG MA-Mittelstufe HAN"}
            ]

        The integer 'id' values are what you pass as course_id to
        list_course_sections and list_section_files."""
        try:
            return json.dumps(parse_courses(fetch_dashboard()), ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    def list_course_sections(course_id: int) -> str:
        """List the sections (folders) of a Moodle course. Use this first, then
        call list_section_files to see the files inside one section.

        Arguments:
            course_id: integer id of the course, as returned by list_courses.

        Returns a JSON object, e.g.:
            {
              "course_id": 1002,
              "sections": [
                {"id": "9231", "title": "Allgemeine Informationen", "file_count": 6},
                {"id": "9230", "title": "Allgemeines", "file_count": 0}
              ]
            }

        Each section has an 'id', a 'title' and a 'file_count' (the number of
        files/activities it contains). Pass a section 'id' to list_section_files
        to see its files."""
        try:
            data = fetch_course(course_id)
            sections = extract_course_sections(data)
            return json.dumps({"course_id": course_id, "sections": sections},
                              ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    def list_section_files(course_id: int, section_id: int) -> str:
        """List the files inside one section (folder) of a Moodle course.

        Arguments:
            course_id:  integer id of the course, as returned by list_courses.
            section_id: integer id of the section, as returned by
                        list_course_sections.

        Returns a JSON object, e.g.:
            {
              "course_id": 1002,
              "section_id": "9231",
              "files": [
                {"name": "Handreichung des HNBK",
                 "url": "https://moodle-hnbk.de/mod/resource/view.php?id=46719",
                 "type": "Datei", "modtype": "resource",
                 "course_module_id": "46719", "is_folder": false}
              ]
            }

        Regular files have a 'url' that can be passed directly to download_file.
        Modules with modtype='folder' (marked "is_folder": true) are themselves
        sub-folders: pass their 'course_module_id' to list_folder_files to see the
        files inside them."""
        try:
            data = fetch_course(course_id)
            files = extract_section_files(data, section_id)
            return json.dumps({"course_id": course_id, "section_id": section_id,
                               "files": files}, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    def download_file(url: str, save_dir: str = "", filename: str = "") -> str:
        """Download a file from Moodle and save it to disk.

        Arguments:
            url:      the file URL taken from list_section_files — either a module
                     link like /mod/resource/view.php?id=46719 or a direct
                     pluginfile.php URL (both work, resolved automatically).
            save_dir: directory where the file is saved. Created if it
                     does not exist. Defaults to the mcp server's current working
                     directory when omitted. Allways use your working directory.
            filename: OPTIONAL custom file name. Defaults to the file name
                     embedded in the URL.

        Returns JSON on success, e.g.:
            {"saved_to": "/home/user/downloads/file.pdf",
             "bytes": 483009,
             "content_type": "application/pdf"}
        ('saved_to' is an absolute path.)

        On failure returns {"error": "..."} — e.g. 'HTTP 401' if the session
        cookie expired, or a message if the URL could not be resolved."""
        try:
            s = _session()
            real_url = _resolve_file_url(s, url)
            r = s.get(real_url, allow_redirects=True)
            if r.status_code != 200 or not r.content:
                return json.dumps({"error": f"HTTP {r.status_code}"}, ensure_ascii=False)
            name = filename or os.path.basename(real_url.split("?")[0]) or "download.bin"
            name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
            directory = save_dir if save_dir else "."
            os.makedirs(directory, exist_ok=True)
            path = os.path.join(directory, name)
            with open(path, "wb") as f:
                f.write(r.content)
            return json.dumps({
                "saved_to": path,
                "bytes": len(r.content),
                "content_type": r.headers.get("Content-Type"),
            }, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    def list_folder_files(module_id: int) -> str:
        """List the files inside a Moodle folder activity (a sub-folder in a course).

        Use this to drill into a module that list_section_files flagged with
        modtype='folder' / "is_folder": true — pass its 'course_module_id'.

        Arguments:
            module_id: integer id of the folder activity, as returned by
                       list_section_files (field 'course_module_id').

        Returns a JSON object, e.g.:
            {"module_id": 144316,
             "files": [
               {"name": "2026-09-22 Tafelbild 1.jpg",
                "url": "https://moodle-hnbk.de/pluginfile.php/...?forcedownload=1",
                "is_file": true}
             ]}

        Each file's 'url' can be passed directly to download_file."""
        try:
            files = fetch_folder_files(module_id)
            return json.dumps({"module_id": module_id, "files": files},
                              ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tkinter UI
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Moodle MCP Server")
        root.geometry("560x420")
        root.minsize(480, 340)

        tk.Label(root,
                 text="Moodle session cookie — paste 'MoodleSession=…' or just the raw value:",
                 anchor="w").pack(fill="x", padx=12, pady=(12, 2))
        self.cookie_var = tk.StringVar()
        cookie_frame = tk.Frame(root)
        cookie_frame.pack(fill="x", padx=12)
        self.cookie_entry = tk.Entry(cookie_frame, textvariable=self.cookie_var, font=("TkDefaultFont", 10))
        self.cookie_entry.pack(side="left", fill="x", expand=True)
        tk.Button(cookie_frame, text="Paste from clipboard", command=self._paste_cookie).pack(side="left", padx=6)
        self.check_btn = tk.Button(cookie_frame, text="Check", command=self._check_cookie)
        self.check_btn.pack(side="left", padx=6)

        self.status = tk.Label(root, text="No cookie set.", anchor="w", fg="#555")
        self.status.pack(fill="x", padx=12, pady=(6, 0))

        info_frame = tk.Frame(root)
        info_frame.pack(fill="both", expand=True, padx=12, pady=12)
        self.port_label = tk.Label(info_frame, text="Serving on:  —")
        self.port_label.pack(anchor="w")
        self.url_label = tk.Label(info_frame, text="MCP endpoint:  —", fg="#0366d6")
        self.url_label.pack(anchor="w", pady=(4, 0))
        tk.Label(info_frame, text="Any MCP client (Claude Desktop, Cursor, etc.) can connect to the URL above.",
                 fg="#888", wraplength=520).pack(anchor="w", pady=(10, 0))

        btn_frame = tk.Frame(root)
        btn_frame.pack(fill="x", padx=12, pady=(0, 12))
        self.start_btn = tk.Button(btn_frame, text="Start server", command=self._start_server, state="disabled")
        self.start_btn.pack(side="left")
        self.stop_btn = tk.Button(btn_frame, text="Stop server", state="disabled", command=self._stop_server)
        self.stop_btn.pack(side="right")

        self.log_text = tk.Text(root, height=8, font=("TkFixedFont", 9), state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=False, padx=12, pady=(0, 12))

        self.cookie_var.trace_add("write", lambda *_: self._on_cookie_change())
        self.server_thread = None
        self.uvicorn_server = None

    def _log(self, msg: str):
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"{msg}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _paste_cookie(self):
        try:
            self.cookie_var.set(self.root.clipboard_get().strip())
        except tk.TclError:
            pass

    def _on_cookie_change(self, *_):
        State.cookie = _normalize_cookie(self.cookie_var.get())
        if State.cookie and self.server_thread is None:
            self.start_btn.config(state="normal")

    def _check_cookie(self):
        """Verify the cookie by loading the dashboard in a background thread."""
        if not State.cookie:
            self.status.config(text="No cookie set.", fg="#555")
            return
        self.check_btn.config(state="disabled")
        self.status.config(text="Checking cookie …", fg="#0366d6")

        def worker():
            try:
                r = _get(f"{State.base_url}/my/")
                m = re.search(
                    r'Sie sind angemeldet als\s+(?:<a[^>]*>)?([^<]+?)</a>|Sie sind angemeldet als\s+([^<]+)\s*\(Abmelden\)',
                    r.text)
                who = (m.group(1) or m.group(2)).strip() if m else "?"
                self.root.after(0, lambda: (
                    self.status.config(text=f"Cookie valid — logged in as {who}", fg="#1a7f3b"),
                    self._log(f"Cookie check OK: logged in as {who}")))
            except RuntimeError as e:
                self.root.after(0, lambda: (
                    self.status.config(text="Cookie not valid.", fg="#c62828"),
                    self._log("Cookie check failed: " + str(e))))
            except Exception as e:  # noqa: BLE001
                self.root.after(0, lambda: (
                    self.status.config(text=f"Check error: {e}", fg="#c62828"),
                    self._log(f"Cookie check error: {e}")))
            finally:
                self.root.after(0, lambda: self.check_btn.config(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    def _start_server(self):
        port = 8765
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self._log(f"Starting MCP server on 127.0.0.1:{port} …")
        self.port_label.config(text=f"Serving on:  127.0.0.1:{port}")
        self.url_label.config(text=f"MCP endpoint:  http://127.0.0.1:{port}/mcp")

        def on_ready(host, port_):
            self.root.after(0, lambda: (
                self._log(f"Server is up. Endpoint: http://{host}:{port_}/mcp"),
                self.status.config(text="Running.", fg="#1a7f3b")))

        def on_error(msg):
            self.root.after(0, lambda: (
                self._log("ERROR:\n" + msg),
                self.start_btn.config(state="normal"),
                self.stop_btn.config(state="disabled"),
                self.status.config(text="Failed to start.", fg="#c62828")))

        self.server_thread = MCPServerThread(port, on_ready, on_error)
        self.server_thread.start()

    def _stop_server(self):
        srv = getattr(self.server_thread, "uvicorn_server", None) if self.server_thread else None
        if srv is not None:
            srv.should_exit = True
            self._log("Stopping server …")
        else:
            self._log("No active uvicorn handle; thread will end when the app closes.")
        self.stop_btn.config(state="disabled")
        self.start_btn.config(state="normal")
        self.status.config(text="Stopped.", fg="#888")

    def _on_close(self, *_):
        try:
            srv = getattr(self.server_thread, "uvicorn_server", None) if self.server_thread else None
            if srv is not None:
                srv.should_exit = True
        except Exception:
            pass
        self.root.destroy()


def main():
    root = tk.Tk()
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app._on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
