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
from tkinter import ttk
import zipfile
from datetime import datetime, time as datetime_time, timedelta, timezone
from io import BytesIO
from functools import wraps
from typing import Literal
from typing_extensions import TypedDict
from urllib.parse import unquote, urlencode, urljoin, urlparse
from xml.etree import ElementTree
from bs4 import BeautifulSoup


# ---------------------------------------------------------------------------
# Shared state (the cookie is set from the UI; tools read it live)
# ---------------------------------------------------------------------------
class State:
    cookie = ""            # e.g. "MoodleSession=abc123"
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

            if eventids is not None:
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
                        "Moodle's calendar form supports weekly repeats only.",
                    )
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
                    "cookie has expired and must be updated in the UI."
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
        root.geometry("560x520")
        root.minsize(480, 450)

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
        self.status = tk.Label(root, text="No cookie set.", anchor="w", fg="#555")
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
        self.root.after(500, self._append_access_logs)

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
        self.logged_in_label.config(text="Logged in as:  —")
        if self.server_thread is None:
            self.start_btn.config(state="disabled")
        if self.cookie_check_after_id is not None:
            self.root.after_cancel(self.cookie_check_after_id)
            self.cookie_check_after_id = None
        if not State.cookie:
            self.status.config(text="No cookie set.", fg="#555")
            return
        self.status.config(text="Checking Moodle session automatically …", fg="#0366d6")
        self.cookie_check_after_id = self.root.after(700, self._check_cookie)

    def _check_cookie(self):
        """Verify the cookie by loading the dashboard in a background thread."""
        self.cookie_check_after_id = None
        if not State.cookie:
            self.status.config(text="No cookie set.", fg="#555")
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
                    self.status.config(text="Cookie not valid.", fg="#c62828"),
                    self.logged_in_label.config(text="Logged in as:  —"),
                    self.start_btn.config(state="disabled") if self.server_thread is None else None,
                    self._log("Cookie check failed: " + str(e))))
            except Exception as e:  # noqa: BLE001
                if State.cookie != checked_cookie:
                    return
                State.logged_in_user = ""
                self.root.after(0, lambda: (
                    self.status.config(text=f"Check error: {e}", fg="#c62828"),
                    self.logged_in_label.config(text="Logged in as:  —"),
                    self.start_btn.config(state="disabled") if self.server_thread is None else None,
                    self._log(f"Cookie check error: {e}")))

        threading.Thread(target=worker, daemon=True).start()

    def _cookie_check_succeeded(self, who):
        self.status.config(
            text=f"Cookie valid — logged in as {who}",
            fg="#1a7f3b")
        self.logged_in_label.config(
            text=f"Logged in as:  {who}" if who != "?" else "Logged in as:  ?")
        if self.server_thread is None:
            self.start_btn.config(state="normal")
        self._log(f"Cookie check OK: logged in as {who}")
        self._maybe_auto_start_server()

    def _on_auto_start_change(self):
        self._maybe_auto_start_server()

    def _maybe_auto_start_server(self):
        if (
            self.auto_start_var.get()
            and State.logged_in_user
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
            state="normal" if State.logged_in_user else "disabled")
        self.paste_cookie_btn.config(state="normal")
        self.browser_login_btn.config(
            state=(
                "disabled"
                if self.browser_login_thread and self.browser_login_thread.is_alive()
                else "normal"))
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
            state="normal" if State.logged_in_user else "disabled")
        self.paste_cookie_btn.config(state="normal")
        self.browser_login_btn.config(
            state=(
                "disabled"
                if self.browser_login_thread and self.browser_login_thread.is_alive()
                else "normal"))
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
