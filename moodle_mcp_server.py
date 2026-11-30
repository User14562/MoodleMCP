#!/usr/bin/env python3
"""
Moodle MCP Server
=================
A tiny MCP (Model Context Protocol) server that lets an AI agent list your
Moodle courses, browse the folders/files inside a course, and download files.

It can use an existing MoodleSession cookie or complete Microsoft sign-in in a
temporary browser window and import the Moodle session cookie automatically.
As an additional sign-in method it can redeem a Moodle-App QR login link once
(qrlogin key) and then authenticate durably through a web-service token
(wstoken) over Moodle's REST API — no browser login, no re-login.

Run it:  python moodle_mcp_server.py
"""

from __future__ import annotations

import base64
import binascii
import html as _html
import tempfile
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
from tkinter import ttk
import zipfile
from datetime import datetime, time as datetime_time, timedelta, timezone
from io import BytesIO
from functools import wraps
from typing import Literal
from typing_extensions import TypedDict
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse
from xml.etree import ElementTree
from bs4 import BeautifulSoup


# ---------------------------------------------------------------------------
# Shared state (the cookie is set from the UI; tools read it live)
# ---------------------------------------------------------------------------
class State:
    cookie = ""            # e.g. "MoodleSession=abc123"
    wstoken = ""           # durable web-service token obtained via QR login
    userid = 0             # Moodle user id from core_webservice_get_site_info
    token_user = ""        # display name resolved through the wstoken
    token_site = ""        # site name from core_webservice_get_site_info
    token_functions = None  # number of web-service functions the token may call
    base_url = "https://moodle-hnbk.de"
    logged_in_user = ""


class _MemoryLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = deque(maxlen=500)
        self.sequence = 0

    def emit(self, record):
        self.sequence += 1
        self.messages.append((self.sequence, self.format(record)))

    def get_messages_since(self, sequence):
        self.acquire()
        try:
            return [
                (message_sequence, message)
                for message_sequence, message in self.messages
                if message_sequence > sequence
            ]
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


def _extract_logged_in_user(html_text: str) -> str:
    patterns = (
        r"(?:You are logged in as|Logged in as)\s+(.+?)(?:\s+\(|\s+(?:Log out|Logout)\b|$)",
        r"Sie sind angemeldet als\s+(.+?)(?:\s+\(|\s+Abmelden\b|$)",
        r"Angemeldet als\s+(.+?)(?:\s+\(|\s+Abmelden\b|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, html_text, flags=re.IGNORECASE)
        if match:
            who = re.sub(r"\s+\(.*$", "", match.group(1)).strip(" \t\r\n.;")
            if who:
                return who
    return "?"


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


_CALENDAR_ISO_WITH_OFFSET = re.compile(
    r"^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$")
_CALENDAR_MAX_EVENTS = 50


class MoodleError(Exception):
    def __init__(self, function: str, code: str, message: str):
        self.function = function
        self.code = code
        self.message = message
        super().__init__(f"{function} failed ({code}): {message}")


class ToolValidationError(ValueError):
    def __init__(self, parameter: str, message: str):
        self.parameter = parameter
        super().__init__(message)


class RepeatSpec(TypedDict):
    repeats: int
    period_minutes: int


# ---------------------------------------------------------------------------
# Web-service token (wstoken) — additional sign-in method via QR login
#
# The Moodle-App QR login link has the form
#     moodlemobile://https://moodle-hnbk.de?qrlogin=<KEY>&userid=<ID>
# The qrlogin key is a time-limited, IP-bound one-time key (not a session
# cookie). It is redeemed for a durable web-service token (wstoken) through
# the unauthenticated AJAX web-service function
# tool_mobile_get_tokens_for_qr_login (POST /lib/ajax/service.php with a
# MoodleMobile user agent — Moodle >= 3.9; on older versions the legacy
# /admin/tool/mobile/launch.php redirect is used instead, it was removed in
# Moodle 5.0). The wstoken then authenticates all REST web-service calls and
# stays valid until it is explicitly revoked (or the Moodle password changes).
# ---------------------------------------------------------------------------

_TOKEN_STORE_NAME = ".moodle_mcp_wstoken.json"


def _token_store_path() -> str:
    """Local config file that stores the wstoken (a password equivalent)."""
    return os.path.join(os.path.expanduser("~"), _TOKEN_STORE_NAME)


def _save_wstoken(token: str) -> None:
    path = _token_store_path()
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"base_url": State.base_url, "wstoken": token}, handle)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as exc:
        _LOGGER.warning("Could not persist the wstoken locally: %s", exc)


def _load_saved_wstoken() -> str:
    try:
        with open(_token_store_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return ""
    if isinstance(data, dict):
        base = data.get("base_url")
        token = data.get("wstoken")
        if isinstance(base, str) and base.strip():
            State.base_url = base.strip().rstrip("/")
        if isinstance(token, str) and token.strip():
            return token.strip()
    elif isinstance(data, str) and data.strip():
        return data.strip()
    return ""


def _clear_saved_wstoken() -> None:
    try:
        os.remove(_token_store_path())
    except OSError:
        pass


def parse_qr_login(value: str) -> dict:
    """Parse a Moodle-App QR login link into its qrlogin key and userid.

    Accepts 'moodlemobile://https://moodle-hnbk.de?qrlogin=KEY&userid=ID',
    a plain 'https://…?qrlogin=KEY&userid=ID' URL, 'qrlogin=KEY&userid=ID'
    or a bare key. Returns {"qrlogin": KEY, "userid": ID} (userid may be "").
    """
    value = (value or "").strip()
    # Moodle keys are PARAM_ALPHANUMEXT (letters, digits, '-' and '_'), so do not
    # truncate at the first non-alphanumeric character.
    qrlogin_match = re.search(r"(?:^|[?&])qrlogin=([^&#\s]+)", value)
    if qrlogin_match:
        qrlogin = unquote(qrlogin_match.group(1))
    elif re.fullmatch(r"[0-9A-Za-z_-]{16,64}", value):
        qrlogin = value
    else:
        raise ValueError(
            "No qrlogin key found. Paste the full QR login link from the Moodle app "
            "(moodlemobile://…?qrlogin=…&userid=…)."
        )
    userid_match = re.search(r"(?:^|[?&])userid=(\d+)", value)
    return {"qrlogin": qrlogin, "userid": userid_match.group(1) if userid_match else ""}


# The redemption endpoint rejects plain browsers (core_useragent::is_moodle_app),
# so the AJAX call must carry a MoodleMobile user agent, like the official app.
_MOODLE_APP_UA = (
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Mobile Safari/537.36 MoodleMobile 4.5.1"
)

# Friendly explanations for the error codes of tool_mobile_get_tokens_for_qr_login.
_QR_AJAX_HINTS = {
    "invalidkey": (
        "The qrlogin key was rejected (invalidkey): unknown, already used or "
        "expired, or the userid does not match. QR-login keys are single-use and "
        "expire after a few minutes (profile-page keys: 10 minutes), and are bound "
        "to the public IP that generated the QR code — never retry the same link; "
        "fetch a fresh QR from the profile page and redeem it immediately from this PC."
    ),
    "expiredkey": (
        "The qrlogin key has expired (expiredkey). Profile-page QR keys are valid "
        "for 10 minutes — fetch a fresh QR and redeem it right away."
    ),
    "ipmismatch": (
        "The qrlogin key is bound to the public IP that generated the QR code "
        "(ipmismatch). Redeem it from the same PC/network that loaded the profile "
        "page (e.g. the same home WLAN)."
    ),
    "apprequired": (
        "Moodle only accepts QR-login redemption from the Moodle app (apprequired); "
        "this client sends a MoodleMobile user agent, so this should not happen."
    ),
    "qrcodedisabled": "QR-code login is disabled on this Moodle site (qrcodedisabled).",
    "autologinnotallowedtoadmins": "QR login is not allowed for site administrators.",
    "enablewsdescription": "Web services or the mobile web service are disabled on this site.",
    "httpsrequired": "QR login requires HTTPS.",
}


def _exchange_qr_login_ajax(qrlogin: str, userid: str, base: str) -> str | None:
    """Redeem the qrlogin key via the mobile AJAX web-service function.

    Moodle >= 3.9 registers tool_mobile_get_tokens_for_qr_login as an AJAX web
    service with loginrequired=false, so it can be called without a session,
    sesskey or wstoken — this is how the official app redeems a scanned QR
    code. The request body is a JSON batch:
        [{"index": 0, "methodname": "tool_mobile_get_tokens_for_qr_login",
          "args": {"qrloginkey": KEY, "userid": ID}}]
    and the response is [{"error": false, "data": {"token": ...}}] (or an
    {"error": true, "exception": {"errorcode": ...}} entry).

    Returns the wstoken, or None when the endpoint/function does not exist
    (older Moodle), in which case the caller falls back to launch.php.
    """
    import requests

    if not userid:
        raise MoodleError(
            "qr_login", "invalid_response",
            "The QR login link contains no userid; it cannot be redeemed via the "
            "mobile web-service call.",
        )
    body = json.dumps([{
        "index": 0,
        "methodname": "tool_mobile_get_tokens_for_qr_login",
        "args": {"qrloginkey": qrlogin, "userid": int(userid)},
    }])
    try:
        response = requests.post(
            f"{base}/lib/ajax/service.php",
            data=body.encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": _MOODLE_APP_UA,
            },
            timeout=30,
        )
    except requests.exceptions.RequestException as exc:
        raise MoodleError(
            "qr_login", "connection_error", f"Could not reach Moodle: {exc}"
        ) from exc
    if response.status_code == 404:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict):
        entries = list(payload.values())
    elif isinstance(payload, list):
        entries = payload
    else:
        return None
    entry = entries[0] if entries and isinstance(entries[0], dict) else {}
    if entry.get("error"):
        exc = entry.get("exception") or {}
        code = str(exc.get("errorcode") or "unknown")
        # Never log the key itself.
        message = str(exc.get("message") or "").replace(qrlogin, "…")
        if code == "servicenotavailable":
            # The AJAX function is not registered on this Moodle version.
            return None
        hint = _QR_AJAX_HINTS.get(
            code, f"Moodle rejected the qrlogin key ({code}).")
        _LOGGER.info(
            "QR-login redemption rejected: %s, HTTP %s, server said: %s",
            code, response.status_code, message[:160] or "(no detail)",
        )
        raise MoodleError(
            "qr_login", code,
            f"{hint} Server said: " + (message or "(no detail)"),
        )
    data = entry.get("data")
    token = data.get("token") if isinstance(data, dict) else ""
    if token:
        return str(token)
    raise MoodleError(
        "qr_login", "invalid_response",
        "Moodle's QR-login response did not contain a token.",
    )


def exchange_qr_login(qrlogin: str, userid: str = "", base_url: str | None = None) -> str:
    """Exchange a one-time qrlogin key for a durable wstoken.

    Primary path (Moodle >= 3.9, incl. 5.x): the unauthenticated AJAX call
    _exchange_qr_login_ajax(). The key expires after a few minutes and is
    bound to the IP that generated the QR code, so it must be redeemed from
    the same machine/IP. On older Moodles without that web-service function,
    fall back to the legacy launch.php redirect below.
    """
    base = (base_url or State.base_url).rstrip("/")
    token = _exchange_qr_login_ajax(qrlogin, userid, base)
    if token is not None:
        return token
    return _exchange_qr_login_launch_php(qrlogin, userid, base)


