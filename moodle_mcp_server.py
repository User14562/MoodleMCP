#!/usr/bin/env python3
"""
Moodle MCP Server
=================
A tiny MCP (Model Context Protocol) server that lets an AI agent list your
Moodle courses, browse the folders/files inside a course, and download files.

It can use an existing MoodleSession cookie or complete Microsoft sign-in in a
temporary browser window and import the Moodle session cookie automatically.

Run it:  python moodle_mcp_server.py
"""

from __future__ import annotations

import html as _html
import json
import logging
from collections import deque
import ipaddress
import os
import re
import socket
import threading
import time
import tkinter as tk
import zipfile
from io import BytesIO
from functools import wraps
from urllib.parse import unquote, urljoin, urlparse
from xml.etree import ElementTree
from bs4 import BeautifulSoup


# ---------------------------------------------------------------------------
# Shared state (the cookie is set from the UI; tools read it live)
# ---------------------------------------------------------------------------
class State:
    cookie = ""            # e.g. "MoodleSession=abc123"
    webservice_token = ""
    base_url = "https://moodle-hnbk.de"


class _MemoryLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = deque(maxlen=500)

    def emit(self, record):
        self.messages.append(self.format(record))

    def get_messages(self):
        self.acquire()
        try:
            return list(self.messages)
        finally:
            self.release()


def _configure_logging():
    logger = logging.getLogger("moodle_mcp")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = _MemoryLogHandler()
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    else:
        handler = next(
            (item for item in logger.handlers
             if isinstance(item, _MemoryLogHandler)),
            None)
        if handler is None:
            handler = _MemoryLogHandler()
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
    return logger, handler