def _exchange_qr_login_launch_php(qrlogin: str, userid: str, base: str) -> str:
    """Legacy redemption (Moodle < 3.9) via admin/tool/mobile/launch.php.

    The redirect target uses the moodlemobile:// app schema, so redirects are
    not followed; the token is parsed from the Location header instead, exactly
    like the Moodle mobile app does. launch.php was removed in Moodle 5.0.
    """
    import requests

    params = {"qrlogin": qrlogin, "service": "moodle_mobile_app"}
    if userid:
        params["userid"] = userid
    try:
        response = requests.get(
            f"{base}/admin/tool/mobile/launch.php",
            params=params,
            allow_redirects=False,
            timeout=30,
        )
    except requests.exceptions.RequestException as exc:
        raise MoodleError(
            "qr_login", "connection_error", f"Could not reach Moodle: {exc}"
        ) from exc
    location = response.headers.get("Location", "")
    if (response.status_code in (301, 302, 303, 307, 308)
            and location.startswith("moodlemobile://")):
        token = dict(parse_qsl(urlparse(location).query)).get("token", "")
        if token:
            return token
        raise MoodleError(
            "qr_login", "invalid_response",
            "Moodle's QR-login redirect did not contain a token.",
        )
    # Rejected key. Never log the key itself or a Location that could carry a
    # token — only the status code and a redacted redirect target go to the log.
    safe_location = ""
    if location:
        parsed = urlparse(location)
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key not in ("token", "wstoken", "qrlogin")
        ]
        safe_location = parsed._replace(query=urlencode(query)).geturl()
    _LOGGER.info(
        "QR-login redemption rejected: HTTP %s, redirect=%s",
        response.status_code, safe_location or "(none)",
    )
    body_snippet = _strip_tags(response.text or "").replace(qrlogin, "…")[:160]
    raise MoodleError(
        "qr_login", "invalidkey",
        f"Moodle rejected the qrlogin key (invalidkey, HTTP {response.status_code}). "
        "QR-login keys are single-use, expire after a few minutes, and are bound to "
        "the public IP of the device that generated the QR code. Generate a fresh QR "
        "login in the Moodle app and redeem it immediately from this PC — both devices "
        "must share the same public IP (e.g. the same home WLAN; a phone on mobile "
        "data will not match), and never retry the same link. "
        "Server said: " + (body_snippet or "(no detail)"),
    )


def fetch_profile_qr_data_uri() -> str:
    """Read the mobile-app QR code from the user's own profile page.

    Moodle renders the QR code server-side into the profile page HTML as
    <div id="qrcode">…<img src="data:image/png;base64,…">…</div> — there is no
    separate QR endpoint; the image ships inside the single profile-page
    response. A plain GET with the MoodleSession cookie is enough (a GET needs
    no sesskey). Returns the base64 PNG payload.
    """
    if not State.cookie:
        raise MoodleError(
            "profile_qr", "missing_session",
            "Fetching the profile-page QR code needs the MoodleSession cookie sign-in first.",
        )
    try:
        page = _get(f"{State.base_url}/user/profile.php").text
    except RuntimeError as exc:
        raise MoodleError("profile_qr", "not_authenticated", str(exc)) from exc
    soup = BeautifulSoup(page, "html.parser")
    container = soup.find("div", id="qrcode")
    image = container.find("img", src=True) if container is not None else None
    if image is None:
        image = soup.find(
            "img", src=lambda value: bool(value) and value.startswith("data:image/"))
    if image is None:
        # Some Moodle versions link the QR image instead of embedding it.
        linked = soup.find(
            "img", src=lambda value: bool(value) and "qr" in value.lower())
        if linked is not None:
            try:
                response = _get(_same_origin_url(linked["src"]))
            except (RuntimeError, ValueError) as exc:
                raise MoodleError("profile_qr", "not_found", str(exc)) from exc
            return base64.b64encode(response.content).decode("ascii")
        raise MoodleError(
            "profile_qr", "not_found",
            "No QR code found on the profile page (the mobile-app QR login may be "
            "disabled on this site, or this is not your own profile).",
        )
    src = image["src"].strip()
    match = re.match(
        r"data:image/([A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$", src)
    if not match:
        raise MoodleError(
            "profile_qr", "invalid_response",
            "The QR image on the profile page is not a base64 data URI.",
        )
    media = match.group(1).lower()
    if media not in ("png", "jpeg", "jpg", "bmp", "webp", "gif", "tiff"):
        raise MoodleError(
            "profile_qr", "unsupported_image",
            f"The QR image on the profile page is image/{media}; only raster images "
            "can be decoded directly.",
        )
    return match.group(2)


def _decode_qr_zxing(pil_image) -> str:
    """Primary QR decoder: zxing-cpp over RGB/gray/upscaled variants."""
    try:
        import numpy as np
        import zxingcpp
        from PIL import Image
    except ImportError:
        return ""
    lanczos = (Image.Resampling.LANCZOS if hasattr(Image, "Resampling")
               else Image.LANCZOS)
    try:
        rgb = np.array(pil_image.convert("RGB"))
        gray_image = pil_image.convert("L")
        gray = np.array(gray_image)
    except Exception:
        return ""
    candidates = [rgb, gray]
    for scale in (2, 3):
        if max(rgb.shape[:2]) * scale <= 4000:
            width, height = gray_image.size
            candidates.append(np.array(
                gray_image.resize((width * scale, height * scale), lanczos)))
    for candidate in candidates:
        try:
            results = zxingcpp.read_barcodes(candidate)
        except Exception:
            continue
        for result in results:
            if result.text:
                return result.text
    return ""


def _decode_qr_cv2(raw: bytes) -> str:
    """Fallback QR decoder: OpenCV over several preprocessing variants."""
    try:
        import numpy as np
        import cv2
    except ImportError:
        return ""
    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None:
        return ""
    if image.ndim == 2:
        bgr = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    elif image.shape[2] == 4:
        # Composite transparency over white so the quiet zone stays light.
        alpha = image[:, :, 3:4].astype(np.float32) / 255.0
        bgr = (image[:, :, :3].astype(np.float32) * alpha
               + 255.0 * (1.0 - alpha)).astype(np.uint8)
    else:
        bgr = image
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    candidates = [bgr, gray]
    for scale in (2, 3, 4):
        if max(gray.shape) * scale <= 4000:
            candidates.append(cv2.resize(
                gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC))
    _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    candidates.append(otsu)
    candidates.append(cv2.bitwise_not(otsu))
    detector = cv2.QRCodeDetector()
    for candidate in candidates:
        value, _points, _straight = detector.detectAndDecode(candidate)
        if value:
            return value
        ok, decoded, _points, _straight = detector.detectAndDecodeMulti(candidate)
        if ok:
            for value in decoded:
                if value:
                    return value
    return ""


def _decode_qr_pyzbar(pil_image) -> str:
    """Last-resort decoder: pyzbar (needs the system libzbar)."""
    try:
        from pyzbar.pyzbar import decode as zbar_decode
    except ImportError:
        return ""
    try:
        for result in zbar_decode(pil_image):
            if result.data:
                return result.data.decode("utf-8", "replace")
    except Exception:
        return ""
    return ""