def _lan_ipv4_addresses() -> list[str]:
    addresses = set()
    for result in socket.getaddrinfo(
            socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
        address = result[4][0]
        parsed = ipaddress.ip_address(address)
        if not (parsed.is_loopback or parsed.is_link_local or parsed.is_unspecified):
            addresses.add(address)
    return sorted(addresses)


_LOGGER, _LOG_HANDLER = _configure_logging()


def _logged_tool(tool_name: str):
    """Log MCP tool access without recording arguments or Moodle content."""
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            _LOGGER.info("MCP tool started: %s", tool_name)
            try:
                result = func(*args, **kwargs)
                try:
                    payload = json.loads(result) if isinstance(result, str) else result
                except (TypeError, ValueError):
                    payload = None
                if isinstance(payload, dict) and payload.get("error"):
                    _LOGGER.warning("MCP tool failed: %s", tool_name)
                else:
                    _LOGGER.info("MCP tool completed: %s", tool_name)
                return result
            except Exception:
                _LOGGER.exception("MCP tool raised an exception: %s", tool_name)
                raise
        return wrapped
    return decorate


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
    url = _same_origin_url(url)
    if "/pluginfile.php/" in url:
        return url
    return _get_moodle(s, url).url


def _same_origin_url(url: str) -> str:
    """Resolve a Moodle URL and reject URLs that could receive the session cookie."""
    resolved = urljoin(f"{State.base_url}/", url)
    expected = urlparse(State.base_url)
    actual = urlparse(resolved)
    if actual.scheme != "https" or actual.netloc.lower() != expected.netloc.lower():
        raise ValueError("Only HTTPS URLs on the configured Moodle site are allowed.")
    return resolved


def _get_moodle(session, url: str, **kwargs):
    """Follow Moodle redirects without ever forwarding the session cookie off-site."""
    current = _same_origin_url(url)
    for _ in range(6):
        response = session.get(current, allow_redirects=False, **kwargs)
        if response.status_code not in (301, 302, 303, 307, 308):
            return response
        location = response.headers.get("Location")
        if not location:
            return response
        response.close()
        current = _same_origin_url(urljoin(current, location))
    raise RuntimeError("Too many redirects while requesting a Moodle file.")


def _html_text(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    for node in soup(["script", "style", "noscript"]):
        node.decompose()
    return re.sub(r"\n{2,}", "\n", soup.get_text(separator="\n", strip=True))


def _images_in(node) -> list:
    if node is None:
        return []
    return [
        {
            "url": urljoin(f"{State.base_url}/", image["src"]),
            "alt": image.get("alt", ""),
            "title": image.get("title", ""),
        }
        for image in node.find_all("img", src=True)
    ]


def extract_file_text(content: bytes, filename: str) -> str:
    """Extract text from common document formats without writing the file to disk."""
    extension = os.path.splitext(filename.lower())[1]
    if extension in {".txt", ".md", ".csv", ".json", ".xml", ".log"}:
        return content.decode("utf-8-sig", errors="replace")
    if extension in {".html", ".htm"}:
        return _html_text(content.decode("utf-8", errors="replace"))
    if extension == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise RuntimeError(
                "PDF text extraction requires pypdf. Install it with: pip install pypdf"
            ) from exc
        reader = PdfReader(BytesIO(content))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    if extension in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}:
        try:
            from PIL import Image
            import pytesseract
        except ImportError as exc:
            raise RuntimeError(
                "Image OCR requires Pillow and pytesseract, plus the Tesseract "
                "OCR engine. Install Python packages with: pip install Pillow pytesseract"
            ) from exc
        return pytesseract.image_to_string(Image.open(BytesIO(content)))

    xml_text = []
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            if extension == ".docx":
                paths = ["word/document.xml"]
            elif extension == ".pptx":
                paths = sorted(
                    (path for path in archive.namelist()
                     if re.fullmatch(r"ppt/slides/slide\d+\.xml", path)),
                    key=lambda path: int(re.search(r"slide(\d+)", path).group(1)),
                )
            elif extension == ".xlsx":
                shared_strings = []
                if "xl/sharedStrings.xml" in archive.namelist():
                    shared_root = ElementTree.fromstring(
                        archive.read("xl/sharedStrings.xml"))
                    shared_strings = [
                        "".join(
                            node.text or ""
                            for node in item.iter()
                            if node.tag.rsplit("}", 1)[-1] == "t"
                        )
                        for item in shared_root
                    ]
                paths = sorted(
                    (path for path in archive.namelist()
                     if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", path)),
                    key=lambda path: int(re.search(r"sheet(\d+)", path).group(1)),
                )
                for path in paths:
                    root = ElementTree.fromstring(archive.read(path))
                    for row in root.iter():
                        if row.tag.rsplit("}", 1)[-1] != "row":
                            continue
                        cells = []
                        for cell in row:
                            if cell.tag.rsplit("}", 1)[-1] != "c":
                                continue
                            value = next(
                                (child.text or "" for child in cell
                                 if child.tag.rsplit("}", 1)[-1] == "v"),
                                "",
                            )
                            if cell.get("t") == "s" and value:
                                value = shared_strings[int(value)]
                            elif cell.get("t") == "inlineStr":
                                value = "".join(
                                    node.text or ""
                                    for node in cell.iter()
                                    if node.tag.rsplit("}", 1)[-1] == "t"
                                )
                            cells.append(value)
                        if any(cells):
                            xml_text.append("\t".join(cells))
            elif extension == ".odt":
                paths = ["content.xml"]
            else:
                paths = []
            for path in paths:
                root = ElementTree.fromstring(archive.read(path))
                paragraphs = []
                for paragraph in root.iter():
                    if paragraph.tag.rsplit("}", 1)[-1] in {"p", "h"}:
                        text = "".join(
                            child.text or ""
                            for child in paragraph.iter()
                            if child.tag.rsplit("}", 1)[-1] in {"t", "span"}
                        ).strip()
                        if text:
                            paragraphs.append(text)
                xml_text.extend(paragraphs)
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError):
        if extension in {".docx", ".pptx", ".xlsx", ".odt"}:
            raise ValueError(f"The {extension} document is corrupt or unreadable.")
    if extension in {".docx", ".pptx", ".xlsx", ".odt"}:
        return "\n".join(xml_text)
    raise ValueError(
        f"Text extraction for {extension or 'this file type'} is not supported."
    )


def _extract_rubric(soup):
    rubric = soup.find(class_=re.compile(r"\bgradingform_rubric\b"))
    if rubric is None:
        return []
    criteria = []
    for criterion in rubric.find_all(class_=re.compile(r"\bcriterion\b")):
        name_node = criterion.find(class_=re.compile(r"\bcriterionname\b"))
        description_node = criterion.find(class_=re.compile(r"\bcriteriondescription\b"))
        levels = []
        for level in criterion.find_all(class_=re.compile(r"\blevel\b")):
            definition = level.find(class_=re.compile(r"\bdefinition\b"))
            score = level.find(class_=re.compile(r"\bscore\b"))
            levels.append({
                "score": score.get_text(" ", strip=True) if score else "",
                "description": definition.get_text(" ", strip=True) if definition else
                               level.get_text(" ", strip=True),
            })
        criteria.append({
            "name": name_node.get_text(" ", strip=True) if name_node else "",
            "description": description_node.get_text(" ", strip=True)
                           if description_node else "",
            "levels": levels,
        })
    return criteria


def parse_assignment_details(page_html: str, module_id: int) -> dict:
    """Extract student-visible assignment instructions, status, files and rubric."""
    soup = BeautifulSoup(page_html, "html.parser")
    intro = (soup.select_one(".activity-description") or
             soup.select_one("#intro") or
             soup.select_one(".box.generalbox"))
    description_html = str(intro) if intro else ""
    description = _html_text(description_html)
    images = _images_in(intro)

    status = {}
    status_table = soup.find(
        lambda tag: tag.name == "table" and
        "submissionstatus" in " ".join(tag.get("class", [])).lower()
    )
    if status_table:
        for row in status_table.find_all("tr"):
            cells = row.find_all(["th", "td"], recursive=False)
            if len(cells) >= 2:
                label = cells[0].get_text(" ", strip=True).rstrip(":")
                value = cells[1].get_text(" ", strip=True)
                if label:
                    status[label] = value

    files = []
    for link in soup.find_all("a", href=True):
        href = urljoin(f"{State.base_url}/", link["href"])
        if "/pluginfile.php/" not in href:
            continue
        path = urlparse(href).path
        role = ("submission" if "/assignsubmission_file/submission_files/" in path
                else "assignment_material")
        files.append({
            "name": link.get_text(" ", strip=True) or os.path.basename(path),
            "url": href,
            "role": role,
        })

    criteria = _extract_rubric(soup)
    grading_links = []
    for link in soup.find_all("a", href=True):
        href = urljoin(f"{State.base_url}/", link["href"])
        if "grade/grading/" in urlparse(href).path:
            try:
                grading_links.append(_same_origin_url(href))
            except ValueError:
                continue
    return {
        "module_id": module_id,
        "title": soup.title.get_text(" ", strip=True) if soup.title else "",
        "description": description,
        "description_html": description_html,
        "images": images,
        "status": status,
        "files": files,
        "criteria": criteria,
        "grading_criteria_links": list(dict.fromkeys(grading_links)),
    }


def _moodle_webservice_request(session, function: str, data: dict):
    if not State.webservice_token:
        raise RuntimeError(
            "Set a Moodle web-service token in the server window to use upload tools."
        )
    payload = {
        "wstoken": State.webservice_token,
        "wsfunction": function,
        "moodlewsrestformat": "json",
    }
    payload.update(data)
    response = session.post(
        f"{State.base_url}/webservice/rest/server.php",
        data=payload,
        timeout=60,
    )
    response.raise_for_status()
    result = response.json()
    if isinstance(result, dict) and (result.get("exception") or result.get("errorcode")):
        raise RuntimeError(result.get("message", "Moodle web-service request failed."))
    return result


def _download_moodle_bytes(url: str, max_bytes: int = 25_000_000):
    session = _session()
    response = _get_moodle(session, url, stream=True, timeout=60)
    if response.status_code == 401 or "login/index.php" in response.url:
        raise RuntimeError(
            "Not authenticated. Update the Moodle session cookie in the server window."
        )
    response.raise_for_status()
    content = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        content.extend(chunk)
        if len(content) > max_bytes:
            raise ValueError(f"File exceeds the {max_bytes}-byte text extraction limit.")
    disposition = response.headers.get("Content-Disposition", "")
    filename_match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', disposition, re.I)
    filename = unquote(filename_match.group(1)) if filename_match else ""
    if not filename:
        filename = unquote(os.path.basename(urlparse(response.url).path))
    return bytes(content), filename or "download"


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
    """Extract common metadata and any visible description from an activity."""

    # <span class="accesshide">...</span> inside the activity div
    hide_span = activity.find("span", class_="accesshide")
    access_type = hide_span.get_text(strip=True) if hide_span else None

    # module type from the activitytitle class, e.g. "modtype_resource"
    title_div = activity.find("div", class_="activitytitle")
    modtype = None
    activity_wrapper = activity.find_parent("li", attrs={"data-for": "cmitem"})
    type_element = title_div or activity_wrapper
    if type_element is not None:
        classes = type_element.get("class") or []
        if not isinstance(classes, list):
            classes = [classes]
        for cls in classes:
            m = re.match(r"modtype_(\w+)$", cls)
            if m:
                modtype = m.group(1)
                break

    # Labels and inline activities have no title link; don't mistake links in
    # their description for the activity's own URL.
    title_link = title_div.find("a", href=True) if title_div is not None else None
    url = title_link["href"] if title_link else None

    # module id from the hidden bulk-select checkbox
    checkbox = activity.find("input", attrs={"data-id": True})
    module_id = checkbox.get("data-id") if checkbox else None

    description_node = activity.find(
        "div", class_=re.compile(r"\bactivity-altcontent\b"))
    description = ""
    if description_node is not None:
        description = description_node.get_text(separator="\n", strip=True)
        description = re.sub(r"\n{2,}", "\n", description)

    details = {
        "name": activity.get("data-activityname"),
        "url": url,
        "type": access_type or modtype,
        "modtype": modtype,
        "course_module_id": module_id,
        "is_folder": modtype == "folder",
    }
    if description:
        details["description"] = description
    if description_node is not None:
        details["description_html"] = str(description_node)
    images = _images_in(description_node)
    if images:
        details["images"] = images
    return details


def extract_course_contents(html: str) -> list:
    """Extract each course section and all its activities, including label text."""
    soup = BeautifulSoup(html, "html.parser")
    topics_ul = _find_topics_ul(soup)
    if topics_ul is None:
        return []

    sections = []
    for li in topics_ul.find_all("li", attrs={"data-for": "section"}):
        activities = li.find_all(
            "div",
            class_="activity-item",
            attrs={"data-region": "activity-card"},
        )
        sections.append({
            "id": li.get("data-id"),
            "title": li.get("data-sectionname"),
            "activities": [_activity_file(activity) for activity in activities],
        })
    return sections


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
                description="Browse Moodle courses, read course activities and download files.",
                instructions=(
                    "Typical workflow:\n"
                    "1. Call list_courses (no arguments) to get the course ids.\n"
                    "2. Call list_course_contents(course_id=...) to see all sections, "
                    "activity types, and visible descriptions/text, including Moodle "
                    "labels such as exam-topic announcements. For file-only browsing, "
                    "use list_course_sections and list_section_files. Modules with "
                    "type='folder' are sub-folders: call list_folder_files(module_id=...) "
                    "on them to list the files they contain.\n"
                    "3. Call download_file(url=..., save_dir=...) with a file url from "
                    "the results above to save it to disk; pass save_dir to choose where "
                    "the file is stored (it is created if it does not exist).\n"
                    "4. Use read_file_text(url=...) for supported text extraction, and "
                    "get_assignment_details(module_id=...) for assignment instructions, "
                    "visible submission status, files and rubric criteria.\n"
                    "5. upload_assignment_file(module_id=..., file_path=...) saves a "
                    "file as a draft only; it never submits the assignment for grading. "
                    "It requires a configured Moodle web-service token and enabled "
                    "mod_assign_save_submission / file upload services.\n"
                    "MCP tool access is kept in memory and can be viewed in the UI. "
                    "The access log does not include cookies, arguments, or Moodle content.\n"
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
    @_logged_tool("list_courses")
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
    @_logged_tool("list_course_sections")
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
    @_logged_tool("list_section_files")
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
    @_logged_tool("download_file")
    def download_file(url: str, save_dir: str = "", filename: str = "") -> str:
        """Download a file from Moodle and save it to disk.

        Arguments:
            url:      the file URL taken from list_section_files — either a module
                     link like /mod/resource/view.php?id=46719 or a direct
                     pluginfile.php URL (both work, resolved automatically).
            save_dir: OPTIONAL directory where the file is saved. Created if it
                     does not exist. Defaults to the server's current working
                     directory when omitted.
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
            r = _get_moodle(s, real_url)
            if "login/index.php" in r.url:
                raise RuntimeError(
                    "Not authenticated. Update the Moodle session cookie in the server window."
                )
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
    @_logged_tool("list_folder_files")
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

    @server.tool()
    @_logged_tool("list_course_contents")
    def list_course_contents(course_id: int) -> str:
        """List every section and activity in a course, including inline text.

        Unlike list_section_files, this includes Moodle labels such as exam topic
        announcements, their formatted text, assignment activities, links,
        resources, and folders.
        """
        try:
            sections = extract_course_contents(fetch_course(course_id))
            return json.dumps({"course_id": course_id, "sections": sections},
                              ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("read_file_text")
    def read_file_text(url: str, max_chars: int = 30000) -> str:
        """Download a Moodle file in memory and extract its readable text.

        Supports text, CSV, JSON, HTML, DOCX, PPTX, XLSX and ODT. PDF extraction
        needs pypdf; image OCR needs Pillow, pytesseract and the Tesseract engine.
        Files larger than 25 MB are refused.
        The URL must belong to the configured Moodle site.
        """
        try:
            if max_chars < 1 or max_chars > 100000:
                raise ValueError("max_chars must be between 1 and 100000.")
            content, filename = _download_moodle_bytes(url)
            text = extract_file_text(content, filename)
            return json.dumps({
                "filename": filename,
                "characters": len(text),
                "text": text[:max_chars],
                "truncated": len(text) > max_chars,
            }, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("get_assignment_details")
    def get_assignment_details(module_id: int) -> str:
        """Read a Moodle assignment's instructions, visible status, files and rubric.

        The module_id is the course-module id from list_course_contents. Results
        depend on the permissions and student-visible content of the Moodle login.
        """
        try:
            if module_id <= 0:
                raise ValueError("module_id must be a positive integer.")
            page = _get(
                f"{State.base_url}/mod/assign/view.php?id={module_id}"
            ).text
            details = parse_assignment_details(page, module_id)
            for grading_url in details["grading_criteria_links"]:
                grading_page = _get(grading_url).text
                criteria = _extract_rubric(BeautifulSoup(grading_page, "html.parser"))
                if criteria:
                    details["criteria"].extend(criteria)
            return json.dumps(details, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("upload_assignment_file")
    def upload_assignment_file(
        module_id: int,
        file_path: str,
        replace_existing: bool = False,
    ) -> str:
        """Save a local file as an assignment submission draft (never submits it).

        Requires a Moodle web-service token entered in the local server window,
        with file upload and mod_assign_save_submission enabled for that token.
        Existing submitted files are preserved unless replace_existing is true.
        """
        try:
            if module_id <= 0:
                raise ValueError("module_id must be a positive integer.")
            local_path = os.path.abspath(os.path.expanduser(file_path))
            if not os.path.isfile(local_path):
                raise ValueError("file_path must point to an existing regular file.")
            file_size = os.path.getsize(local_path)
            if not file_size:
                raise ValueError("The selected file is empty.")
            if file_size > 50_000_000:
                raise ValueError("Files larger than 50 MB cannot be uploaded.")
            if not State.webservice_token:
                raise RuntimeError(
                    "Set a Moodle web-service token in the server window first."
                )

            session = _session()
            assignment_page = session.get(
                f"{State.base_url}/mod/assign/view.php?id={module_id}",
                timeout=60,
            )
            if assignment_page.status_code == 401 or "login/index.php" in assignment_page.url:
                raise RuntimeError(
                    "Not authenticated. Update the Moodle session cookie in the server window."
                )
            assignment_page.raise_for_status()
            soup = BeautifulSoup(assignment_page.text, "html.parser")
            course_ids = []
            body = soup.body
            if body and body.get("data-courseid", "").isdigit():
                course_ids.append(int(body["data-courseid"]))
            for link in soup.find_all("a", href=True):
                match = re.search(r"/course/view\.php\?id=(\d+)", link["href"])
                if match:
                    course_ids.append(int(match.group(1)))
            if not course_ids:
                raise RuntimeError("Could not identify the assignment's course.")

            assignment_id = None
            for course_id in dict.fromkeys(course_ids):
                response = _moodle_webservice_request(
                    session,
                    "mod_assign_get_assignments",
                    {"courseids[0]": course_id},
                )
                for course in response.get("courses", []):
                    for assignment in course.get("assignments", []):
                        if int(assignment.get("cmid", -1)) == module_id:
                            assignment_id = int(assignment["id"])
                            break
                if assignment_id is not None:
                    break
            if assignment_id is None:
                raise RuntimeError(
                    "Moodle did not return this assignment via mod_assign_get_assignments. "
                    "Check that the web-service token has access to that service and course."
                )

            details = parse_assignment_details(assignment_page.text, module_id)
            existing_files = [
                item for item in details["files"] if item["role"] == "submission"
            ]
            if existing_files and not replace_existing:
                raise RuntimeError(
                    "This assignment already has submitted file(s). Set "
                    "replace_existing=true only if you intend to replace its file list."
                )

            with open(local_path, "rb") as file_handle:
                upload_response = session.post(
                    f"{State.base_url}/webservice/upload.php",
                    params={"token": State.webservice_token},
                    files={"file_1": (os.path.basename(local_path), file_handle)},
                    timeout=120,
                )
            if upload_response.status_code >= 400:
                raise RuntimeError(
                    f"Moodle's file-upload endpoint returned HTTP "
                    f"{upload_response.status_code}."
                )
            uploaded = upload_response.json()
            if isinstance(uploaded, dict) and uploaded.get("error"):
                raise RuntimeError(str(uploaded["error"]))
            if not isinstance(uploaded, list) or not uploaded:
                raise RuntimeError("Moodle returned an unexpected upload response.")
            draft_item_id = int(uploaded[0]["itemid"])

            warnings = _moodle_webservice_request(
                session,
                "mod_assign_save_submission",
                {
                    "assignmentid": assignment_id,
                    "plugindata[files_filemanager]": draft_item_id,
                },
            )
            if warnings:
                raise RuntimeError(
                    "Moodle uploaded the file to a draft area but could not save it "
                    f"to the assignment: {json.dumps(warnings, ensure_ascii=False)}"
                )
            return json.dumps({
                "module_id": module_id,
                "filename": os.path.basename(local_path),
                "bytes": file_size,
                "saved_as_draft": True,
                "submitted_for_grading": False,
                "message": "Draft saved. Review it in Moodle and submit it for grading there.",
            }, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tkinter UI
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Moodle MCP Server")
        root.geometry("560x590")
        root.minsize(480, 510)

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

        sign_in_frame = tk.Frame(root)
        sign_in_frame.pack(fill="x", padx=12, pady=(4, 0))
        self.browser_login_btn = tk.Button(
            sign_in_frame,
            text="Sign in with Microsoft (automatic)",
            command=self._start_browser_login)
        self.browser_login_btn.pack(side="left")
        tk.Label(
            root,
            text="Browser sign-in imports your session automatically. You can also paste an existing cookie above.",
            anchor="w",
            fg="#666",
            wraplength=530,
            justify="left").pack(fill="x", padx=12, pady=(4, 0))
        self.status = tk.Label(root, text="No cookie set.", anchor="w", fg="#555")
        self.status.pack(fill="x", padx=12, pady=(6, 0))

        tk.Label(root, text="Optional Moodle web-service token (required for uploads):",
                 anchor="w").pack(fill="x", padx=12, pady=(8, 2))
        self.webservice_token_var = tk.StringVar()
        self.webservice_token_entry = tk.Entry(
            root, textvariable=self.webservice_token_var, show="*",
            font=("TkDefaultFont", 10))
        self.webservice_token_entry.pack(fill="x", padx=12)
        self.webservice_token_var.trace_add(
            "write", lambda *_: setattr(State, "webservice_token",
                                        self.webservice_token_var.get().strip()))
        self.token_import_btn = tk.Button(
            root,
            text="Import newly created token from browser",
            command=self._start_token_import)
        self.token_import_btn.pack(anchor="w", padx=12, pady=(4, 0))
        tk.Label(
            root,
            text="Requires Moodle permission to create a token. Create it yourself in the browser; this app only imports the token Moodle displays once.",
            anchor="w",
            fg="#666",
            wraplength=530,
            justify="left").pack(fill="x", padx=12, pady=(2, 0))

        info_frame = tk.Frame(root)
        info_frame.pack(fill="both", expand=True, padx=12, pady=12)
        try:
            lan_addresses = _lan_ipv4_addresses()
            ip_text = ", ".join(lan_addresses) if lan_addresses else "unavailable"
        except OSError as e:
            ip_text = f"unavailable ({e})"
        self.ip_label = tk.Label(
            info_frame,
            text=f"LAN IPv4:  {ip_text}  (server remains localhost-only)",
            wraplength=520,
            justify="left")
        self.ip_label.pack(anchor="w")
        self.port_label = tk.Label(info_frame, text="Serving on:  —")
        self.port_label.pack(anchor="w")
        self.url_label = tk.Label(info_frame, text="MCP endpoint:  —", fg="#0366d6")
        self.url_label.pack(anchor="w", pady=(4, 0))
        tk.Button(info_frame, text="View access log",
                  command=self._show_access_log).pack(anchor="w", pady=(4, 0))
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
        self.browser_login_thread = None
        self.browser_login_cancel = None

    def _show_access_log(self):
        window = tk.Toplevel(self.root)
        window.title("Moodle MCP access log")
        window.geometry("720x360")

        text_frame = tk.Frame(window)
        text_frame.pack(fill="both", expand=True, padx=10, pady=10)
        log_text = tk.Text(text_frame, wrap="none", state="disabled")
        scrollbar = tk.Scrollbar(text_frame, command=log_text.yview)
        log_text.config(yscrollcommand=scrollbar.set)
        log_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        def refresh():
            messages = _LOG_HANDLER.get_messages()
            contents = "\n".join(messages) if messages else "(Access log is empty.)"
            log_text.config(state="normal")
            log_text.delete("1.0", "end")
            log_text.insert("end", contents)
            log_text.see("end")
            log_text.config(state="disabled")

        tk.Button(window, text="Refresh", command=refresh).pack(pady=(0, 10))
        refresh()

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

    def _start_browser_login(self):
        self._start_browser_flow(import_webservice_token=False)

    def _start_token_import(self):
        self._start_browser_flow(import_webservice_token=True)

    def _start_browser_flow(self, import_webservice_token):
        if self.browser_login_thread and self.browser_login_thread.is_alive():
            return
        self.browser_login_cancel = threading.Event()
        self.browser_login_btn.config(state="disabled")
        self.token_import_btn.config(state="disabled")
        if import_webservice_token:
            status = (
                "Sign in if needed, then create a web-service token in the browser. "
                "It will be imported when Moodle displays it.")
            log_message = "Starting temporary browser to import a newly created web-service token."
        else:
            status = "Complete Microsoft sign-in in the temporary browser window."
            log_message = "Starting temporary browser for Moodle Microsoft sign-in."
        self.status.config(text=status, fg="#0366d6")
        self._log(log_message)
        self.browser_login_thread = threading.Thread(
            target=self._browser_login_worker,
            args=(self.browser_login_cancel, import_webservice_token),
            daemon=True)
        self.browser_login_thread.start()

    def _browser_login_worker(self, cancel_event, import_webservice_token=False):
        cookie = None
        token = None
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
                        initial_url = (
                            f"{State.base_url}/admin/webservice/tokens.php"
                            if import_webservice_token and has_existing_session
                            else f"{State.base_url}/auth/oidc/?source=loginpage")
                        page.goto(
                            initial_url,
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
                                if cookie and import_webservice_token:
                                    page.goto(
                                        f"{State.base_url}/admin/webservice/tokens.php",
                                        wait_until="domcontentloaded",
                                        timeout=60000)
                                    while not cancel_event.is_set():
                                        if page.is_closed():
                                            error = (
                                                "Token browser was closed before "
                                                "Moodle displayed a new token.")
                                            break
                                        try:
                                            token_element = page.locator(
                                                "#copytoclipboardtoken")
                                            if token_element.count():
                                                token = (
                                                    token_element.text_content(
                                                        timeout=1000) or "").strip()
                                                if token:
                                                    break
                                        except PlaywrightError:
                                            if page.is_closed():
                                                error = (
                                                    "Token browser was closed before "
                                                    "Moodle displayed a new token.")
                                                break
                                        time.sleep(0.5)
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
                0, lambda: self._complete_browser_flow(
                    cookie, token, error, import_webservice_token))
        except tk.TclError:
            pass

    def _complete_browser_flow(self, cookie, token, error, import_webservice_token):
        self.browser_login_btn.config(state="normal")
        self.token_import_btn.config(state="normal")
        if cookie:
            self.cookie_var.set(cookie)
        if token:
            self.webservice_token_var.set(token)
            self._log("Imported newly created Moodle web-service token.")
        if error:
            self.status.config(text=error, fg="#c62828")
            self._log(error)
            return
        if import_webservice_token and not token:
            message = "Moodle did not display a newly created web-service token."
            self.status.config(text=message, fg="#c62828")
            self._log(message)
            return
        if not import_webservice_token and cookie:
            self._log("Microsoft sign-in succeeded; imported the Moodle session cookie.")
            self._check_cookie()
        elif import_webservice_token and token:
            self.status.config(
                text="New web-service token imported. The temporary browser was closed.",
                fg="#1a7f3b")
            self._log("Temporary token browser closed after import.")
        else:
            message = "Browser sign-in ended without an authenticated Moodle session."
            self.status.config(text=message, fg="#c62828")
            self._log(message)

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
        if self.browser_login_cancel is not None:
            self.browser_login_cancel.set()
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