def decode_qr_image(base64_png: str) -> str:
    """Decode a base64 QR image to its text (the moodlemobile:// login link).

    Primary decoder is zxing-cpp (`pip install zxing-cpp`); OpenCV
    (opencv-python-headless) and pyzbar are fallbacks. Moodle ships the
    profile QR as a palette PNG with a transparent background, which Pillow
    normalizes to RGB first. On total failure the raw image is saved to the
    temp dir (mode 0600) for manual inspection.
    """
    try:
        raw = base64.b64decode(re.sub(r"\s+", "", base64_png), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise MoodleError(
            "profile_qr", "invalid_response", "The QR image data is not valid base64."
        ) from exc
    try:
        from PIL import Image
        pil_image = Image.open(BytesIO(raw))
        shape = pil_image.size
    except Exception as exc:
        raise MoodleError(
            "profile_qr", "invalid_response",
            f"The QR image could not be read ({len(raw)} bytes): {exc}",
        ) from exc

    text = (
        _decode_qr_zxing(pil_image)
        or _decode_qr_cv2(raw)
        or _decode_qr_pyzbar(pil_image)
    )
    if text:
        return text.strip()

    have_decoder = True
    try:
        import zxingcpp  # noqa: F401
    except ImportError:
        try:
            import cv2  # noqa: F401
        except ImportError:
            have_decoder = False
    if not have_decoder:
        raise RuntimeError(
            "Decoding the QR code image requires zxing-cpp "
            "(pip install zxing-cpp numpy) or opencv-python-headless as a fallback."
        )

    debug_path = os.path.join(tempfile.gettempdir(), "moodle_profile_qr_debug.png")
    try:
        with open(debug_path, "wb") as handle:
            handle.write(raw)
        try:
            os.chmod(debug_path, 0o600)
        except OSError:
            pass
    except OSError:
        debug_path = "(could not be saved)"
    _LOGGER.warning(
        "QR decode failed; image (%d bytes, size %s) saved to %s",
        len(raw), shape, debug_path)
    raise MoodleError(
        "profile_qr", "decode_failed",
        f"Could not decode the QR code image ({len(raw)} bytes, size {shape}). It was "
        f"saved to {debug_path} for manual inspection — open it with any QR reader to "
        "confirm it contains the moodlemobile:// login link.",
    )


def qr_login_link_from_profile() -> str:
    """Fetch the profile-page QR code, decode it, return the moodlemobile:// link."""
    link = decode_qr_image(fetch_profile_qr_data_uri())
    if "qrlogin=" not in link:
        raise MoodleError(
            "profile_qr", "invalid_response",
            "The decoded QR code does not contain a qrlogin key.",
        )
    host_match = re.match(r"moodlemobile://(https?://[^/?#]+)", link)
    if host_match:
        expected = urlparse(State.base_url)
        actual = urlparse(host_match.group(1))
        if actual.netloc.lower() != expected.netloc.lower():
            raise MoodleError(
                "profile_qr", "invalid_response",
                "The QR code points to a different Moodle site than the configured one.",
            )
    return link


def redeem_profile_qr_login() -> str:
    """Full QR flow from the profile page to a wstoken.

    The profile-page qrlogin key is created during the profile-page request from
    this PC's IP, so redeeming it from the same PC always satisfies Moodle's IP
    binding. Returns the wstoken.
    """
    link = qr_login_link_from_profile()
    parsed = parse_qr_login(link)
    return exchange_qr_login(parsed["qrlogin"], parsed["userid"])


def moodle_ws(wsfunction: str, **kwargs):
    """Call a Moodle REST web-service function using only the wstoken."""
    import requests

    if not State.wstoken:
        raise MoodleError(
            wsfunction, "missing_wstoken",
            "No web-service token is set. Sign in via QR code / wstoken in the server "
            "window first (or use the MoodleSession cookie sign-in).",
        )
    payload = {
        "wstoken": State.wstoken,
        "wsfunction": wsfunction,
        "moodlewsrestformat": "json",
    }
    payload.update(kwargs)
    _LOGGER.info(
        "Moodle web-service request %s params=%s",
        wsfunction,
        {key: value for key, value in payload.items() if key != "wstoken"},
    )
    try:
        response = requests.post(
            f"{State.base_url}/webservice/rest/server.php",
            data=payload,
            timeout=30,
        )
    except requests.exceptions.RequestException as exc:
        raise MoodleError(
            wsfunction, "connection_error", "Could not connect to Moodle."
        ) from exc
    if response.status_code != 200:
        raise MoodleError(
            wsfunction, f"http_{response.status_code}",
            f"Moodle rejected the web-service request (HTTP {response.status_code}).",
        )
    try:
        result = response.json()
    except ValueError as exc:
        text = (response.text or "")[:300]
        if "webservice" in text.lower() or "web service" in text.lower():
            raise MoodleError(
                wsfunction, "webservices_disabled",
                "Web services are disabled on this Moodle site; only the MoodleSession "
                "cookie sign-in works.",
            ) from exc
        raise MoodleError(
            wsfunction, "invalid_response", "Moodle did not return valid JSON."
        ) from exc
    if isinstance(result, dict) and (result.get("exception") or result.get("errorcode")):
        code = str(result.get("errorcode") or result.get("exception"))
        message = str(result.get("message") or "Moodle web-service request failed.")
        if code == "invalidtoken":
            State.wstoken = ""
            State.token_user = ""
            _clear_saved_wstoken()
            raise MoodleError(
                wsfunction, code,
                "The wstoken is no longer valid (revoked, or the Moodle password was "
                "changed). Run the QR login once more to obtain a new token.",
            )
        if "webservice" in code.lower() or "enablews" in code.lower():
            raise MoodleError(
                wsfunction, "webservices_disabled",
                "Web services are disabled on this Moodle site; only the MoodleSession "
                "cookie sign-in works.",
            )
        raise MoodleError(wsfunction, code, message)
    return result


def ws_site_info() -> dict:
    """core_webservice_get_site_info; also caches the Moodle user id."""
    result = moodle_ws("core_webservice_get_site_info")
    if not isinstance(result, dict):
        raise MoodleError(
            "core_webservice_get_site_info", "invalid_response",
            "Moodle returned an unexpected site-info response.",
        )
    userid = result.get("userid")
    if isinstance(userid, int) and userid > 0:
        State.userid = userid
    return result


def _apply_ws_site_info(info: dict) -> str:
    """Cache the site-info fields shown in the UI; returns the display name."""
    userid = info.get("userid")
    if isinstance(userid, int) and userid > 0:
        State.userid = userid
    who = str(info.get("fullname") or info.get("username") or "?")
    State.token_user = who
    State.token_site = str(info.get("sitename") or "")
    functions = info.get("functions")
    State.token_functions = len(functions) if isinstance(functions, list) else None
    return who


# ---------------------------------------------------------------------------
# REST (wstoken) mappings for the MCP tools
# ---------------------------------------------------------------------------

def _ws_user_courses() -> list[dict]:
    """Enrolled courses via core_enrol_get_users_courses (wstoken only)."""
    if not State.userid:
        ws_site_info()
    result = moodle_ws("core_enrol_get_users_courses", userid=State.userid)
    if not isinstance(result, list):
        raise MoodleError(
            "core_enrol_get_users_courses", "invalid_response",
            "Moodle returned an unexpected course list.",
        )
    courses = []
    for course in result:
        if isinstance(course, dict) and course.get("id") is not None:
            try:
                course_id = int(course["id"])
            except (TypeError, ValueError):
                continue
            courses.append({
                "id": course_id,
                "name": str(course.get("fullname") or course.get("shortname") or ""),
            })
    return sorted(courses, key=lambda course: course["id"])


def _ws_course_sections(course_id: int) -> list[dict]:
    """Raw sections (with modules) via core_course_get_contents (wstoken only)."""
    result = moodle_ws("core_course_get_contents", courseid=course_id)
    if not isinstance(result, list):
        raise MoodleError(
            "core_course_get_contents", "invalid_response",
            "Moodle returned unexpected course contents.",
        )
    sections = []
    for section in result:
        if not isinstance(section, dict):
            continue
        modules = [m for m in section.get("modules") or [] if isinstance(m, dict)]
        sections.append({
            "id": str(section.get("id") or ""),
            "title": str(section.get("name") or ""),
            "modules": modules,
        })
    return sections


def _ws_sections(course_id: int) -> list[dict]:
    """Sections in the list_course_sections output shape (wstoken only)."""
    return [
        {
            "id": section["id"],
            "title": section["title"],
            "file_count": len(section["modules"]),
            "modules": section["modules"],
        }
        for section in _ws_course_sections(course_id)
    ]


def _ws_module_by_cmid(module_id: int):
    """Find (course_id, module) for a course-module id across enrolled courses."""
    for course in _ws_user_courses():
        for section in _ws_course_sections(course["id"]):
            for module in section["modules"]:
                if str(module.get("id")) == str(module_id):
                    return course["id"], module
    return None, None


def _ws_module_entry(module: dict) -> dict:
    """Map a core_course_get_contents module to the list_section_files shape."""
    modname = str(module.get("modname") or "")
    entry = {
        "name": str(module.get("name") or ""),
        "url": str(module.get("url") or ""),
        "type": str(module.get("modplural") or modname),
        "modtype": modname,
        "course_module_id": str(module.get("id") or ""),
        "is_folder": modname == "folder",
    }
    contents = [
        item for item in module.get("contents") or []
        if isinstance(item, dict) and item.get("fileurl")
    ]
    if contents and not entry["url"]:
        entry["url"] = str(contents[0]["fileurl"])
    description = module.get("description")
    if isinstance(description, str) and description.strip():
        entry["description_html"] = description
        entry["description"] = _html_text(description)
        images = _images_in(BeautifulSoup(description, "html.parser"))
        if images:
            entry["images"] = images
    return entry


def _ws_folder_files(module_id: int) -> list[dict]:
    """Files of a folder activity, located via mod_folder_get_folders_by_courses."""
    courses = _ws_user_courses()
    params = {f"courseids[{index}]": course["id"] for index, course in enumerate(courses)}
    folders = moodle_ws("mod_folder_get_folders_by_courses", **params)
    if not isinstance(folders, list):
        raise MoodleError(
            "mod_folder_get_folders_by_courses", "invalid_response",
            "Moodle returned unexpected folder data.",
        )
    _course_id, module = _ws_module_by_cmid(module_id)
    if module is None or module.get("modname") != "folder":
        raise MoodleError(
            "mod_folder_get_folders_by_courses", "not_found",
            "No folder activity with this module id was found in your courses.",
        )
    files = []
    for item in module.get("contents") or []:
        if isinstance(item, dict) and item.get("fileurl"):
            file_url = str(item["fileurl"])
            files.append({
                "name": str(item.get("filename")
                            or os.path.basename(urlparse(file_url).path)),
                "url": file_url,
                "is_file": True,
            })
    return files


def _ws_resolve_file_url(url: str) -> str:
    """Resolve a module link or pluginfile URL to a direct pluginfile.php URL."""
    url = _same_origin_url(url)
    if "/pluginfile.php/" in url:
        return url
    id_match = re.search(r"(?:^|&)id=(\d+)", urlparse(url).query)
    if not id_match:
        raise ValueError(
            "The URL is neither a pluginfile.php file URL nor a module link with an "
            "id parameter."
        )
    _course_id, module = _ws_module_by_cmid(int(id_match.group(1)))
    if module is None:
        raise ValueError("Could not find the course module for this URL in your courses.")
    for item in module.get("contents") or []:
        if isinstance(item, dict) and item.get("fileurl"):
            return _same_origin_url(str(item["fileurl"]))
    raise ValueError(
        "This module has no downloadable file (use list_folder_files for folder modules)."
    )


def _ws_add_token(url: str) -> str:
    """Append/replace the wstoken as ?token= on a same-origin Moodle file URL."""
    url = _same_origin_url(url)
    parsed = urlparse(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in ("token", "wstoken")
    ]
    query.append(("token", State.wstoken))
    return parsed._replace(query=urlencode(query)).geturl()


def _ws_download_bytes(url: str, max_bytes: int = 25_000_000):
    """Download a Moodle file via its file URL plus the wstoken (no cookie)."""
    import requests

    file_url = _ws_add_token(_ws_resolve_file_url(url))
    try:
        response = requests.get(file_url, stream=True, timeout=60)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError("Could not connect to Moodle.") from exc
    if response.status_code in (401, 403):
        response.close()
        raise RuntimeError(
            "Not authenticated. The wstoken is missing or invalid — sign in via the "
            "QR code again."
        )
    if response.status_code != 200:
        response.close()
        raise RuntimeError(f"HTTP {response.status_code} while downloading the file.")
    content = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        content.extend(chunk)
        if len(content) > max_bytes:
            response.close()
            raise ValueError(f"File exceeds the {max_bytes}-byte limit.")
    content_type = response.headers.get("Content-Type", "")
    disposition = response.headers.get("Content-Disposition", "")
    response.close()
    filename_match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', disposition, re.I)
    filename = unquote(filename_match.group(1)) if filename_match else ""
    if not filename:
        filename = unquote(os.path.basename(urlparse(file_url).path))
    return bytes(content), filename or "download", content_type


def _ws_calendar_events(start_ts: int, end_ts: int, courseid, eventids) -> list[dict]:
    """Events via the REST core_calendar_get_calendar_events (wstoken only)."""
    params = {
        "options[timestart]": start_ts,
        "options[timeend]": end_ts,
        "options[userevents]": 1,
        "options[siteevents]": 1,
        "options[ignorehidden]": 1,
    }
    if courseid is not None:
        params["events[courseids][0]"] = courseid
    if eventids is not None:
        for index, eventid in enumerate(eventids):
            params[f"events[eventids][{index}]"] = eventid
    result = moodle_ws("core_calendar_get_calendar_events", **params)
    events = result.get("events") if isinstance(result, dict) else result
    if not isinstance(events, list):
        raise MoodleError(
            "core_calendar_get_calendar_events", "invalid_response",
            "Moodle returned unexpected calendar events.",
        )
    return [event for event in events if isinstance(event, dict)]


def _ws_assignment(module_id: int):
    """Locate an assignment module and its mod_assign_get_assignments entry."""
    course_id, module = _ws_module_by_cmid(module_id)
    if module is None or module.get("modname") != "assign":
        raise MoodleError(
            "mod_assign_get_assignments", "not_found",
            "No assignment with this module id was found in your courses.",
        )
    result = moodle_ws("mod_assign_get_assignments", **{"courseids[0]": course_id})
    courses = result.get("courses") if isinstance(result, dict) else None
    if not isinstance(courses, list):
        raise MoodleError(
            "mod_assign_get_assignments", "invalid_response",
            "Moodle returned unexpected assignment data.",
        )
    for course in courses:
        if not isinstance(course, dict):
            continue
        for assignment in course.get("assignments") or []:
            if isinstance(assignment, dict) and str(assignment.get("cmid")) == str(module_id):
                return course_id, module, assignment
    raise MoodleError(
        "mod_assign_get_assignments", "not_found",
        "Moodle did not return this assignment via mod_assign_get_assignments.",
    )


def _ws_submission_files(assignment_id: int) -> list[dict]:
    try:
        result = moodle_ws("mod_assign_get_submission_status", assignmentid=assignment_id)
    except MoodleError:
        return []
    files = []
    if isinstance(result, dict) and isinstance(result.get("submission"), dict):
        for plugin in result["submission"].get("plugins") or []:
            if not isinstance(plugin, dict) or plugin.get("type") != "file":
                continue
            for filearea in plugin.get("fileareas") or []:
                if not isinstance(filearea, dict):
                    continue
                for item in filearea.get("files") or []:
                    if isinstance(item, dict) and item.get("fileurl"):
                        files.append({
                            "name": str(item.get("filename") or ""),
                            "url": str(item["fileurl"]),
                            "role": "submission",
                        })
    return files


def _ws_assignment_details(module_id: int) -> dict:
    _course_id, module, assignment = _ws_assignment(module_id)
    assignment_id = int(assignment.get("id"))
    intro = str(assignment.get("intro") or "")
    details = {
        "module_id": module_id,
        "title": str(assignment.get("name") or module.get("name") or ""),
        "description": _html_text(intro),
        "description_html": intro,
        "images": _images_in(BeautifulSoup(intro, "html.parser")),
        "status": {},
        "files": [],
        "criteria": [],
        "grading_criteria_links": [],
    }
    try:
        status_result = moodle_ws(
            "mod_assign_get_submission_status", assignmentid=assignment_id
        )
    except MoodleError:
        status_result = None
    if isinstance(status_result, dict) and isinstance(status_result.get("submission"), dict):
        submission = status_result["submission"]
        details["status"] = {
            key: submission.get(key)
            for key in ("status", "graded", "timemodified", "lastmodified")
            if submission.get(key) is not None
        }
    details["files"] = _ws_submission_files(assignment_id)
    return details


def _ws_upload_assignment_file(
    module_id: int, local_path: str, file_size: int, replace_existing: bool
) -> str:
    """Save a local file as an assignment draft via the REST API (never submits)."""
    import requests

    _course_id, _module, assignment = _ws_assignment(module_id)
    assignment_id = int(assignment.get("id"))
    existing = _ws_submission_files(assignment_id)
    if existing and not replace_existing:
        raise RuntimeError(
            "This assignment already has submitted file(s). Set "
            "replace_existing=true only if you intend to replace its file list."
        )
    with open(local_path, "rb") as file_handle:
        response = requests.post(
            f"{State.base_url}/webservice/upload.php",
            params={"token": State.wstoken},
            files={"file_1": (os.path.basename(local_path), file_handle)},
            timeout=120,
        )
    if response.status_code >= 400:
        raise RuntimeError(
            f"Moodle's web-service upload endpoint returned HTTP {response.status_code}."
        )
    try:
        uploaded = response.json()
    except ValueError as exc:
        raise RuntimeError("Moodle returned an unexpected upload response.") from exc
    if isinstance(uploaded, dict) and uploaded.get("error"):
        raise RuntimeError(str(uploaded["error"]))
    if not isinstance(uploaded, list) or not uploaded:
        raise RuntimeError("Moodle returned an unexpected upload response.")
    try:
        draft_item_id = int(uploaded[0].get("itemid"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Moodle returned an invalid upload item id.") from exc
    if draft_item_id <= 0:
        raise RuntimeError("Moodle returned an invalid upload item id.")
    warnings = moodle_ws(
        "mod_assign_save_submission",
        assignmentid=assignment_id,
        **{"plugindata[files_filemanager]": draft_item_id},
    )
    if warnings:
        raise RuntimeError(
            "Moodle uploaded the file but could not save the draft: "
            + json.dumps(warnings, ensure_ascii=False)
        )
    return json.dumps({
        "module_id": module_id,
        "filename": os.path.basename(local_path),
        "bytes": file_size,
        "saved_as_draft": True,
        "submitted_for_grading": False,
        "message": "Draft saved. Review it in Moodle and submit it for grading there.",
    }, ensure_ascii=False)


def parse_iso_datetime(value: str, parameter: str = "time") -> datetime:
    """Parse an ISO-8601 datetime only when it explicitly includes an offset."""
    if not isinstance(value, str) or not _CALENDAR_ISO_WITH_OFFSET.fullmatch(value):
        raise ToolValidationError(
            parameter,
            "Must be an ISO-8601 datetime with a timezone offset, "
            "for example 2026-11-27T14:00:00+01:00.",
        )
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ToolValidationError(parameter, "Invalid ISO-8601 datetime.") from exc
    if parsed.utcoffset() is None:
        raise ToolValidationError(parameter, "A timezone offset is required.")
    return parsed


def _local_midnight_today() -> datetime:
    local_date = datetime.now().astimezone().date()
    return datetime.combine(local_date, datetime_time.min).astimezone()


def _calendar_timestamp(value: str, parameter: str) -> int:
    return int(parse_iso_datetime(value, parameter).timestamp())


def _calendar_form_timestamp(value: str, parameter: str) -> int:
    parsed = parse_iso_datetime(value, parameter)
    if parsed.second or parsed.microsecond:
        raise ToolValidationError(
            parameter,
            "Moodle calendar forms support minute precision only.",
        )
    return int(parsed.timestamp())


def _extract_sesskey(page: str) -> str:
    config = re.search(r"\bM\.cfg\s*=\s*(\{.*?\})\s*;", page, re.S)
    if config:
        try:
            values = json.loads(config.group(1))
        except json.JSONDecodeError:
            values = None
        if isinstance(values, dict) and isinstance(values.get("sesskey"), str):
            return values["sesskey"]

    assignment = re.search(
        r'\bM\.cfg\.sesskey\s*=\s*("(?:\\.|[^"\\])*")', page
    )
    if assignment:
        try:
            value = json.loads(assignment.group(1))
        except json.JSONDecodeError:
            value = ""
        if isinstance(value, str) and value:
            return value

    raise MoodleError(
        "moodle_session",
        "missing_sesskey",
        "Could not read Moodle's session key. Refresh the Moodle session cookie.",
    )


def _find_moodle_form(soup, required_field: str | None = None):
    forms = soup.find_all("form")
    if required_field:
        form = next(
            (
                item for item in forms
                if item.find(attrs={"name": required_field}) is not None
            ),
            None,
        )
        if form is not None:
            return form
        return None

    form = soup.find("form", class_="mform")
    if form is not None:
        return form
    return next(
        (
            item for item in forms
            if str(item.get("id", "")).startswith("mform")
        ),
        None,
    )


def _moodle_form_values(
    page: str,
    required_field: str | None = None,
    form_description: str = "a calendar event form",
    function: str = "calendar_event_form",
) -> tuple[str, dict[str, str | list[str]]]:
    soup = BeautifulSoup(page, "html.parser")
    form = _find_moodle_form(soup, required_field)
    if form is None:
        raise MoodleError(
            function,
            "invalid_response",
            f"Moodle did not return {form_description}.",
        )

    values: dict[str, str | list[str]] = {}
    for element in form.find_all(["input", "select", "textarea"]):
        name = element.get("name")
        if not name or element.has_attr("disabled"):
            continue

        if element.name == "textarea":
            selected_values = [element.get_text()]
        elif element.name == "select":
            options = element.find_all("option")
            selected = [option for option in options if option.has_attr("selected")]
            if not selected and not element.has_attr("multiple"):
                selected = [option for option in options if not option.has_attr("disabled")][:1]
            selected_values = [
                str(option.get("value", option.get_text())) for option in selected
            ]
        else:
            input_type = str(element.get("type", "text")).lower()
            if input_type in ("submit", "button", "image", "reset", "file"):
                continue
            if input_type in ("checkbox", "radio") and not element.has_attr("checked"):
                continue
            selected_values = [str(element.get("value", ""))]

        if not selected_values:
            continue
        if name in values:
            existing = values[name]
            if not isinstance(existing, list):
                existing = [existing]
            values[name] = existing + selected_values
        else:
            values[name] = (
                selected_values
                if element.name == "select" and element.has_attr("multiple")
                else selected_values[0]
            )
    return str(form.get("action", "")), values


def _moodle_form_submitter(page: str, required_field: str) -> tuple[str, str]:
    soup = BeautifulSoup(page, "html.parser")
    form = _find_moodle_form(soup, required_field)
    if form is not None:
        submitters = []
        for element in form.find_all(["input", "button"]):
            name = element.get("name")
            default_type = "submit" if element.name == "button" else "text"
            element_type = str(element.get("type", default_type)).lower()
            if not name or element_type not in ("submit", "image"):
                continue
            value = str(element.get("value", element.get_text(" ", strip=True)))
            if "cancel" in name.lower() or "cancel" in value.lower():
                continue
            submitters.append((str(name), value))
        preferred = next(
            (item for item in submitters if item[0] == "submitbutton"),
            None,
        )
        if preferred:
            return preferred
        if submitters:
            return submitters[0]
    raise MoodleError(
        "assignment_submission_form",
        "invalid_response",
        "Moodle's assignment form did not include a save button.",
    )


def _find_upload_repository_id(value) -> int | None:
    if isinstance(value, dict):
        repository_type = str(value.get("type", "")).lower()
        repository_id = value.get("id", value.get("repo_id"))
        if repository_type == "upload" and str(repository_id).isdigit():
            return int(repository_id)
        for nested in value.values():
            repository_id = _find_upload_repository_id(nested)
            if repository_id is not None:
                return repository_id
    elif isinstance(value, list):
        for nested in value:
            repository_id = _find_upload_repository_id(nested)
            if repository_id is not None:
                return repository_id
    return None


def _find_filemanager_config(page: str) -> tuple[dict, int]:
    soup = BeautifulSoup(page, "html.parser")
    decoder = json.JSONDecoder()
    pattern = re.compile(r"M\.form_filemanager\.init\s*\(\s*Y\s*,\s*")
    for script in soup.find_all("script"):
        contents = script.string or script.get_text()
        for match in pattern.finditer(contents):
            try:
                options, _ = decoder.raw_decode(contents, match.end())
            except json.JSONDecodeError:
                continue
            if not isinstance(options, dict):
                continue
            repository_id = _find_upload_repository_id(options.get("filepicker"))
            if repository_id is not None:
                return options, repository_id
    raise MoodleError(
        "assignment_submission_form",
        "upload_repository_unavailable",
        "Moodle did not expose an Upload files repository for this assignment.",
    )


def _moodle_context_id(page: str, options: dict) -> int:
    contexts = [options.get("context")]
    filepicker = options.get("filepicker")
    if isinstance(filepicker, dict):
        contexts.append(filepicker.get("context"))
    for context in contexts:
        if isinstance(context, dict) and str(context.get("id", "")).isdigit():
            return int(context["id"])

    soup = BeautifulSoup(page, "html.parser")
    body = soup.body
    context_id = body.get("data-contextid", "") if body else ""
    if str(context_id).isdigit():
        return int(context_id)
    raise MoodleError(
        "assignment_submission_form",
        "missing_context",
        "Could not identify the Moodle assignment context for the upload.",
    )


def _assignment_draft_request(session, sesskey: str, data: dict) -> object:
    payload = {key: value for key, value in data.items() if key != "action"}
    payload["sesskey"] = sesskey
    response = session.post(
        _same_origin_url(f"{State.base_url}/repository/draftfiles_ajax.php"),
        params={"action": data["action"]},
        data=payload,
        timeout=30,
        allow_redirects=False,
    )
    if response.status_code in (301, 302, 303, 307, 308):
        location = response.headers.get("Location", "")
        if "login/index.php" in location or "/auth/" in location:
            raise RuntimeError(
                "The Moodle session has expired. Update the session cookie in the server window."
            )
        raise RuntimeError("Moodle redirected the assignment draft-file request.")
    if response.status_code == 401:
        raise RuntimeError(
            "The Moodle session has expired. Update the session cookie in the server window."
        )
    if response.status_code >= 400:
        raise RuntimeError(
            f"Moodle rejected the assignment draft-file request (HTTP {response.status_code})."
        )
    try:
        result = response.json()
    except ValueError as exc:
        raise RuntimeError("Moodle returned an unexpected draft-file response.") from exc
    if isinstance(result, dict) and result.get("error"):
        raise RuntimeError(str(result["error"]))
    return result


def _clear_assignment_draft_files(
    session, draft_item_id: int, sesskey: str
) -> None:
    pending_paths = ["/"]
    visited_paths = set()
    files = []
    while pending_paths:
        filepath = pending_paths.pop()
        if filepath in visited_paths:
            continue
        visited_paths.add(filepath)
        result = _assignment_draft_request(
            session,
            sesskey,
            {
                "action": "list",
                "itemid": draft_item_id,
                "filepath": filepath,
            },
        )
        if not isinstance(result, dict) or not isinstance(result.get("list"), list):
            raise RuntimeError("Moodle returned an unexpected assignment draft-file list.")
        for item in result["list"]:
            if not isinstance(item, dict):
                continue
            item_path = str(item.get("filepath", filepath))
            filename = str(item.get("filename", ""))
            if item.get("type") == "folder":
                if item_path == filepath and filename and filename != ".":
                    item_path = f"{filepath.rstrip('/')}/{filename}/"
                if item_path not in visited_paths:
                    pending_paths.append(item_path)
            elif filename and filename != ".":
                files.append((item_path, filename))

    for filepath, filename in files:
        result = _assignment_draft_request(
            session,
            sesskey,
            {
                "action": "delete",
                "itemid": draft_item_id,
                "filepath": filepath,
                "filename": filename,
            },
        )
        if not result:
            raise RuntimeError(
                f"Moodle could not remove the existing draft file {filename!r}."
            )


def _set_form_value(
    values: dict[str, str | list[str]], name: str, value: str | int
) -> None:
    values[name] = str(value)


def _set_form_datetime(
    values: dict[str, str | list[str]], prefix: str, parts: dict
) -> None:
    for field in ("year", "month", "day", "hour", "minute"):
        _set_form_value(values, f"{prefix}[{field}]", parts[field])


def _calendar_months(start_ts: int, end_ts: int) -> list[tuple[int, int]]:
    start = datetime.fromtimestamp(start_ts, timezone.utc)
    end = datetime.fromtimestamp(end_ts, timezone.utc)
    first_month = start.year * 12 + start.month - 1 - 1
    last_month = end.year * 12 + end.month - 1 + 1
    return [
        (index // 12, index % 12 + 1)
        for index in range(first_month, last_month + 1)
    ]


def _events_from_month_view(result: object) -> list[dict]:
    if not isinstance(result, dict) or not isinstance(result.get("weeks"), list):
        raise MoodleError(
            "core_calendar_get_calendar_monthly_view",
            "invalid_response",
            "Moodle returned an unexpected calendar month response.",
        )

    events = []
    for week in result["weeks"]:
        if not isinstance(week, dict) or not isinstance(week.get("days"), list):
            raise MoodleError(
                "core_calendar_get_calendar_monthly_view",
                "invalid_response",
                "Moodle returned an unexpected calendar week response.",
            )
        for day in week["days"]:
            if not isinstance(day, dict) or not isinstance(day.get("events"), list):
                raise MoodleError(
                    "core_calendar_get_calendar_monthly_view",
                    "invalid_response",
                    "Moodle returned an unexpected calendar day response.",
                )
            events.extend(
                event for event in day["events"] if isinstance(event, dict)
            )
    return events


def _iso_from_timestamp(value) -> str:
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).astimezone().isoformat()
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise MoodleError(
            "core_calendar_get_calendar_events",
            "invalid_response",
            "Moodle returned an invalid event timestamp.",
        ) from exc


class MoodleClient:
    """Moodle calendar client that uses the authenticated browser session."""

    def __init__(self, base_url: str | None = None):
        self.base_url = base_url

    def _base_url(self) -> str:
        return (self.base_url or State.base_url).rstrip("/")

    def _session(self, function: str):
        if not State.cookie:
            raise MoodleError(
                function,
                "missing_session",
                "Sign in to Moodle or enter a valid Moodle session cookie first.",
            )
        return _session()

    def _get_page(self, session, path: str, function: str, params=None):
        import requests

        try:
            response = session.get(
                f"{self._base_url()}{path}",
                params=params,
                timeout=15,
                allow_redirects=False,
            )
        except requests.exceptions.RequestException as exc:
            raise MoodleError(
                function, "connection_error", "Could not connect to Moodle."
            ) from exc

        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location", "")
            code = (
                "not_authenticated"
                if "login/index.php" in location or "/auth/" in location
                else "unexpected_redirect"
            )
            message = (
                "The Moodle session has expired. Update the session cookie in the server window."
                if code == "not_authenticated"
                else "Moodle redirected the request instead of returning the requested page."
            )
            raise MoodleError(function, code, message)
        if response.status_code == 401 or "login/index.php" in response.url:
            raise MoodleError(
                function,
                "not_authenticated",
                "The Moodle session has expired. Update the session cookie in the server window.",
            )
        if response.status_code >= 400:
            raise MoodleError(
                function,
                f"http_{response.status_code}",
                "Moodle rejected the calendar request.",
            )
        return response

    def _ajax_call(self, session, sesskey: str, wsfunction: str, args: dict) -> object:
        import requests

        _LOGGER.info("Moodle calendar AJAX request %s", wsfunction)
        try:
            response = session.post(
                f"{self._base_url()}/lib/ajax/service.php",
                params={"sesskey": sesskey},
                json=[{"index": 0, "methodname": wsfunction, "args": args}],
                headers={"Content-Type": "application/json"},
                timeout=15,
                allow_redirects=False,
            )
        except requests.exceptions.RequestException as exc:
            raise MoodleError(
                wsfunction, "connection_error", "Could not connect to Moodle."
            ) from exc

        if response.status_code in (301, 302, 303, 307, 308):
            raise MoodleError(
                wsfunction,
                "not_authenticated",
                "Moodle rejected the session-based calendar request.",
            )
        if response.status_code == 401:
            raise MoodleError(
                wsfunction,
                "not_authenticated",
                "The Moodle session has expired. Update the session cookie in the server window.",
            )
        if response.status_code >= 400:
            raise MoodleError(
                wsfunction,
                f"http_{response.status_code}",
                "Moodle rejected the calendar request.",
            )
        try:
            result = response.json()
        except ValueError as exc:
            raise MoodleError(
                wsfunction, "invalid_response", "Moodle did not return valid JSON."
            ) from exc

        if not isinstance(result, list) or not result or not isinstance(result[0], dict):
            raise MoodleError(
                wsfunction,
                "invalid_response",
                "Moodle returned an unexpected AJAX response.",
            )
        item = result[0]
        if item.get("error"):
            details = item.get("data")
            details = details if isinstance(details, dict) else {}
            raise MoodleError(
                wsfunction,
                str(item.get("errorcode") or details.get("errorcode") or "moodle_error"),
                str(
                    item.get("message")
                    or details.get("message")
                    or item.get("exception")
                    or "Moodle rejected the calendar request."
                ),
            )
        return item.get("data")

    def moodle_call(self, wsfunction: str, args: dict) -> object:
        session = self._session(wsfunction)
        page = self._get_page(session, "/my/", wsfunction)
        sesskey = _extract_sesskey(page.text)
        return self._ajax_call(session, sesskey, wsfunction, args)

    def submit_event_form(
        self,
        action: str,
        changes: dict[str, str | int],
        eventid: int | None = None,
        timestart: int | None = None,
        courseid: int | None = None,
    ) -> int | None:
        import requests

        function = "calendar_event_form"
        session = self._session(function)
        query: dict[str, str | int] = {"action": action}
        if eventid is not None:
            query["id"] = eventid
        if courseid is not None:
            query["course"] = courseid
        if timestart is not None and action == "new":
            query["time"] = timestart
        form_page = self._get_page(
            session, "/calendar/event.php", function, params=query
        )
        form_action, values = _moodle_form_values(form_page.text)
        if "sesskey" not in values:
            raise MoodleError(
                function,
                "invalid_response",
                "Moodle's calendar form did not contain its session key.",
            )

        if timestart is not None:
            parts = self._calendar_form_datetime(timestart)
            _set_form_datetime(values, "timestart", parts)

        for key, value in changes.items():
            if value is not None:
                _set_form_value(values, key, value)
        if "repeateditall" in values:
            _set_form_value(values, "repeateditall", 0)
        if values.get("duration") in ("0", "2"):
            for key in list(values):
                if key.startswith("timedurationuntil[") or (
                    values.get("duration") == "0" and key == "timedurationminutes"
                ):
                    values.pop(key)

        form_url = (
            urljoin(form_page.url, form_action)
            if form_action
            else form_page.url
        )
        expected = urlparse(self._base_url())
        actual = urlparse(form_url)
        if (
            actual.scheme != expected.scheme
            or actual.netloc.lower() != expected.netloc.lower()
            or not actual.path.endswith("/calendar/event.php")
        ):
            raise MoodleError(
                function,
                "invalid_response",
                "Moodle returned an unexpected calendar form destination.",
            )
        if not actual.query:
            form_url = f"{form_url}?{urlencode(query)}"

        _LOGGER.info("Submitting Moodle calendar event form (%s)", action)
        try:
            response = session.post(
                form_url,
                data=values,
                timeout=15,
                allow_redirects=False,
            )
        except requests.exceptions.RequestException as exc:
            raise MoodleError(
                function, "connection_error", "Could not connect to Moodle."
            ) from exc

        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location", "")
            if "login/index.php" in location or "/auth/" in location:
                raise MoodleError(
                    function,
                    "not_authenticated",
                    "The Moodle session has expired. Update the session cookie in the server window.",
                )
            redirect_url = urljoin(form_url, location)
            redirect = urlparse(redirect_url)
            if (
                redirect.scheme != expected.scheme
                or redirect.netloc.lower() != expected.netloc.lower()
            ):
                raise MoodleError(
                    function,
                    "invalid_response",
                    "Moodle returned an unexpected calendar form redirect.",
                )
            event_match = re.search(r"(?:^|&)event_(\d+)", redirect.fragment)
            return int(event_match.group(1)) if event_match else None
        if response.status_code == 401 or "login/index.php" in response.url:
            raise MoodleError(
                function,
                "not_authenticated",
                "The Moodle session has expired. Update the session cookie in the server window.",
            )
        if response.status_code >= 400:
            raise MoodleError(
                function,
                f"http_{response.status_code}",
                "Moodle rejected the calendar form submission.",
            )

        page = BeautifulSoup(response.text, "html.parser")
        errors = [
            item.get_text(" ", strip=True)
            for item in page.select(".error, .form-error, [role='alert']")
            if item.get_text(" ", strip=True)
        ]
        raise MoodleError(
            function,
            "validation_error",
            "; ".join(dict.fromkeys(errors))
            or "Moodle did not confirm the calendar event form submission.",
        )

    def _calendar_form_datetime(self, timestamp: int) -> dict[str, int]:
        candidate = datetime.fromtimestamp(timestamp, timezone.utc).replace(tzinfo=None)
        for _ in range(4):
            result = self.moodle_call(
                "core_calendar_get_timestamps",
                {
                    "data": [
                        {
                            "key": "calendar-event",
                            "year": candidate.year,
                            "month": candidate.month,
                            "day": candidate.day,
                            "hour": candidate.hour,
                            "minute": candidate.minute,
                        }
                    ]
                },
            )
            if not isinstance(result, dict) or not isinstance(result.get("timestamps"), list):
                raise MoodleError(
                    "core_calendar_get_timestamps",
                    "invalid_response",
                    "Moodle returned an unexpected date/time conversion response.",
                )
            converted = next(
                (
                    item.get("timestamp")
                    for item in result["timestamps"]
                    if isinstance(item, dict) and item.get("key") == "calendar-event"
                ),
                None,
            )
            if isinstance(converted, bool) or not isinstance(converted, int):
                raise MoodleError(
                    "core_calendar_get_timestamps",
                    "invalid_response",
                    "Moodle did not return a converted event time.",
                )
            if converted == timestamp:
                return {
                    "year": candidate.year,
                    "month": candidate.month,
                    "day": candidate.day,
                    "hour": candidate.hour,
                    "minute": candidate.minute,
                }
            candidate += timedelta(seconds=timestamp - converted)
        raise MoodleError(
            "calendar_event_form",
            "timezone_conversion_failed",
            "Could not map the requested time to Moodle's calendar timezone.",
        )


def _output_event(event: dict) -> dict:
    start = event.get("timestart")
    modified = event.get("timemodified")
    try:
        duration_minutes = int(event.get("duration", event.get("timeduration", 0))) // 60
    except (TypeError, ValueError) as exc:
        raise MoodleError(
            "core_calendar_get_calendar_events",
            "invalid_response",
            "Moodle returned an invalid event duration.",
        ) from exc
    return {
        "id": event.get("id"),
        "name": event.get("name", ""),
        "description": event.get("description", ""),
        "timestart": _iso_from_timestamp(start) if start is not None else None,
        "duration_minutes": duration_minutes,
        "eventtype": event.get("eventtype"),
        "courseid": _event_courseid(event),
        "timemodified": _iso_from_timestamp(modified) if modified is not None else None,
    }


def _event_courseid(event: dict) -> int | None:
    courseid = event.get("courseid")
    course = event.get("course")
    if courseid is None and isinstance(course, dict):
        courseid = course.get("id")
    if courseid is None and event.get("eventtype") == "site":
        courseid = 1
    try:
        return int(courseid) if courseid is not None else None
    except (TypeError, ValueError):
        return None


def _calendar_tool_error(tool_name: str, error: Exception) -> dict:
    if isinstance(error, ToolValidationError):
        details = {
            "tool": tool_name,
            "parameter": error.parameter,
            "message": str(error),
        }
    elif isinstance(error, MoodleError):
        details = {
            "tool": tool_name,
            "wsfunction": error.function,
            "errorcode": error.code,
            "message": error.message,
        }
    else:
        _LOGGER.exception("Unexpected error in %s", tool_name, exc_info=error)
        details = {
            "tool": tool_name,
            "code": "internal_error",
            "message": str(error) or "The operation failed.",
        }
    return {"error": details}


def _positive_integer(value, parameter: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolValidationError(parameter, "Must be a positive integer.")
    return value


def _register_calendar_tools(server, client=None) -> None:
    """Register calendar tools; list_courses is shared with the main server."""
    if client is None:
        client = MoodleClient()

    @server.tool()
    @_logged_tool("get_calendar_events")
    def get_calendar_events(
        start: str | None = None,
        end: str | None = None,
        courseid: int | None = None,
        eventtype: Literal["user", "course", "site"] | None = None,
        eventids: list[int] | None = None,
        query: str | None = None,
    ) -> dict:
        """Get calendar events in a time range, optionally filtering by course, type,
        ids, or a case-insensitive text match. Times must be ISO-8601 with an offset;
        omitted dates default to local midnight today through 30 days later."""
        try:
            start_value = start if start is not None else _local_midnight_today().isoformat()
            start_ts = _calendar_timestamp(start_value, "start")
            end_ts = (
                start_ts + 30 * 24 * 60 * 60
                if end is None
                else _calendar_timestamp(end, "end")
            )
            if end_ts <= start_ts:
                raise ToolValidationError("end", "Must be later than start.")
            if eventtype not in (None, "user", "course", "site"):
                raise ToolValidationError("eventtype", "Must be user, course, or site.")
            if courseid is not None:
                _positive_integer(courseid, "courseid")
            if eventids is not None and any(
                isinstance(item, bool) or not isinstance(item, int) or item <= 0
                for item in eventids
            ):
                raise ToolValidationError(
                    "eventids", "All event ids must be positive integers."
                )

            if State.wstoken:
                events = _ws_calendar_events(start_ts, end_ts, courseid, eventids)
            elif eventids is not None:
                events = []
                for eventid in eventids:
                    result = client.moodle_call(
                        "core_calendar_get_calendar_event_by_id",
                        {"eventid": eventid},
                    )
                    event = result.get("event") if isinstance(result, dict) else None
                    if not isinstance(event, dict):
                        raise MoodleError(
                            "core_calendar_get_calendar_event_by_id",
                            "invalid_response",
                            "Moodle did not return the requested calendar event.",
                        )
                    events.append(event)
            else:
                events_by_id = {}
                for year, month in _calendar_months(start_ts, end_ts):
                    result = client.moodle_call(
                        "core_calendar_get_calendar_monthly_view",
                        {
                            "year": year,
                            "month": month,
                            "courseid": courseid or 1,
                            "categoryid": None,
                            "includenavigation": False,
                            "mini": False,
                            "day": 1,
                            "view": "month",
                        },
                    )
                    for event in _events_from_month_view(result):
                        eventid = event.get("id")
                        if eventid is None:
                            raise MoodleError(
                                "core_calendar_get_calendar_monthly_view",
                                "invalid_response",
                                "Moodle returned a calendar event without an id.",
                            )
                        events_by_id.setdefault(eventid, event)
                events = list(events_by_id.values())

                ranged_events = []
                for event in events:
                    try:
                        event_start = int(event["timestart"])
                        event_duration = int(event.get("timeduration", 0))
                        if event_duration < 0:
                            raise ValueError("negative event duration")
                    except (KeyError, TypeError, ValueError) as exc:
                        raise MoodleError(
                            "core_calendar_get_calendar_monthly_view",
                            "invalid_response",
                            "Moodle returned an event with an invalid time or duration.",
                        ) from exc
                    if event_start <= end_ts and event_start + event_duration >= start_ts:
                        ranged_events.append(event)
                events = ranged_events

            if eventtype is not None:
                events = [event for event in events if event.get("eventtype") == eventtype]
            if courseid is not None:
                events = [event for event in events if _event_courseid(event) == courseid]
            if eventids is not None:
                requested_ids = set(eventids)
                events = [event for event in events if event.get("id") in requested_ids]
            if query:
                needle = query.casefold()
                events = [
                    event for event in events
                    if needle in str(event.get("name", "")).casefold()
                    or needle in str(event.get("description", "")).casefold()
                ]
            events.sort(key=lambda event: int(event.get("timestart", 0)))
            total = len(events)
            selected = events[:_CALENDAR_MAX_EVENTS]
            return {
                "total_matching": total,
                "returned_count": len(selected),
                "truncated": total > _CALENDAR_MAX_EVENTS,
                "events": [_output_event(event) for event in selected],
            }
        except Exception as exc:
            return _calendar_tool_error("get_calendar_events", exc)

    @server.tool()
    @_logged_tool("create_calendar_event")
    def create_calendar_event(
        name: str,
        timestart: str,
        eventtype: Literal["user", "course", "group"],
        description: str = "",
        duration_minutes: int = 0,
        courseid: int | None = None,
        groupid: int | None = None,
        repeat: RepeatSpec | None = None,
    ) -> dict:
        """Create a user, course, or group event. Use list_courses for course ids.
        Course/group events require courseid; group events also require groupid.
        User events forbid both. timestart must be ISO-8601 with an explicit timezone offset
        and minute precision. Moodle's calendar form supports weekly repeats only."""
        try:
            if not isinstance(name, str) or not name.strip():
                raise ToolValidationError("name", "Must not be empty.")
            start_ts = _calendar_form_timestamp(timestart, "timestart")
            if eventtype not in ("user", "course", "group"):
                raise ToolValidationError("eventtype", "Must be user, course, or group.")
            if eventtype in ("course", "group") and courseid is None:
                raise ToolValidationError("courseid", "Required for course and group events.")
            if eventtype == "user" and courseid is not None:
                raise ToolValidationError("courseid", "Not allowed for user events.")
            if eventtype == "group" and groupid is None:
                raise ToolValidationError("groupid", "Required for group events.")
            if eventtype != "group" and groupid is not None:
                raise ToolValidationError("groupid", "Only allowed for group events.")
            if courseid is not None:
                _positive_integer(courseid, "courseid")
            if groupid is not None:
                _positive_integer(groupid, "groupid")
            if (
                isinstance(duration_minutes, bool)
                or not isinstance(duration_minutes, int)
                or duration_minutes < 0
            ):
                raise ToolValidationError(
                    "duration_minutes", "Must be a non-negative integer."
                )

            repeats = None
            if repeat is not None:
                if not isinstance(repeat, dict):
                    raise ToolValidationError("repeat", "Must be an object.")
                repeats = repeat.get("repeats")
                period_minutes = repeat.get("period_minutes")
                if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
                    raise ToolValidationError(
                        "repeat.repeats", "Must be an integer of at least 1."
                    )
                if (
                    isinstance(period_minutes, bool)
                    or not isinstance(period_minutes, int)
                    or period_minutes < 1
                ):
                    raise ToolValidationError(
                        "repeat.period_minutes", "Must be an integer of at least 1."
                    )
                if period_minutes != 7 * 24 * 60:
                    raise ToolValidationError(
                        "repeat.period_minutes",
                        "Weekly repeats only (7*24*60 minutes).",
                    )

            if State.wstoken:
                params: dict[str, str | int] = {
                    "events[0][name]": name.strip(),
                    "events[0][description]": description or "",
                    "events[0][eventtype]": eventtype,
                    "events[0][timestart]": start_ts,
                    "events[0][duration]": duration_minutes * 60,
                }
                if eventtype in ("course", "group"):
                    params["events[0][courseid]"] = courseid
                if eventtype == "group":
                    params["events[0][groupid]"] = groupid
                if repeats is not None:
                    params["events[0][repeats]"] = repeats
                result = moodle_ws("core_calendar_create_calendar_events", **params)
                created_list = (
                    result.get("events") if isinstance(result, dict) else result
                )
                created = (
                    created_list[0]
                    if isinstance(created_list, list)
                    and created_list
                    and isinstance(created_list[0], dict)
                    else {}
                )
                if created.get("id") is None:
                    raise MoodleError(
                        "core_calendar_create_calendar_events",
                        "invalid_response",
                        "Moodle did not return the id of the created event.",
                    )
                return _output_event({
                    **created,
                    "name": created.get("name", name.strip()),
                    "description": created.get("description", description or ""),
                    "timestart": created.get("timestart", start_ts),
                    "duration": created.get("duration", duration_minutes * 60),
                    "eventtype": created.get("eventtype", eventtype),
                    "courseid": created.get("courseid", courseid),
                })

            changes: dict[str, str | int] = {
                "name": name.strip(),
                "description[text]": description or "",
                "eventtype": eventtype,
                "courseid": courseid or 0,
                "duration": 2 if duration_minutes else 0,
            }
            if duration_minutes:
                changes["timedurationminutes"] = duration_minutes
            if eventtype == "group":
                changes["groupid"] = groupid
            if repeats is not None:
                changes["repeat"] = 1
                changes["repeats"] = repeats

            created_id = client.submit_event_form(
                "new",
                changes,
                timestart=start_ts,
                courseid=courseid if eventtype in ("course", "group") else None,
            )
            if created_id is None:
                raise MoodleError(
                    "calendar_event_form",
                    "invalid_response",
                    "Moodle did not return the id of the created event.",
                )
            result = client.moodle_call(
                "core_calendar_get_calendar_event_by_id",
                {"eventid": created_id},
            )
            created = result.get("event") if isinstance(result, dict) else None
            if not isinstance(created, dict):
                raise MoodleError(
                    "core_calendar_get_calendar_event_by_id",
                    "invalid_response",
                    "Moodle did not return the created calendar event.",
                )
            return _output_event(created)
        except Exception as exc:
            return _calendar_tool_error("create_calendar_event", exc)

    @server.tool()
    @_logged_tool("update_calendar_event")
    def update_calendar_event(
        eventid: int,
        name: str | None = None,
        description: str | None = None,
        timestart: str | None = None,
        duration_minutes: int | None = None,
    ) -> dict:
        """Update supplied fields on an existing event. Omitted values remain unchanged.
        timestart must include an ISO-8601 timezone offset and minute precision."""
        try:
            _positive_integer(eventid, "eventid")
            supplied = {
                "name": name,
                "description": description,
                "timestart": timestart,
                "duration_minutes": duration_minutes,
            }
            if all(value is None for value in supplied.values()):
                raise ToolValidationError("fields", "Provide at least one field to update.")
            changes: dict[str, str | int] = {}
            if name is not None:
                if not name.strip():
                    raise ToolValidationError("name", "Must not be empty.")
                changes["name"] = name.strip()
            if description is not None:
                changes["description[text]"] = description
            start_ts = (
                _calendar_form_timestamp(timestart, "timestart")
                if timestart is not None
                else None
            )
            if duration_minutes is not None:
                if (
                    isinstance(duration_minutes, bool)
                    or not isinstance(duration_minutes, int)
                    or duration_minutes < 0
                ):
                    raise ToolValidationError(
                        "duration_minutes", "Must be a non-negative integer."
                    )
                changes["duration"] = 2 if duration_minutes else 0
                if duration_minutes:
                    changes["timedurationminutes"] = duration_minutes
            if State.wstoken:
                params: dict[str, str | int] = {"events[0][eventid]": eventid}
                if name is not None:
                    params["events[0][name]"] = name.strip()
                if description is not None:
                    params["events[0][description]"] = description
                if start_ts is not None:
                    params["events[0][timestart]"] = start_ts
                if duration_minutes is not None:
                    params["events[0][duration]"] = duration_minutes * 60
                moodle_ws("core_calendar_update_calendar_events", **params)
                return {"updated": True, "eventid": eventid}
            result = client.moodle_call(
                "core_calendar_get_calendar_event_by_id",
                {"eventid": eventid},
            )
            event = result.get("event") if isinstance(result, dict) else None
            if not isinstance(event, dict):
                raise MoodleError(
                    "core_calendar_get_calendar_event_by_id",
                    "invalid_response",
                    "Moodle did not return the calendar event to update.",
                )
            client.submit_event_form(
                "edit",
                changes,
                eventid=eventid,
                timestart=start_ts,
                courseid=_event_courseid(event) or 1,
            )
            return {"updated": True, "eventid": eventid}
        except Exception as exc:
            return _calendar_tool_error("update_calendar_event", exc)

    @server.tool()
    @_logged_tool("delete_calendar_event")
    def delete_calendar_event(eventid: int) -> dict:
        """Permanently delete an event. Confirm the deletion with the user before calling.
        Moodle checks your account's calendar permissions before deleting it."""
        try:
            _positive_integer(eventid, "eventid")
            if State.wstoken:
                moodle_ws(
                    "core_calendar_delete_calendar_events",
                    **{"events[0][eventid]": eventid, "events[0][repeat]": 0},
                )
            else:
                client.moodle_call(
                    "core_calendar_delete_calendar_events",
                    {"events": [{"eventid": eventid, "repeat": False}]},
                )
            return {"deleted": True, "eventid": eventid}
        except Exception as exc:
            return _calendar_tool_error("delete_calendar_event", exc)


# ---------------------------------------------------------------------------
# MCP server thread (runs in the background)
# ---------------------------------------------------------------------------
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
                    "It uses your signed-in Moodle session; Moodle still enforces the "
                    "assignment's upload and submission permissions.\n"
                    "6. Calendar tools use the signed-in Moodle session and list_courses "
                    "for course ids; Moodle enforces the account's calendar permissions. "
                    "Calendar date/time inputs must be ISO-8601 with an explicit timezone "
                    "offset. Confirm with the user before deleting an event.\n"
                    "MCP tool access is kept in memory and can be viewed in the UI. "
                    "The access log does not include cookies, arguments, or Moodle content.\n"
                    "If a tool returns {'error': ...}, show that message to the user. "
                    "A 'Not authenticated' / HTTP 401 error means the Moodle session "
                    "cookie has expired and must be updated in the UI. When signed in "
                    "with a web-service token (wstoken), tools use Moodle's REST API; an "
                    "'invalidtoken' error means the token was revoked — sign in again "
                    "via the QR code."
                ),
            )
            register_tools(server)
            starlette_app = server.streamable_http_app(stateless_http=True, json_response=True)

            config = uvicorn.Config(
                starlette_app,
                host=self.host,
                port=self.port,
                log_level="warning",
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
            if State.wstoken:
                return json.dumps(_ws_user_courses(), ensure_ascii=False, indent=2)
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
            if State.wstoken:
                sections = [
                    {"id": s["id"], "title": s["title"], "file_count": s["file_count"]}
                    for s in _ws_sections(course_id)
                ]
            else:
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
            if State.wstoken:
                for section in _ws_sections(course_id):
                    if section["id"] == str(section_id):
                        files = [_ws_module_entry(m) for m in section["modules"]]
                        return json.dumps(
                            {"course_id": course_id, "section_id": section_id,
                             "files": files},
                            ensure_ascii=False, indent=2)
                raise RuntimeError(f"Section {section_id} not found in this course.")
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
            if State.wstoken:
                content, resolved_name, content_type = _ws_download_bytes(
                    url, max_bytes=500_000_000)
                name = filename or resolved_name or "download.bin"
                name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
                directory = save_dir if save_dir else "."
                os.makedirs(directory, exist_ok=True)
                path = os.path.join(directory, name)
                with open(path, "wb") as f:
                    f.write(content)
                return json.dumps({
                    "saved_to": path,
                    "bytes": len(content),
                    "content_type": content_type,
                }, ensure_ascii=False)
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
            if State.wstoken:
                files = _ws_folder_files(module_id)
            else:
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
            if State.wstoken:
                sections = [
                    {"id": s["id"], "title": s["title"],
                     "activities": [_ws_module_entry(m) for m in s["modules"]]}
                    for s in _ws_sections(course_id)
                ]
            else:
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
            if State.wstoken:
                content, filename, _content_type = _ws_download_bytes(url)
            else:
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
            if State.wstoken:
                return json.dumps(
                    _ws_assignment_details(module_id), ensure_ascii=False, indent=2)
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

        Uses the signed-in Moodle session and Moodle's normal assignment form.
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
            if State.wstoken:
                return _ws_upload_assignment_file(
                    module_id, local_path, file_size, replace_existing)
            if not State.cookie:
                raise RuntimeError(
                    "Sign in to Moodle or enter a valid Moodle session cookie first."
                )

            session = _session()
            assignment_url = (
                f"{State.base_url}/mod/assign/view.php?id={module_id}"
            )
            assignment_page = _get_moodle(
                session, assignment_url, timeout=60
            )
            if (
                assignment_page.status_code == 401
                or "login/index.php" in assignment_page.url
            ):
                raise RuntimeError(
                    "Not authenticated. Update the Moodle session cookie in the server window."
                )
            assignment_page.raise_for_status()

            details = parse_assignment_details(assignment_page.text, module_id)
            existing_files = [
                item for item in details["files"] if item["role"] == "submission"
            ]
            if existing_files and not replace_existing:
                raise RuntimeError(
                    "This assignment already has submitted file(s). Set "
                    "replace_existing=true only if you intend to replace its file list."
                )

            edit_url = f"{assignment_url}&action=editsubmission"
            submission_page = _get_moodle(session, edit_url, timeout=60)
            if (
                submission_page.status_code == 401
                or "login/index.php" in submission_page.url
            ):
                raise RuntimeError(
                    "Not authenticated. Update the Moodle session cookie in the server window."
                )
            submission_page.raise_for_status()
            sesskey = _extract_sesskey(submission_page.text)
            form_action, form_values = _moodle_form_values(
                submission_page.text,
                required_field="files_filemanager",
                form_description="an assignment submission form",
                function="assignment_submission_form",
            )
            submit_name, submit_value = _moodle_form_submitter(
                submission_page.text, "files_filemanager"
            )
            try:
                draft_item_id = int(form_values["files_filemanager"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError(
                    "Moodle did not provide an assignment draft-file area."
                ) from exc
            if draft_item_id <= 0:
                raise RuntimeError("Moodle returned an invalid assignment draft-file area.")

            filemanager_options, repository_id = _find_filemanager_config(
                submission_page.text
            )
            context_id = _moodle_context_id(
                submission_page.text, filemanager_options
            )
            if existing_files and replace_existing:
                _clear_assignment_draft_files(session, draft_item_id, sesskey)

            upload_data = [
                ("action", "upload"),
                ("repo_id", str(repository_id)),
                ("ctx_id", str(context_id)),
                ("env", "filemanager"),
                ("itemid", str(draft_item_id)),
                ("sesskey", sesskey),
                ("title", os.path.basename(local_path)),
                ("savepath", "/"),
            ]
            for key in ("maxbytes", "areamaxbytes"):
                value = filemanager_options.get(key)
                if isinstance(value, (int, float)) and value >= 0:
                    upload_data.append((key, str(int(value))))
            accepted_types = filemanager_options.get("accepted_types", "*")
            filepicker_options = filemanager_options.get("filepicker")
            if (
                accepted_types == "*"
                and isinstance(filepicker_options, dict)
            ):
                accepted_types = filepicker_options.get("accepted_types", "*")
            if isinstance(accepted_types, (list, tuple)):
                upload_data.extend(
                    ("accepted_types[]", str(value))
                    for value in accepted_types
                )
            else:
                upload_data.append(("accepted_types[]", str(accepted_types or "*")))

            with open(local_path, "rb") as file_handle:
                upload_response = session.post(
                    _same_origin_url(
                        f"{State.base_url}/repository/repository_ajax.php"
                    ),
                    data=upload_data,
                    files={
                        "repo_upload_file": (
                            os.path.basename(local_path), file_handle
                        )
                    },
                    timeout=120,
                    allow_redirects=False,
                )
            if upload_response.status_code in (301, 302, 303, 307, 308):
                raise RuntimeError(
                    "Moodle redirected the file upload instead of accepting it."
                )
            if (
                upload_response.status_code == 401
                or "login/index.php" in upload_response.url
            ):
                raise RuntimeError(
                    "The Moodle session has expired. Update the session cookie in the server window."
                )
            if upload_response.status_code >= 400:
                raise RuntimeError(
                    f"Moodle's assignment file-upload endpoint returned HTTP "
                    f"{upload_response.status_code}."
                )
            try:
                uploaded = upload_response.json()
            except ValueError as exc:
                raise RuntimeError(
                    "Moodle returned an unexpected assignment file-upload response."
                ) from exc
            if not isinstance(uploaded, dict) or uploaded.get("error"):
                if isinstance(uploaded, dict) and uploaded.get("error"):
                    raise RuntimeError(str(uploaded["error"]))
                raise RuntimeError("Moodle returned an unexpected upload response.")
            if int(uploaded.get("id", -1)) != draft_item_id:
                raise RuntimeError(
                    "Moodle uploaded the file to an unexpected draft area."
                )

            form_values["files_filemanager"] = str(draft_item_id)
            form_values["sesskey"] = sesskey
            form_values[submit_name] = submit_value
            form_url = (
                urljoin(submission_page.url, form_action)
                if form_action
                else submission_page.url
            )
            form_url = _same_origin_url(form_url)
            form_response = session.post(
                form_url,
                data=form_values,
                timeout=60,
                allow_redirects=False,
            )
            if form_response.status_code in (301, 302, 303, 307, 308):
                location = form_response.headers.get("Location", "")
                if "login/index.php" in location or "/auth/" in location:
                    raise RuntimeError(
                        "The Moodle session has expired. Update the session cookie in the server window."
                    )
                redirect_url = _same_origin_url(
                    urljoin(form_url, location)
                )
                if not urlparse(redirect_url).path.endswith(
                    "/mod/assign/view.php"
                ):
                    raise RuntimeError(
                        "Moodle redirected the assignment form to an unexpected page."
                    )
            elif form_response.status_code == 401 or "login/index.php" in form_response.url:
                raise RuntimeError(
                    "The Moodle session has expired. Update the session cookie in the server window."
                )
            else:
                error_soup = BeautifulSoup(form_response.text, "html.parser")
                errors = [
                    item.get_text(" ", strip=True)
                    for item in error_soup.select(
                        ".error, .form-error, [role='alert']"
                    )
                    if item.get_text(" ", strip=True)
                ]
                raise RuntimeError(
                    "; ".join(dict.fromkeys(errors))
                    or "Moodle did not confirm saving the assignment draft."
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

    _register_calendar_tools(server)


# ---------------------------------------------------------------------------
# Tkinter UI
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Moodle MCP Server")
        root.geometry("560x660")
        root.minsize(480, 580)

        tk.Label(root,
                 text="Moodle session cookie — paste 'MoodleSession=…' or just the raw value:",
                 anchor="w").pack(fill="x", padx=12, pady=(12, 2))
        self.cookie_var = tk.StringVar()
        cookie_frame = tk.Frame(root)
        cookie_frame.pack(fill="x", padx=12)
        self.cookie_entry = tk.Entry(cookie_frame, textvariable=self.cookie_var, font=("TkDefaultFont", 10))
        self.cookie_entry.pack(side="left", fill="x", expand=True)
        self.paste_cookie_btn = tk.Button(
            cookie_frame,
            text="Paste from clipboard",
            command=self._paste_cookie)
        self.paste_cookie_btn.pack(side="left", padx=6)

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

        tk.Label(
            root,
            text="Web-service token (wstoken) — obtained automatically via the QR code:",
            anchor="w",
            wraplength=530,
            justify="left").pack(fill="x", padx=12, pady=(8, 2))
        token_frame = tk.Frame(root)
        token_frame.pack(fill="x", padx=12)
        self.profile_qr_btn = tk.Button(
            token_frame, text="Fetch QR from profile & redeem",
            command=self._start_profile_qr_login)
        self.profile_qr_btn.pack(side="left")
        self.verify_token_btn = tk.Button(
            token_frame, text="Verify", command=self._verify_token)
        self.verify_token_btn.pack(side="left", padx=6)
        self.forget_token_btn = tk.Button(
            token_frame, text="Remove", command=self._forget_token)
        self.forget_token_btn.pack(side="left", padx=6)
        self.token_status = tk.Label(
            root, text="wstoken: none stored", anchor="w", fg="#555",
            wraplength=530, justify="left")
        self.token_status.pack(fill="x", padx=12, pady=(2, 0))
        tk.Label(
            root,
            text="With the session cookie, the QR code embedded in /user/profile.php "
                 "(#qrcode data-URI image) is fetched, decoded and redeemed via "
                 "tool_mobile_get_tokens_for_qr_login — the key was created from this PC's IP, so it matches. "
                 "QR keys are single-use and expire after a few minutes; the wstoken "
                 "itself stays valid until revoked and is stored in a local config file. "
                 "Verify checks the token via core_webservice_get_site_info and shows "
                 "user, site and available web-service functions. When a wstoken is "
                 "set, tools use Moodle's REST web services.",
            anchor="w",
            fg="#666",
            wraplength=530,
            justify="left").pack(fill="x", padx=12, pady=(2, 0))
        self.status = tk.Label(root, text="No credentials set.", anchor="w", fg="#555")
        self.status.pack(fill="x", padx=12, pady=(6, 0))

        info_frame = tk.Frame(root)
        info_frame.pack(fill="both", expand=True, padx=12, pady=12)
        self.logged_in_label = tk.Label(
            info_frame,
            text="Logged in as:  —",
            wraplength=520,
            justify="left")
        self.logged_in_label.pack(anchor="w")
        self.port_label = tk.Label(info_frame, text="—")
        self.port_label.pack(anchor="w")
        endpoint_frame = tk.Frame(info_frame)
        endpoint_frame.pack(fill="x", pady=(4, 0))
        self.url_label = tk.Label(
            endpoint_frame, text="MCP endpoint:  —", fg="#0366d6", anchor="w")
        self.url_label.pack(side="left", fill="x", expand=True)
        self.copy_endpoint_btn = tk.Button(
            endpoint_frame,
            text="Copy endpoint",
            command=self._copy_endpoint,
            state="disabled")
        self.copy_endpoint_btn.pack(side="right", padx=(6, 0))
        tk.Label(info_frame, text="Any MCP client (Claude Desktop, Cursor, etc.) can connect to the URL above.",
                 fg="#888", wraplength=520).pack(anchor="w", pady=(10, 0))

        btn_frame = tk.Frame(root)
        btn_frame.pack(fill="x", padx=12, pady=(0, 12))
        self.start_btn = tk.Button(btn_frame, text="Start server", command=self._toggle_server, state="disabled")
        self.start_btn.pack(side="left")
        self.auto_start_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            btn_frame,
            text="Auto start server",
            variable=self.auto_start_var,
            command=self._on_auto_start_change).pack(side="left", padx=(12, 0))
        self.network_btn = tk.Button(
            btn_frame,
            text="Enable network access",
            command=self._toggle_network_access)
        self.network_btn.pack(side="right")
        port_frame = tk.Frame(btn_frame)
        port_frame.pack(side="right", padx=(0, 8))
        tk.Label(port_frame, text="Port:").pack(side="left", padx=(0, 4))
        self.port_var = tk.StringVar(value="8765")
        self.port_dropdown = ttk.Combobox(
            port_frame,
            textvariable=self.port_var,
            values=tuple(str(port) for port in range(8765, 8776)),
            state="readonly",
            width=6)
        self.port_dropdown.pack(side="left")

        self.log_text = tk.Text(root, height=8, font=("TkFixedFont", 9), state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=False, padx=12, pady=(0, 12))
        self._access_log_sequence = 0

        self.cookie_var.trace_add("write", lambda *_: self._on_cookie_change())
        self.server_thread = None
        self.uvicorn_server = None
        self.endpoint_url = ""
        self.network_enabled = False
        self.restart_after_stop = False
        self.cookie_check_after_id = None
        self.browser_login_thread = None
        self.browser_login_cancel = None
        self.token_login_thread = None
        self.root.after(500, self._append_access_logs)

        saved_token = _load_saved_wstoken()
        if saved_token:
            State.wstoken = saved_token
            self.status.config(text="Checking saved wstoken …", fg="#0366d6")
            self._log("Found a saved wstoken; checking it against Moodle.")
            self.root.after(700, self._check_saved_token)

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
                state="normal"
                if (State.logged_in_user or State.token_user)
                else "disabled")

    def _refresh_auth_ui(self):
        creds = self._credentials()
        if creds:
            self.status.config(
                text="Signed in via " + " + ".join(creds), fg="#1a7f3b")
            names = []
            if State.token_user:
                names.append(State.token_user)
            if State.logged_in_user:
                names.append(State.logged_in_user)
            self.logged_in_label.config(text="Logged in as:  " + " / ".join(names))
        else:
            self.status.config(text="No valid credentials set.", fg="#555")
            self.logged_in_label.config(text="Logged in as:  —")
        self.token_status.config(text=self._token_status_text())
        self._update_start_btn()

    def _verify_token(self):
        """Verify the stored wstoken against Moodle and show its info."""
        if not State.wstoken:
            self.status.config(
                text="No wstoken stored — fetch the QR code first.", fg="#c62828")
            return
        if self.token_login_thread and self.token_login_thread.is_alive():
            return
        self.status.config(text="Verifying wstoken …", fg="#0366d6")
        self._log("Verifying wstoken via core_webservice_get_site_info.")

        def worker():
            error = None
            try:
                _apply_ws_site_info(ws_site_info())
            except Exception as e:  # noqa: BLE001
                error = str(e)
                State.token_user = ""
                State.token_site = ""
                State.token_functions = None

            def done():
                self.token_login_thread = None
                self._refresh_auth_ui()
                if error:
                    self.status.config(
                        text="wstoken verification failed: " + error, fg="#c62828")
                    self._log("wstoken verification failed: " + error)
                else:
                    self.status.config(text="wstoken verified.", fg="#1a7f3b")
                    self._log("wstoken verified — " + self._token_status_text())
                    self._maybe_auto_start_server()

            try:
                self.root.after(0, done)
            except tk.TclError:
                pass

        self.token_login_thread = threading.Thread(target=worker, daemon=True)
        self.token_login_thread.start()

    def _start_profile_qr_login(self):
        """Fetch the QR from the profile page (cookie) and redeem it for a wstoken."""
        if self.token_login_thread and self.token_login_thread.is_alive():
            return
        if not State.cookie:
            self.status.config(
                text="Fetching the profile QR code needs the MoodleSession cookie first.",
                fg="#c62828")
            return
        self.status.config(text="Fetching QR code from the profile page …", fg="#0366d6")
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
            self._refresh_auth_ui()
            if error:
                self.status.config(
                    text="QR sign-in failed: " + error, fg="#c62828")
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
        self.status.config(text="Checking saved wstoken …", fg="#0366d6")

        def worker():
            try:
                _apply_ws_site_info(ws_site_info())
                self.root.after(0, lambda: (
                    self._refresh_auth_ui(),
                    self._log("Saved wstoken valid — " + self._token_status_text()),
                    self._maybe_auto_start_server()))
            except Exception as e:  # noqa: BLE001
                State.wstoken = ""
                State.token_user = ""
                State.token_site = ""
                State.token_functions = None
                _clear_saved_wstoken()
                self.root.after(0, lambda: (
                    self._refresh_auth_ui(),
                    self._log("Saved wstoken check failed: " + str(e))))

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
        self.status.config(
            text="Complete Microsoft sign-in in the temporary browser window.",
            fg="#0366d6",
        )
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
            self.cookie_var.set(cookie)
        if error:
            self.status.config(text=error, fg="#c62828")
            self._log(error)
            return
        if cookie:
            self._log("Microsoft sign-in succeeded; imported the Moodle session cookie.")
        else:
            message = "Browser sign-in ended without an authenticated Moodle session."
            self.status.config(text=message, fg="#c62828")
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
                self.status.config(text="No credentials set.", fg="#555")
            return
        self.status.config(text="Checking Moodle session cookie …", fg="#0366d6")
        self.cookie_check_after_id = self.root.after(700, self._check_cookie)

    def _check_cookie(self):
        """Verify the cookie by loading the dashboard in a background thread."""
        self.cookie_check_after_id = None
        if not State.cookie:
            if not State.token_user:
                self.status.config(text="No credentials set.", fg="#555")
            return
        checked_cookie = State.cookie
        self.status.config(text="Checking cookie …", fg="#0366d6")

        def worker():
            try:
                r = _get(f"{State.base_url}/my/")
                text = BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)
                who = _extract_logged_in_user(text)
                if State.cookie != checked_cookie:
                    return
                State.logged_in_user = who
                self.root.after(0, lambda: self._cookie_check_succeeded(who))
            except RuntimeError as e:
                if State.cookie != checked_cookie:
                    return
                State.logged_in_user = ""
                self.root.after(0, lambda: (
                    self._refresh_auth_ui(),
                    self.status.config(text="Cookie not valid: " + str(e), fg="#c62828"),
                    self._log("Cookie check failed: " + str(e))))
            except Exception as e:  # noqa: BLE001
                if State.cookie != checked_cookie:
                    return
                State.logged_in_user = ""
                self.root.after(0, lambda: (
                    self._refresh_auth_ui(),
                    self.status.config(text=f"Check error: {e}", fg="#c62828"),
                    self._log(f"Cookie check error: {e}")))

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
        self._maybe_auto_start_server()

    def _maybe_auto_start_server(self):
        if (
            self.auto_start_var.get()
            and (State.logged_in_user or State.token_user)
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
        self.paste_cookie_btn.config(state="disabled")
        self.browser_login_btn.config(state="disabled")
        self.profile_qr_btn.config(state="disabled")
        self.verify_token_btn.config(state="disabled")
        self.forget_token_btn.config(state="disabled")
        self.network_btn.config(state="normal")
        self.port_dropdown.config(state="disabled")
        self._log(f"Starting MCP server on {display_host}:{port} …")
        self.port_label.config(text=f"{display_host}:{port}")
        self.endpoint_url = f"http://{display_host}:{port}/mcp"
        self.url_label.config(
            text=f"MCP endpoint:  {self.endpoint_url}")
        self.copy_endpoint_btn.config(state="normal")

        def on_ready(_host, port_):
            self.root.after(0, lambda: (
                self._log(
                    f"Server is up. Endpoint: "
                    f"http://{display_host}:{port_}/mcp"),
                self.status.config(text="Running.", fg="#1a7f3b")))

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
            self.status.config(text=f"Could not copy endpoint: {e}", fg="#c62828")
            self._log(f"Could not copy endpoint: {e}")
            return
        self.status.config(text="MCP endpoint copied to clipboard.", fg="#1a7f3b")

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

        if self.server_thread is not None:
            self.restart_after_stop = True
            self._stop_server()

    def _server_stopped(self):
        self.server_thread = None
        self.uvicorn_server = None
        self.start_btn.config(
            text="Start server",
            state="normal" if (State.logged_in_user or State.token_user) else "disabled")
        self.paste_cookie_btn.config(state="normal")
        self.browser_login_btn.config(
            state=(
                "disabled"
                if self.browser_login_thread and self.browser_login_thread.is_alive()
                else "normal"))
        self.profile_qr_btn.config(state="normal")
        self.verify_token_btn.config(state="normal")
        self.forget_token_btn.config(state="normal")
        self.port_dropdown.config(state="readonly")
        self.port_label.config(text="—")
        self.url_label.config(text="MCP endpoint:  —")
        self.endpoint_url = ""
        self.copy_endpoint_btn.config(state="disabled")
        self.status.config(text="Stopped.", fg="#888")
        if self.restart_after_stop:
            self.restart_after_stop = False
            self.root.after(100, self._start_server)

    def _server_start_failed(self):
        self.server_thread = None
        self.uvicorn_server = None
        self.restart_after_stop = False
        self.start_btn.config(
            text="Start server",
            state="normal" if (State.logged_in_user or State.token_user) else "disabled")
        self.paste_cookie_btn.config(state="normal")
        self.browser_login_btn.config(
            state=(
                "disabled"
                if self.browser_login_thread and self.browser_login_thread.is_alive()
                else "normal"))
        self.profile_qr_btn.config(state="normal")
        self.verify_token_btn.config(state="normal")
        self.forget_token_btn.config(state="normal")
        self.port_dropdown.config(state="readonly")
        self.port_label.config(text="—")
        self.url_label.config(text="MCP endpoint:  —")
        self.endpoint_url = ""
        self.copy_endpoint_btn.config(state="disabled")
        self.status.config(text="Failed to start server.", fg="#c62828")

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
    root = tk.Tk()
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app._on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
