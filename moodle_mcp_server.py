#!/usr/bin/env python3
"""
Moodle MCP Server
=================
A tiny MCP (Model Context Protocol) server that lets an AI agent list your
Moodle courses, browse the folders/files inside a course, and download files.

Setup flow:
1. Paste the Moodle session key (only the key, without "MoodleSession=") or
   complete Microsoft sign-in in a temporary browser window — the session
   cookie is imported automatically.
2. The server then fetches the QR code from /user/profile.php, decodes it and
   redeems it for a durable web-service token (wstoken).
3. With the wstoken all tools use Moodle's REST web services and the server
   goes live — no browser login, no re-login, no session cookie afterwards.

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
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
import zipfile
from datetime import datetime, time as datetime_time, timezone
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
    cookie = ""            # setup only: "MoodleSession=abc123", used once to fetch the profile QR
    wstoken = ""           # durable web-service token obtained via QR login; used by all tools
    userid = 0             # Moodle user id from core_webservice_get_site_info
    user_context_id = 0    # context id of the user context (holds the "My files" private area)
    server_host = ""       # bind host of the running MCP server ("127.0.0.1" or "0.0.0.0")
    server_port = 0        # port of the running MCP server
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


def _extract_logged_in_user(page_html: str) -> str:
    """Best-effort extraction of the logged-in user's name from a Moodle page.

    Covers the Moodle 3.x text ('You are logged in as …' / 'Angemeldet als …'),
    the navbar name span (classic theme / boost with name enabled), the avatar
    alt text and embedded JSON ('"fullname":"…"') used by Moodle 4.x/5.x boost,
    which shows only the avatar in the navbar. Returns '?' when not found.
    """
    html_patterns = (
        r'<span[^>]*class="[^"]*\busertext\b[^"]*"[^>]*>\s*([^<]+?)\s*</span>',
        r'<img[^>]*class="[^"]*\buserpicture\b[^"]*"[^>]*alt="Picture of ([^"]+)"',
        r'"fullname"\s*:\s*"([^"]+)"',
    )
    for pattern in html_patterns:
        match = re.search(pattern, page_html or "", flags=re.IGNORECASE)
        if match:
            who = _html.unescape(match.group(1)).strip(" \t\r\n.;")
            if who:
                return who
    text = BeautifulSoup(page_html or "", "html.parser").get_text(" ", strip=True)
    text_patterns = (
        r"(?:You are logged in as|Logged in as)\s+(.+?)(?:\s+\(|\s+(?:Log out|Logout)\b|$)",
        r"Sie sind angemeldet als\s+(.+?)(?:\s+\(|\s+Abmelden\b|$)",
        r"Angemeldet als\s+(.+?)(?:\s+\(|\s+Abmelden\b|$)",
    )
    for pattern in text_patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            who = re.sub(r"\s+\(.*$", "", match.group(1)).strip(" \t\r\n.;")
            if who:
                return who
    return "?"


def _extract_profile_name(page_html: str) -> str:
    """Extract the own full name from a /user/profile.php page (page heading)."""
    soup = BeautifulSoup(page_html or "", "html.parser")
    heading = soup.find("h1")
    if heading is not None:
        who = _html.unescape(heading.get_text(" ", strip=True)).strip(" \t\r\n.;")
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
    """Support only the raw session key (without 'MoodleSession=').

    A pasted 'MoodleSession=…' prefix is stripped, so the cookie header never
    ends up as 'MoodleSession=MoodleSession=…'. Returns a proper 'Name=value'
    cookie pair, or '' for empty input."""
    raw = raw.strip()
    raw = re.sub(r"^(?:MoodleSession\s*=)+", "", raw, flags=re.IGNORECASE).strip()
    if not raw:
        return ""
    return f"MoodleSession={raw}"


def _headers() -> dict:
    return {"Cookie": State.cookie, "User-Agent": "Mozilla/5.0 (moodle-mcp-server)"}


def _session():
    import requests
    s = requests.Session()
    s.headers.update(_headers())
    return s


def _is_login_url(url: str) -> bool:
    """True for URLs that mean 'not authenticated' (Moodle login page or SSO auth)."""
    return "login/index.php" in url or "/auth/" in url


def _has_login_form(html_text: str) -> bool:
    """True when the page itself is a Moodle login form.

    Logged-in pages contain a *logout* link to login/index.php, so only a
    <form action="...login/index.php"> counts as an actual login page.
    """
    return re.search(r"<form[^>]+action=\"[^\"]*login/index\.php",
                     html_text or "", re.I) is not None


_NOT_AUTHENTICATED_MSG = (
    "Not authenticated. The Moodle session key is missing or has expired — "
    "paste a fresh key (only the value, without 'MoodleSession=') into the UI; "
    "the wstoken is then created automatically."
)


def _assert_authenticated(response, check_body: bool = True) -> None:
    """Raise a helpful error when the response is a login page, not real content.

    Checks the status code, the final URL, every redirect hop (with external
    SSO 'login/index.php' can appear only in the redirect history) and
    optionally the body for a login form.
    """
    if (response.status_code == 401 or _is_login_url(response.url)
            or any(_is_login_url(hop.url) for hop in getattr(response, "history", ()))):
        raise RuntimeError(_NOT_AUTHENTICATED_MSG)
    if check_body:
        try:
            if _has_login_form(response.text):
                raise RuntimeError(_NOT_AUTHENTICATED_MSG)
        except RuntimeError:
            raise
        except Exception:
            pass


def _get(url: str, **kw):
    """GET with the session cookie; raises a helpful error if not logged in."""
    import requests
    r = _session().get(url, **kw)
    _assert_authenticated(r)
    return r


def _strip_tags(s: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _same_origin_url(url: str) -> str:
    """Resolve a Moodle URL and reject URLs that could receive the session cookie."""
    resolved = urljoin(f"{State.base_url}/", url)
    expected = urlparse(State.base_url)
    actual = urlparse(resolved)
    if actual.scheme != "https" or actual.netloc.lower() != expected.netloc.lower():
        raise ValueError("Only HTTPS URLs on the configured Moodle site are allowed.")
    return resolved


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


# Below this many non-whitespace characters a PDF is treated as scanned/image-only.
_PDF_MIN_TEXT_CHARS = 20


def _pdf_text_pypdf(content: bytes) -> str:
    """Extract the embedded text layer of a PDF with pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError(
            "PDF text extraction requires pypdf. Install it with: pip install pypdf"
        ) from exc
    reader = PdfReader(BytesIO(content))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _pdf_ocr_text(content: bytes) -> str:
    """OCR a scanned PDF (pages without a usable text layer).

    Rasterizes each page with PyMuPDF (pymupdf — pure wheel, preferred) or
    pdf2image (needs poppler), then OCRs the page images with pytesseract
    (needs the Tesseract engine installed on the system).
    """
    try:
        import pytesseract
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(
            "This PDF has no text layer (scanned images). OCR needs Pillow and "
            "pytesseract plus the Tesseract engine, and a PDF rasterizer: "
            "pip install pymupdf Pillow pytesseract"
        ) from exc
    try:
        import pymupdf
    except ImportError:
        pymupdf = None
    try:
        if pymupdf is not None:
            pages_text = []
            with pymupdf.open(stream=content, filetype="pdf") as doc:
                for page in doc:
                    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                    image = Image.open(BytesIO(pixmap.tobytes("png")))
                    pages_text.append(pytesseract.image_to_string(image))
            return "\n".join(pages_text)
        try:
            from pdf2image import convert_from_bytes
        except ImportError as exc:
            raise RuntimeError(
                "This PDF has no text layer (scanned images). Rasterizing its pages "
                "needs pymupdf (pip install pymupdf) or pdf2image plus poppler."
            ) from exc
        images = convert_from_bytes(content, dpi=200)
        return "\n".join(pytesseract.image_to_string(image) for image in images)
    except Exception as exc:
        if "tesseractnotfound" in type(exc).__name__.lower() or "tesseract" in str(exc).lower():
            raise RuntimeError(
                "This PDF has no text layer (scanned images) and the Tesseract OCR "
                "engine was not found. Install Tesseract OCR (e.g. the 'Tesseract OCR' "
                "UB Mannheim installer on Windows) and make sure tesseract.exe is on "
                "PATH, or provide a PDF with a real text layer."
            ) from exc
        raise


def extract_file_text(content: bytes, filename: str) -> str:
    """Extract text from common document formats without writing the file to disk."""
    extension = os.path.splitext(filename.lower())[1]
    if extension in {".txt", ".md", ".csv", ".json", ".xml", ".log"}:
        return content.decode("utf-8-sig", errors="replace")
    if extension in {".html", ".htm"}:
        return _html_text(content.decode("utf-8", errors="replace"))
    if extension == ".pdf":
        text = _pdf_text_pypdf(content)
        if len(text.strip()) < _PDF_MIN_TEXT_CHARS:
            # Scanned/image-only PDF: pypdf finds no text, fall back to OCR.
            _LOGGER.info(
                "PDF %r has no text layer (%d chars); falling back to OCR.",
                filename, len(text.strip()))
            ocr_text = _pdf_ocr_text(content)
            if len(ocr_text.strip()) > len(text.strip()):
                text = ocr_text
        return text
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


_CALENDAR_ISO_WITH_OFFSET = re.compile(
    r"^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$")
_CALENDAR_MAX_EVENTS = 50

_SEARCH_MAX_RESULTS = 200
_SEARCH_MAX_COURSES = 50

_MY_FILES_MAX_UPLOAD_BYTES = 50_000_000
_MY_FILES_MAX_LIST_ENTRIES = 1000
_MY_FILES_MAX_LIST_DEPTH = 12

_ICAL_MAX_IMPORT_BYTES = 5_000_000
_ICAL_MAX_EVENTS = 2000
_ICAL_IMPORT_BATCH = 50

# Last calendar export served by this MCP server at GET /calendar.ics
_CALENDAR_ICS_CACHE = {"ics": "", "generated_at": 0.0, "events": 0,
                       "start_ts": None, "end_ts": None}
_CALENDAR_ICS_MIN_AGE = 60.0  # seconds between regenerations when polled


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
            "Fetching the profile-page QR code needs the Moodle session key first.",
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
            "No web-service token is set. Enter the Moodle session key in the server "
            "window; the wstoken is created automatically via the profile QR code.",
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
                "Web services are disabled on this Moodle site; enable web services "
                "(and the mobile web service) for this user or site.",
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
                "changed). Enter the Moodle session key in the server window again "
                "to create a new token via the profile QR code.",
            )
        if "webservice" in code.lower() or "enablews" in code.lower():
            raise MoodleError(
                wsfunction, "webservices_disabled",
                "Web services are disabled on this Moodle site; enable web services "
                "(and the mobile web service) for this user or site.",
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
            "summary_html": str(section.get("summary") or ""),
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
            "summary_html": section.get("summary_html") or "",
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
    if contents:
        entry["fileurl"] = str(contents[0]["fileurl"])
        if not entry["url"]:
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
    """Files of a folder activity via mod_folder_get_folders_by_courses (wstoken only)."""
    courses = _ws_user_courses()
    params = {f"courseids[{index}]": course["id"] for index, course in enumerate(courses)}
    folders = moodle_ws("mod_folder_get_folders_by_courses", **params)
    if not isinstance(folders, list):
        raise MoodleError(
            "mod_folder_get_folders_by_courses", "invalid_response",
            "Moodle returned unexpected folder data.",
        )
    for folder in folders:
        if not isinstance(folder, dict):
            continue
        if str(folder.get("coursemoduleid") or folder.get("id")) != str(module_id):
            continue
        files = []
        for item in folder.get("contents") or []:
            if not isinstance(item, dict) or item.get("type") == "folder":
                continue
            file_url = item.get("fileurl")
            if not file_url:
                continue
            file_url = str(file_url)
            files.append({
                "name": str(item.get("filename")
                            or os.path.basename(urlparse(file_url).path)),
                "url": file_url,
                "is_file": True,
            })
        return files
    raise MoodleError(
        "mod_folder_get_folders_by_courses", "not_found",
        "No folder activity with this module id was found in your courses.",
    )


def _ws_resolve_file_url(url: str = "", module_id: int | None = None) -> str:
    """Resolve a course-module id, a module link or a pluginfile URL to a direct
    pluginfile.php URL. Prefer module_id (the course_module_id from the listing
    tools) over a URL."""
    if module_id is not None:
        module_id = _positive_integer(module_id, "module_id")
        _course_id, module = _ws_module_by_cmid(module_id)
        if module is None:
            raise ValueError(
                f"No course module with id {module_id} was found in your courses — "
                "pass the numeric 'course_module_id' from list_section_files / "
                "list_course_contents, not a URL.")
        for item in module.get("contents") or []:
            if isinstance(item, dict) and item.get("fileurl"):
                return _same_origin_url(str(item["fileurl"]))
        raise ValueError(
            "This module has no downloadable file (for folder modules, list the "
            "files with list_folder_files and pass one of their urls).")
    if not url or not str(url).strip():
        raise ValueError(
            "Pass either 'module_id' (the numeric course_module_id from the listing "
            "tools) or 'url' (a file url from list_folder_files).")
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


def _ws_download_bytes(url: str = "", module_id: int | None = None,
                       max_bytes: int = 25_000_000):
    """Download a Moodle file via its file URL (or course-module id) plus the
    wstoken (no cookie)."""
    import requests

    if not State.wstoken:
        raise RuntimeError(
            "No web-service token is set. Enter the Moodle session key in the "
            "server window; the wstoken is created automatically via the profile QR code."
        )
    file_url = _ws_add_token(_ws_resolve_file_url(url, module_id=module_id))
    try:
        response = requests.get(file_url, stream=True, timeout=60)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError("Could not connect to Moodle.") from exc
    if response.status_code in (401, 403):
        response.close()
        raise RuntimeError(
            "Not authenticated. The wstoken is missing or was revoked — enter the "
            "Moodle session key in the server window again to create a new token."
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
    files = []
    for item in assignment.get("introattachments") or []:
        if isinstance(item, dict) and item.get("fileurl"):
            file_url = str(item["fileurl"])
            files.append({
                "name": str(item.get("filename")
                            or os.path.basename(urlparse(file_url).path)),
                "url": file_url,
                "role": "assignment_material",
            })
    details["files"] = files + _ws_submission_files(assignment_id)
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


# ---------------------------------------------------------------------------
# Search across the enrolled courses (issue #6) — REST (wstoken) only
# ---------------------------------------------------------------------------

def _search_snippet(text: str, needle: str, width: int = 90) -> str:
    """Short context snippet around the first case-insensitive match."""
    index = text.casefold().find(needle)
    if index < 0:
        return " ".join(text.split())[:width]
    start = max(0, index - width // 3)
    end = min(len(text), index + len(needle) + width)
    snippet = " ".join(text[start:end].split())
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."
    return snippet


def _ws_search(query: str, course_id: int | None, max_results: int) -> dict:
    """Full-text search over the enrolled courses (wstoken only): course names,
    section titles/summaries, and activity names, descriptions and file names."""
    needle = query.casefold()
    courses = _ws_user_courses()
    if course_id is not None:
        courses = [course for course in courses if course["id"] == course_id]
        if not courses:
            raise RuntimeError(
                f"Course {course_id} is not among your enrolled courses (see list_courses).")
    scanned = courses[:_SEARCH_MAX_COURSES]
    results = []
    for course in scanned:
        if needle in course["name"].casefold():
            results.append({
                "course_id": course["id"],
                "course_name": course["name"],
                "section_id": None,
                "section_title": None,
                "module_id": None,
                "module_name": None,
                "modtype": None,
                "match": "course_name",
                "snippet": _search_snippet(course["name"], needle),
            })
        for section in _ws_course_sections(course["id"]):
            base = {
                "course_id": course["id"],
                "course_name": course["name"],
                "section_id": section["id"],
                "section_title": section["title"],
            }
            if needle in section["title"].casefold():
                results.append({**base, "module_id": None, "module_name": None,
                                "modtype": None, "match": "section_title",
                                "snippet": _search_snippet(section["title"], needle)})
            summary = _html_text(section.get("summary_html") or "")
            if needle in summary.casefold():
                results.append({**base, "module_id": None, "module_name": None,
                                "modtype": None, "match": "section_summary",
                                "snippet": _search_snippet(summary, needle)})
            for module in section["modules"]:
                if not isinstance(module, dict):
                    continue
                mod_name = str(module.get("name") or "")
                fields = [("activity_name", mod_name)]
                description = module.get("description")
                if isinstance(description, str) and description.strip():
                    fields.append(("activity_description", _html_text(description)))
                for item in module.get("contents") or []:
                    if isinstance(item, dict) and item.get("filename"):
                        fields.append(("file_name", str(item["filename"])))
                for match_field, text in fields:
                    if text and needle in text.casefold():
                        results.append({
                            **base,
                            "module_id": module.get("id"),
                            "module_name": mod_name,
                            "modtype": str(module.get("modname") or ""),
                            "match": match_field,
                            "snippet": _search_snippet(text, needle),
                        })
                        break
            if len(results) >= max_results:
                break
        if len(results) >= max_results:
            break
    total = len(results)
    return {
        "query": query,
        "course_scope": course_id if course_id is not None else "all enrolled courses",
        "scanned_courses": len(scanned),
        "match_count": total,
        "returned_count": min(total, max_results),
        "truncated": total > max_results,
        "results": results[:max_results],
    }


# ---------------------------------------------------------------------------
# "My files" (the user's private files area) — REST (wstoken) only (issue #12)
# ---------------------------------------------------------------------------

def _human_bytes(size) -> str:
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "unknown"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _normalize_my_files_path(path, parameter: str = "path") -> str:
    """Normalize a directory path inside the private files area to Moodle's
    '/dir/sub/' filepath form; rejects anything escaping the area."""
    if not isinstance(path, str) or not path.strip():
        raise ToolValidationError(
            parameter, "Must be a folder path inside My files, e.g. '/' or '/Documents/'.")
    if "\\" in path or "\x00" in path:
        raise ToolValidationError(parameter, "Use '/' as the path separator.")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ToolValidationError(
            parameter, "Paths must stay inside My files ('..' is not allowed).")
    return "/" + "/".join(parts) + ("/" if parts else "")


def _split_my_files_file_path(path) -> tuple[str, str]:
    """Split a file path inside My files into (directory '/dir/', filename)."""
    normalized = _normalize_my_files_path(path, "path").rstrip("/")
    if normalized == "":
        raise ToolValidationError(
            "path", "Pass the full file path, e.g. '/Documents/notes.txt'.")
    dir_path, _, filename = normalized.rpartition("/")
    return (dir_path or "") + "/", filename


def _ws_user_context_id() -> int:
    """Context id of the current user's context (it holds the private files area).

    Resolved once and cached in State.user_context_id: from the site info when
    the Moodle version exposes 'usercontextid', from the private-files info
    response when it carries a context id, and as a last resort from the upload
    endpoint response (the draft area lives in the same user context); the
    probe draft file is deleted again right away."""
    if State.user_context_id:
        return State.user_context_id
    info = ws_site_info()
    ctx = info.get("usercontextid")
    if isinstance(ctx, int) and ctx > 0:
        State.user_context_id = ctx
        return ctx
    try:
        pf_info = moodle_ws("core_user_get_private_files_info", userid=State.userid or 0)
        if isinstance(pf_info, dict):
            ctx = pf_info.get("contextid") or pf_info.get("areaid")
            if isinstance(ctx, int) and ctx > 0:
                State.user_context_id = ctx
                return ctx
    except MoodleError:
        pass
    import requests
    try:
        response = requests.post(
            f"{State.base_url}/webservice/upload.php",
            params={"token": State.wstoken},
            files={"file_1": ("mcp-context-probe.txt", b"probe", "text/plain")},
            timeout=60,
        )
    except requests.exceptions.RequestException as exc:
        raise MoodleError(
            "core_files_upload", "connection_error", "Could not connect to Moodle."
        ) from exc
    if response.status_code != 200:
        raise MoodleError(
            "core_files_upload", f"http_{response.status_code}",
            "Moodle's upload endpoint rejected the request.")
    try:
        uploaded = response.json()
    except ValueError as exc:
        raise MoodleError(
            "core_files_upload", "invalid_response",
            "Moodle returned an unexpected upload response.") from exc
    entry = (uploaded[0] if isinstance(uploaded, list) and uploaded
             and isinstance(uploaded[0], dict) else {})
    ctx = entry.get("contextid")
    if isinstance(ctx, int) and ctx > 0:
        State.user_context_id = ctx
    draft_id = entry.get("itemid")
    if isinstance(draft_id, int) and draft_id > 0:
        try:
            moodle_ws("core_files_delete_draft_files",
                      itemid=draft_id, **{"filepaths[0]": "/"})
        except MoodleError:
            pass  # leftover draft files are purged automatically by Moodle
    if State.user_context_id:
        return State.user_context_id
    raise MoodleError(
        "core_files_get_files", "no_user_context",
        "Could not determine the user context id needed to read My files.")


def _ws_private_file_entries(dir_path: str) -> list[dict]:
    """One directory of the private files area via core_files_get_files."""
    context_id = _ws_user_context_id()
    result = moodle_ws(
        "core_files_get_files",
        contextid=context_id,
        component="user",
        filearea="private",
        itemid=0,
        filepath=dir_path,
        filename="",
    )
    # Current Moodle wraps the listing in {"files": [...]}; older versions
    # returned a bare array — accept both.
    if isinstance(result, dict) and isinstance(result.get("files"), list):
        items = result["files"]
    elif isinstance(result, list):
        items = result
    else:
        shape = (f"keys={sorted(str(k) for k in result.keys())}"
                 if isinstance(result, dict) else f"type={type(result).__name__}")
        raise MoodleError(
            "core_files_get_files", "invalid_response",
            f"Moodle returned an unexpected file list ({shape}).")
    entries = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("filename") or "")
        if not name:
            continue
        is_dir = bool(item.get("isdir"))
        file_url = item.get("fileurl")
        timemodified = item.get("timemodified")
        entries.append({
            "name": name,
            "path": str(item.get("filepath") or dir_path) + name,
            "is_dir": is_dir,
            "size_bytes": 0 if is_dir else int(item.get("filesize") or 0),
            "modified": (_iso_from_timestamp(timemodified)
                         if timemodified is not None else None),
            "mimetype": item.get("mimetype") or None,
            "url": (_ws_add_token(str(file_url))
                    if file_url and not is_dir else None),
        })
    return entries


def _ws_private_files_listing(path: str, recursive: bool) -> dict:
    """List the private files area, optionally walking sub-directories."""
    entries: list[dict] = []
    truncated = False
    queue = [(path, 0)]
    while queue and len(entries) < _MY_FILES_MAX_LIST_ENTRIES:
        current, depth = queue.pop(0)
        for entry in _ws_private_file_entries(current):
            entries.append(entry)
            if (recursive and entry["is_dir"] and depth < _MY_FILES_MAX_LIST_DEPTH
                    and len(entries) < _MY_FILES_MAX_LIST_ENTRIES):
                queue.append((entry["path"] + "/", depth + 1))
        if len(entries) >= _MY_FILES_MAX_LIST_ENTRIES:
            truncated = True
    return {"entries": entries, "truncated": truncated}


def _ws_prefs_mapping() -> dict[str, object]:
    """User preferences as a name→value mapping (best effort — the exact call
    shape of core_user_get_user_preferences differs between Moodle versions)."""
    mapping: dict[str, object] = {}
    for kwargs in ({"userid": State.userid or 0}, {}):
        try:
            prefs = moodle_ws("core_user_get_user_preferences", **kwargs)
        except MoodleError:
            continue
        candidates: list = []
        if isinstance(prefs, dict):
            inner = prefs.get("preferences")
            if isinstance(inner, list):
                candidates = inner
            elif not isinstance(inner, (list, dict)):
                candidates = list(prefs.items())
        elif isinstance(prefs, list):
            candidates = prefs
        for item in candidates:
            if isinstance(item, dict) and item.get("name") is not None:
                mapping[str(item["name"])] = item.get("value")
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                mapping[str(item[0])] = item[1]
        if mapping:
            break
    return mapping


def _ws_my_files_storage() -> dict:
    """File/folder counts and used bytes (plus quota when exposed) of My files."""
    if not State.userid:
        ws_site_info()
    info = moodle_ws("core_user_get_private_files_info", userid=State.userid)
    if not isinstance(info, dict):
        raise MoodleError(
            "core_user_get_private_files_info", "invalid_response",
            "Moodle returned unexpected storage info.")
    used = info.get("filesize")
    result = {
        "area": "private (My files)",
        "file_count": info.get("filecount"),
        "folder_count": info.get("foldercount"),
        "used_bytes": used if isinstance(used, int) else None,
        "used_human": _human_bytes(used) if isinstance(used, (int, float)) else None,
    }
    for key in ("filesizewithoutreferences", "areamaxbytes"):
        if isinstance(info.get(key), (int, float)):
            result[key] = info[key]
    quota = _ws_prefs_mapping().get("userquota")
    if quota is not None:
        try:
            quota_bytes = int(str(quota))
            result["quota_bytes"] = quota_bytes
            result["quota_human"] = _human_bytes(quota_bytes)
            if isinstance(used, int) and quota_bytes > 0:
                result["used_percent"] = round(used * 100 / quota_bytes, 1)
        except (TypeError, ValueError):
            pass
    return result


def _ws_upload_my_file(local_path: str, dir_path: str, filename: str,
                       file_size: int) -> dict:
    """Upload a local file into the private files area (wstoken only).

    Moodle no longer accepts direct uploads into the private area via
    core_files_upload, so the file goes to the user's draft area through
    /webservice/upload.php and is then moved into the private area with
    core_user_add_user_private_files (which also enforces the user quota)."""
    import requests
    with open(local_path, "rb") as file_handle:
        response = requests.post(
            f"{State.base_url}/webservice/upload.php",
            params={"token": State.wstoken, "filepath": dir_path},
            files={"file_1": (filename, file_handle)},
            timeout=120,
        )
    if response.status_code >= 400:
        raise RuntimeError(
            f"Moodle's web-service upload endpoint returned HTTP {response.status_code}.")
    try:
        uploaded = response.json()
    except ValueError as exc:
        raise RuntimeError("Moodle returned an unexpected upload response.") from exc
    if isinstance(uploaded, dict) and uploaded.get("error"):
        raise RuntimeError(str(uploaded["error"]))
    if not isinstance(uploaded, list) or not uploaded:
        raise RuntimeError("Moodle returned an unexpected upload response.")
    entry = uploaded[0]
    if not isinstance(entry, dict):
        raise RuntimeError("Moodle returned an unexpected upload response.")
    ctx = entry.get("contextid")
    if isinstance(ctx, int) and ctx > 0:
        State.user_context_id = ctx
    draft_id = entry.get("itemid")
    if not isinstance(draft_id, int) or draft_id <= 0:
        raise RuntimeError("Moodle returned an invalid upload item id.")
    warnings = moodle_ws("core_user_add_user_private_files", draftid=draft_id)
    if warnings:
        raise RuntimeError(
            "Moodle uploaded the file but could not move it into My files: "
            + json.dumps(warnings, ensure_ascii=False))
    try:
        moodle_ws("core_files_delete_draft_files",
                  itemid=draft_id, **{"filepaths[0]": dir_path})
    except MoodleError:
        pass  # draft areas are purged automatically; a leftover draft is harmless
    return {"path": dir_path + filename, "bytes": file_size, "draft_itemid": draft_id}


def _ws_remove_my_file(path: str) -> dict:
    """Remove a file from the private files area (wstoken only)."""
    dir_path, filename = _split_my_files_file_path(path)
    context_id = _ws_user_context_id()
    entries = _ws_private_file_entries(dir_path)
    matches = [entry for entry in entries if entry["name"] == filename]
    if not matches:
        raise MoodleError(
            "core_files_get_files", "not_found",
            f"No entry named '{filename}' was found in '{dir_path}' of My files.")
    entry = matches[0]
    try:
        moodle_ws(
            "core_files_delete_files",
            contextid=context_id,
            component="user",
            filearea="private",
            itemid=0,
            filepath=dir_path,
            filename=filename,
        )
    except MoodleError as exc:
        raise MoodleError(
            "core_files_delete_files", "unsupported",
            "This Moodle does not delete private ('My files') files through web "
            "services — core only exposes deletion of draft file areas "
            "(core_files_delete_draft_files). Remove the file in the Moodle web UI "
            "under 'My files', or replace it with upload_my_file.",
        ) from exc
    return {"removed": True, "path": entry["path"], "is_dir": entry["is_dir"]}


# ---------------------------------------------------------------------------
# iCalendar (RFC 5545) helpers for calendar URL import/export (issue #9)
# ---------------------------------------------------------------------------

def _ical_unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


def _ical_split_property(line: str) -> tuple[str, dict, str]:
    """Split 'NAME;PARAM=VALUE;...:value' (the first ':' outside quotes wins)."""
    in_quotes = False
    split_at = -1
    for index, char in enumerate(line):
        if char == '"':
            in_quotes = not in_quotes
        elif char == ":" and not in_quotes:
            split_at = index
            break
    if split_at < 0:
        head, value = line, ""
    else:
        head, value = line[:split_at], line[split_at + 1:]
    parts = head.split(";")
    params = {}
    for part in parts[1:]:
        if "=" in part:
            key, val = part.split("=", 1)
            params[key.strip().upper()] = val.strip().strip('"')
    return parts[0].strip().upper(), params, value


def _ical_unescape(value: str) -> str:
    return re.sub(
        r"\\(.)",
        lambda m: {"n": "\n", "N": "\n", ",": ",", ";": ";", "\\": "\\"}.get(
            m.group(1), m.group(1)),
        value,
    )


def _ical_parse_dt(value: str, params: dict) -> datetime | None:
    """Parse an iCal DATE / DATE-TIME value ('Z' = UTC, TZID via zoneinfo,
    floating times are interpreted as local time)."""
    value = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
        try:
            day = datetime.strptime(value[:8], "%Y%m%d").date()
        except ValueError:
            return None
        return datetime.combine(day, datetime_time.min).astimezone()
    match = re.fullmatch(r"(\d{8})T(\d{6})(Z?)", value)
    if not match:
        return None
    try:
        naive = datetime.strptime(match.group(1) + "T" + match.group(2),
                                   "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    if match.group(3) == "Z":
        return naive.replace(tzinfo=timezone.utc)
    tzid = params.get("TZID")
    if tzid:
        try:
            from zoneinfo import ZoneInfo
            return naive.replace(tzinfo=ZoneInfo(tzid))
        except Exception:
            pass
    return naive.astimezone()


def _ical_parse_duration(value: str) -> int:
    """Parse an RFC 5545 DURATION value (e.g. 'PT1H30M') into seconds."""
    match = re.fullmatch(
        r"([+-]?)P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?",
        value.strip().upper())
    if not match:
        return 0
    sign = -1 if match.group(1) == "-" else 1
    weeks, days, hours, minutes, seconds = (
        int(group) if group else 0 for group in match.groups()[1:])
    return sign * ((weeks * 7 + days) * 86400 + hours * 3600
                   + minutes * 60 + seconds)


def _parse_ical_events(text: str) -> list[dict]:
    """Parse the VEVENT blocks of an iCalendar text into plain dicts."""
    raw_events: list[dict] = []
    current = None
    for line in _ical_unfold(text):
        if not line.strip():
            continue
        name, params, value = _ical_split_property(line)
        upper_value = value.strip().upper()
        if name == "BEGIN" and upper_value == "VEVENT":
            current = {}
        elif name == "END" and upper_value == "VEVENT":
            if current is not None:
                raw_events.append(current)
            current = None
        elif current is not None:
            current[name] = (params, value)
    parsed = []
    for event in raw_events:
        if "DTSTART" not in event:
            continue
        start_params, start_value = event["DTSTART"]
        start = _ical_parse_dt(start_value, start_params)
        if start is None:
            continue
        duration = 0
        if "DTEND" in event:
            end_params, end_value = event["DTEND"]
            end = _ical_parse_dt(end_value, end_params)
            if end is not None:
                duration = max(0, int((end - start).total_seconds()))
        elif "DURATION" in event:
            duration = max(0, _ical_parse_duration(event["DURATION"][1]))
        if (event.get("STATUS", ({}, ""))[1] or "").strip().upper() == "CANCELLED":
            continue
        summary = _ical_unescape(event["SUMMARY"][1]) if "SUMMARY" in event else ""
        description = (_ical_unescape(event["DESCRIPTION"][1])
                       if "DESCRIPTION" in event else "")
        location = _ical_unescape(event["LOCATION"][1]) if "LOCATION" in event else ""
        parsed.append({
            "uid": (event["UID"][1] if "UID" in event else "").strip(),
            "name": summary.strip() or "Imported event",
            "description": description.strip(),
            "location": location.strip(),
            "timestart": start,
            "duration_seconds": duration,
        })
    return parsed


def _ical_escape(value: str) -> str:
    return (value.replace("\\", "\\\\").replace("\r", "").replace("\n", "\\n")
            .replace(",", "\\,").replace(";", "\\;"))


def _ical_format_dt(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _ical_fold(line: str) -> list[str]:
    """Fold a content line at 75 octets without splitting multibyte chars."""
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return [line]
    out = []
    first = True
    while encoded:
        limit = 75 if first else 74
        chunk = encoded[:limit]
        while chunk and (chunk[-1] & 0xC0) == 0x80:
            chunk = chunk[:-1]
        out.append(("" if first else " ") + chunk.decode("utf-8"))
        encoded = encoded[len(chunk):]
        first = False
    return out


def _build_ical(events: list[dict]) -> str:
    """Build a standards-compliant VCALENDAR text from raw Moodle events."""
    host = urlparse(State.base_url).netloc
    stamp = _ical_format_dt(datetime.now(timezone.utc))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MoodleMCP//Moodle MCP//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    for event in events:
        try:
            start_ts = int(event.get("timestart"))
        except (TypeError, ValueError):
            continue
        try:
            duration = int(event.get("duration", event.get("timeduration", 0)))
        except (TypeError, ValueError):
            duration = 0
        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:{event.get('id')}@{host}")
        lines.append(f"DTSTAMP:{stamp}")
        lines.append(f"DTSTART:{_ical_format_dt(datetime.fromtimestamp(start_ts, timezone.utc))}")
        if duration > 0:
            end = datetime.fromtimestamp(start_ts + duration, timezone.utc)
            lines.append(f"DTEND:{_ical_format_dt(end)}")
        lines.append(f"SUMMARY:{_ical_escape(str(event.get('name') or ''))}")
        description = _ical_escape(_html_text(str(event.get("description") or "")))
        if description:
            lines.append(f"DESCRIPTION:{description}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    folded: list[str] = []
    for line in lines:
        folded.extend(_ical_fold(line))
    return "\r\n".join(folded) + "\r\n"


def _ws_import_calendar_events(parsed: list[dict], course_id: int | None) -> dict:
    """Create parsed iCal events in Moodle, skipping ones that already exist."""
    if parsed:
        min_ts = min(int(event["timestart"].timestamp()) for event in parsed) - 86400
        max_ts = max(int(event["timestart"].timestamp()) for event in parsed) + 86400
        existing = _ws_calendar_events(min_ts, max_ts, course_id, None)
        existing_keys = {
            (str(event.get("name", "")).strip().casefold(),
             int(event.get("timestart", 0)))
            for event in existing
        }
    else:
        existing_keys = set()
    seen_uids: set[str] = set()
    to_create: list[dict] = []
    skipped_existing = 0
    for event in parsed:
        if event["uid"]:
            if event["uid"] in seen_uids:
                continue
            seen_uids.add(event["uid"])
        key = (event["name"].casefold(), int(event["timestart"].timestamp()))
        if key in existing_keys:
            skipped_existing += 1
            continue
        to_create.append(event)
    created_ids: list = []
    errors: list[dict] = []
    eventtype = "course" if course_id is not None else "user"
    for offset in range(0, len(to_create), _ICAL_IMPORT_BATCH):
        batch = to_create[offset:offset + _ICAL_IMPORT_BATCH]
        params: dict[str, str | int] = {}
        for index, event in enumerate(batch):
            description = event["description"]
            if event["location"]:
                description = ((description + "\n\n") if description else "") \
                    + "Location: " + event["location"]
            params[f"events[{index}][name]"] = event["name"][:255]
            params[f"events[{index}][description]"] = description
            params[f"events[{index}][eventtype]"] = eventtype
            params[f"events[{index}][timestart]"] = int(event["timestart"].timestamp())
            params[f"events[{index}][duration]"] = event["duration_seconds"]
            if course_id is not None:
                params[f"events[{index}][courseid]"] = course_id
        try:
            result = moodle_ws("core_calendar_create_calendar_events", **params)
        except MoodleError as exc:
            errors.append({"errorcode": exc.code, "message": exc.message})
            continue
        created = result.get("events") if isinstance(result, dict) else result
        if isinstance(created, list):
            for item in created:
                if isinstance(item, dict) and item.get("id") is not None:
                    created_ids.append(item["id"])
    return {
        "parsed": len(parsed),
        "imported": len(created_ids),
        "created_event_ids": created_ids,
        "skipped_existing": skipped_existing,
        "errors": errors,
    }


def _ws_calendar_authtoken() -> str | None:
    """The calendar export authtoken of the current user.

    Preferred source: core_calendar_get_calendar_export_token (the permanent
    calendar access token, same value the export page embeds in the URL).
    Fallbacks for older Moodle versions: the user preferences."""
    try:
        result = moodle_ws("core_calendar_get_calendar_export_token")
        if isinstance(result, dict):
            token = result.get("token")
            if isinstance(token, str) and token.strip():
                return token.strip()
    except MoodleError:
        pass
    for key, value in _ws_prefs_mapping().items():
        if "authtoken" in key.lower() and isinstance(value, str) and value.strip():
            return value.strip()
    # Some versions only allow reading a single preference by name.
    for name in ("calendar_authtoken", "core_calendar_authtoken",
                 "calendar_export_authtoken", "core_calendar_export_authtoken"):
        try:
            result = moodle_ws("core_user_get_user_preference",
                               name=name, userid=State.userid or 0)
        except MoodleError:
            continue
        if isinstance(result, dict):
            value = result.get("value")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _ws_calendar_export_url(preset_what: str, preset_time: str,
                            start_ts: int | None = None,
                            end_ts: int | None = None) -> dict:
    """Moodle's native iCal export (subscription) URL for the current user —
    the same URL the Moodle export page shows (userid + authtoken +
    preset_what + preset_time)."""
    if not State.userid:
        ws_site_info()
    authtoken = _ws_calendar_authtoken()
    if not authtoken:
        return {
            "export_url": None,
            "note": "This Moodle does not expose the calendar export token via "
                    "web services, so the native subscription URL cannot be built. "
                    "Use export_calendar_ics to download the calendar as an .ics file "
                    "instead (or copy the URL in the Moodle UI: Calendar → Export "
                    "calendar → Get URL).",
        }
    params: dict[str, object] = {
        "userid": State.userid,
        "authtoken": authtoken,
        "preset_what": preset_what,
        "preset_time": preset_time,
    }
    if preset_time == "custom":
        if start_ts is not None:
            params["timeperiodstart"] = start_ts
        if end_ts is not None:
            params["timeperiodend"] = end_ts
    url = f"{State.base_url}/calendar/export_execute.php?{urlencode(params)}"
    import requests
    verified = False
    try:
        with requests.get(url, timeout=30, stream=True) as response:
            verified = response.status_code == 200
            if verified:
                head = next(response.iter_content(chunk_size=2048), b"")
                verified = b"BEGIN:VCALENDAR" in head
    except Exception:
        verified = False  # verification is best-effort; the URL itself may still work
    return {
        "export_url": url,
        "verified": verified,
        "preset_what": preset_what,
        "preset_time": preset_time,
        "note": "Anyone with this URL can read your Moodle calendar events — "
                "share it only with trusted calendar apps.",
    }


def _calendar_ics_for_serving(min_age: float = _CALENDAR_ICS_MIN_AGE,
                              start_ts: int | None = None,
                              end_ts: int | None = None) -> tuple[str | None, str | None]:
    """The current calendar export as .ics text (cached briefly when polled).

    An explicit start_ts/end_ts range always regenerates. Returns (ics, None)
    on success or (None, error) — a stale cached copy is served when
    regeneration fails."""
    now = time.time()
    cached = _CALENDAR_ICS_CACHE["ics"]
    if (start_ts is None and end_ts is None and cached
            and now - _CALENDAR_ICS_CACHE["generated_at"] < min_age):
        return cached, None
    if start_ts is None or end_ts is None:
        today_ts = int(_local_midnight_today().timestamp())
        start_ts = today_ts - 90 * 86400
        end_ts = today_ts + 365 * 86400
    try:
        events = _ws_calendar_events(start_ts, end_ts, None, None)
        events.sort(key=lambda event: int(event.get("timestart", 0)))
        ics = _build_ical(events)
    except Exception as exc:  # noqa: BLE001
        if cached and start_ts is None and end_ts is None:
            return cached, None
        return None, str(exc)
    _CALENDAR_ICS_CACHE.update(ics=ics, generated_at=now, events=len(events),
                               start_ts=start_ts, end_ts=end_ts)
    return ics, None


def _serve_calendar_ics_url(start_ts: int | None = None,
                            end_ts: int | None = None) -> dict | None:
    """URL under which this MCP server serves the exported calendar (.ics).

    Used when the Moodle site does not expose its native export token via web
    services. Returns None when the server is not running or the export fails."""
    if not State.server_port:
        return None
    ics, error = _calendar_ics_for_serving(min_age=0, start_ts=start_ts, end_ts=end_ts)
    if error is not None or not ics:
        return None
    host = State.server_host or "127.0.0.1"
    if host in ("0.0.0.0", "::", ""):
        lan = _lan_ipv4_addresses()
        host = lan[0] if lan else "127.0.0.1"
    elif host == "localhost":
        host = "127.0.0.1"
    return {
        "export_url": f"http://{host}:{State.server_port}/calendar.ics",
        "served_by": "moodle-mcp-server",
        "events_exported": _CALENDAR_ICS_CACHE.get("events", 0),
        "range": {
            "start": (_iso_from_timestamp(_CALENDAR_ICS_CACHE["start_ts"])
                      if _CALENDAR_ICS_CACHE.get("start_ts") else None),
            "end": (_iso_from_timestamp(_CALENDAR_ICS_CACHE["end_ts"])
                    if _CALENDAR_ICS_CACHE.get("end_ts") else None),
        },
        "note": "Served by this MCP server at /calendar.ics (regenerated on request, at "
                "most once per minute). Anyone who can reach this URL can read the "
                "calendar events — on your LAN when network access is enabled in the UI.",
    }


class _CalendarIcsASGIWrapper:
    """ASGI wrapper serving the exported Moodle calendar as GET /calendar.ics.

    The MCP endpoint itself is unauthenticated on localhost, so this adds no new
    exposure class; with network access enabled (bind 0.0.0.0) every device on
    the LAN can read the calendar at this URL."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope.get("type") == "http" and scope.get("method") == "GET"
                and scope.get("path") == "/calendar.ics"):
            ics, error = _calendar_ics_for_serving()
            if error is not None:
                body = json.dumps({"error": error}).encode("utf-8")
                await send({"type": "http.response.start", "status": 503,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
            body = ics.encode("utf-8")
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/calendar; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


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


def _iso_from_timestamp(value) -> str:
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).astimezone().isoformat()
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise MoodleError(
            "core_calendar_get_calendar_events",
            "invalid_response",
            "Moodle returned an invalid event timestamp.",
        ) from exc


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
    """Validate an id argument: a positive integer (numeric strings are accepted).

    URL- or path-like values are rejected with a hint to pass the numeric id
    from the listing tools instead — tools take ids, not URLs."""
    if isinstance(value, bool):
        raise ToolValidationError(parameter, "Must be a positive integer id.")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or value <= 0:
        if isinstance(value, str) and re.search(r"[/:\\]", value):
            raise ToolValidationError(
                parameter,
                f"'{parameter}' must be the numeric id returned by the listing tools "
                f"(e.g. the 'id' from list_courses, or 'course_module_id' from "
                f"list_section_files) — not a URL or file path. "
                f"Received: {value[:100]!r}",
            )
        raise ToolValidationError(parameter, "Must be a positive integer id.")
    return value


def _register_calendar_tools(server) -> None:
    """Register the calendar tools (wstoken / REST only)."""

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
            if eventids is not None:
                for item in eventids:
                    _positive_integer(item, "eventids")

            events = _ws_calendar_events(start_ts, end_ts, courseid, eventids)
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
        and minute precision. Weekly repeats only (repeat.period_minutes = 7*24*60)."""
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
            if name is not None and not name.strip():
                raise ToolValidationError("name", "Must not be empty.")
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
        except Exception as exc:
            return _calendar_tool_error("update_calendar_event", exc)

    @server.tool()
    @_logged_tool("delete_calendar_event")
    def delete_calendar_event(eventid: int) -> dict:
        """Permanently delete an event. Confirm the deletion with the user before calling.
        Moodle checks your account's calendar permissions before deleting it."""
        try:
            _positive_integer(eventid, "eventid")
            moodle_ws(
                "core_calendar_delete_calendar_events",
                **{"events[0][eventid]": eventid, "events[0][repeat]": 0},
            )
            return {"deleted": True, "eventid": eventid}
        except Exception as exc:
            return _calendar_tool_error("delete_calendar_event", exc)

    @server.tool()
    @_logged_tool("import_calendar_from_url")
    def import_calendar_from_url(
        url: str,
        courseid: int | None = None,
        max_events: int = 500,
    ) -> dict:
        """Import calendar events from a remote iCalendar (.ics) URL into Moodle.

        The URL must be https:// and is fetched WITHOUT any Moodle credentials.
        Events become user events, or course events when courseid is given (use
        list_courses for course ids). Events that already exist (same name and
        start time) are skipped. Times must be ISO-8601 in the .ics file;
        recurring rules (RRULE) are not imported — only the first occurrence.
        Confirm the import with the user before calling."""
        try:
            if not isinstance(url, str) or not url.strip():
                raise ToolValidationError(
                    "url", "Must be an https:// URL of an .ics calendar file.")
            url = url.strip()
            parsed_url = urlparse(url)
            if parsed_url.scheme != "https" or not parsed_url.netloc:
                raise ToolValidationError("url", "Only https:// URLs are allowed.")
            if courseid is not None:
                courseid = _positive_integer(courseid, "courseid")
            if (isinstance(max_events, bool) or not isinstance(max_events, int)
                    or max_events < 1 or max_events > _ICAL_MAX_EVENTS):
                raise ToolValidationError(
                    "max_events", f"Must be an integer between 1 and {_ICAL_MAX_EVENTS}.")
            import requests
            try:
                response = requests.get(url, timeout=30, stream=True)
            except requests.exceptions.RequestException as exc:
                raise RuntimeError("Could not fetch the calendar URL.") from exc
            if response.status_code != 200:
                status = response.status_code
                response.close()
                raise RuntimeError(f"The calendar URL returned HTTP {status}.")
            content = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                content.extend(chunk)
                if len(content) > _ICAL_MAX_IMPORT_BYTES:
                    response.close()
                    raise ValueError(
                        f"The calendar file exceeds the {_ICAL_MAX_IMPORT_BYTES}-byte limit.")
            response.close()
            text = bytes(content).decode("utf-8", errors="replace")
            parsed_events = _parse_ical_events(text)
            total_parsed = len(parsed_events)
            if len(parsed_events) > max_events:
                parsed_events = parsed_events[:max_events]
            summary = _ws_import_calendar_events(parsed_events, courseid)
            return {
                "source": url,
                "parsed_events": total_parsed,
                "imported": summary["imported"],
                "created_event_ids": summary["created_event_ids"],
                "skipped_existing": summary["skipped_existing"],
                "errors": summary["errors"],
                "eventtype": "course" if courseid is not None else "user",
                "courseid": courseid,
            }
        except Exception as exc:
            return _calendar_tool_error("import_calendar_from_url", exc)

    @server.tool()
    @_logged_tool("export_calendar_ics")
    def export_calendar_ics(
        start: str | None = None,
        end: str | None = None,
        courseid: int | None = None,
        save_dir: str = "",
        filename: str = "",
        max_inline_chars: int = 50000,
    ) -> dict:
        """Export calendar events as an iCalendar (.ics) file (RFC 5545).

        Times must be ISO-8601 with an offset; omitted dates default to
        90 days back through 365 days ahead. Returns the .ics text (capped at
        max_inline_chars) and, when save_dir is given, also saves it to disk.
        The saved file can be imported into any calendar app."""
        try:
            today_ts = int(_local_midnight_today().timestamp())
            start_ts = (_calendar_timestamp(start, "start") if start is not None
                        else today_ts - 90 * 86400)
            end_ts = (_calendar_timestamp(end, "end") if end is not None
                      else today_ts + 365 * 86400)
            if end_ts <= start_ts:
                raise ToolValidationError("end", "Must be later than start.")
            if courseid is not None:
                courseid = _positive_integer(courseid, "courseid")
            if (isinstance(max_inline_chars, bool) or not isinstance(max_inline_chars, int)
                    or max_inline_chars < 0):
                raise ToolValidationError(
                    "max_inline_chars", "Must be a non-negative integer.")
            events = _ws_calendar_events(start_ts, end_ts, courseid, None)
            events.sort(key=lambda event: int(event.get("timestart", 0)))
            ics = _build_ical(events)
            _CALENDAR_ICS_CACHE.update(ics=ics, generated_at=time.time(),
                                       events=len(events))
            result: dict = {
                "events_exported": len(events),
                "ics_chars": len(ics),
                "truncated": len(ics) > max_inline_chars,
                "ics": ics[:max_inline_chars],
            }
            if save_dir:
                name = re.sub(r"[^A-Za-z0-9._-]", "_",
                              filename or "moodle-calendar.ics")
                os.makedirs(save_dir, exist_ok=True)
                path = os.path.abspath(os.path.join(save_dir, name))
                with open(path, "w", encoding="utf-8", newline="") as handle:
                    handle.write(ics)
                result["saved_to"] = path
            return result
        except Exception as exc:
            return _calendar_tool_error("export_calendar_ics", exc)

    @server.tool()
    @_logged_tool("get_calendar_export_url")
    def get_calendar_export_url(
        preset_what: Literal["all", "courses"] = "all",
        preset_time: Literal["thisweek", "thismonth", "monthnext", "recentupcoming",
                             "custom"] = "recentupcoming",
        start: str | None = None,
        end: str | None = None,
    ) -> dict:
        """Get Moodle's native iCal export URL for your calendar (subscription link) —
        the same URL the Moodle UI shows under Calendar → Export calendar → Get URL:
        /calendar/export_execute.php?userid=…&authtoken=…&preset_what=…&preset_time=…

        The export token is read via core_calendar_get_calendar_export_token. When the
        site does not expose it, this MCP server hosts the exported calendar itself at
        http://<host>:<port>/calendar.ics and that URL is returned instead
        (served_by="moodle-mcp-server"). Either URL works without a login for anyone
        who has it — share it only with trusted calendar apps.

        preset_what/preset_time select the range of the native URL ('custom' uses
        start/end). Passing start/end (ISO-8601 with offset) implies preset_time=
        'custom'; they also set the range of the server-hosted fallback (default:
        90 days back through 365 days ahead)."""
        try:
            if preset_what not in ("all", "courses"):
                raise ToolValidationError("preset_what", "Must be 'all' or 'courses'.")
            allowed_times = ("thisweek", "thismonth", "monthnext", "recentupcoming", "custom")
            if preset_time not in allowed_times:
                raise ToolValidationError(
                    "preset_time",
                    "Must be one of: " + ", ".join(allowed_times) + ".")
            start_ts = _calendar_timestamp(start, "start") if start is not None else None
            end_ts = _calendar_timestamp(end, "end") if end is not None else None
            if start is not None or end is not None:
                preset_time = "custom"
            if preset_time == "custom":
                today_ts = int(_local_midnight_today().timestamp())
                if start_ts is None:
                    start_ts = today_ts - 90 * 86400
                if end_ts is None:
                    end_ts = today_ts + 365 * 86400
                if end_ts <= start_ts:
                    raise ToolValidationError("end", "Must be later than start.")
            native = _ws_calendar_export_url(preset_what, preset_time,
                                             start_ts=start_ts, end_ts=end_ts)
            if native.get("export_url"):
                return native
            served = _serve_calendar_ics_url(start_ts=start_ts, end_ts=end_ts)
            if served is not None:
                return {
                    **served,
                    "native_export_url": None,
                    "note": "This Moodle does not expose the calendar export token via "
                            "web services, so the URL above is served by this MCP server "
                            "and hosts the current calendar export. " + served["note"],
                }
            return native
        except Exception as exc:
            return _calendar_tool_error("get_calendar_export_url", exc)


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
                    "3. Call download_file(module_id=..., save_dir=...) with the numeric "
                    "'course_module_id' from the results above to save a file to disk; "
                    "pass save_dir to choose where the file is stored (it is created if "
                    "it does not exist). Only for files listed by list_folder_files, pass "
                    "url=... with the file's 'url' instead.\n"
                    "4. Use read_file_text(module_id=...) (or url=... for folder files) "
                    "for supported text extraction, and "
                    "get_assignment_details(module_id=...) for assignment instructions, "
                    "visible submission status, files and rubric criteria.\n"
                    "All id arguments (course_id, section_id, module_id, eventid) must be "
                    "the numeric ids returned by the listing tools — never pass a URL or "
                    "a file path where an id is expected, and never invent URLs.\n"
                    "5. upload_assignment_file(module_id=..., file_path=...) saves a "
                    "file as a draft only; it never submits the assignment for grading. "
                    "Moodle still enforces the assignment's upload and submission "
                    "permissions.\n"
                    "6. Calendar tools use list_courses for course ids; Moodle enforces "
                    "the account's calendar permissions. Calendar date/time inputs must "
                    "be ISO-8601 with an explicit timezone offset. Confirm with the user "
                    "before deleting an event. import_calendar_from_url imports events "
                    "from a remote .ics URL, export_calendar_ics downloads the calendar "
                    "as an .ics file, and get_calendar_export_url returns Moodle's "
                    "native calendar subscription URL.\n"
                    "7. Use search(query=...) to find text across your courses, and "
                    "list_my_files / my_files_storage / upload_my_file / remove_my_file "
                    "to read and manage the 'My files' private area.\n"
                    "MCP tool access is kept in memory and can be viewed in the UI. "
                    "The access log does not include tokens, arguments, or Moodle content.\n"
                    "If a tool returns {'error': ...}, show that message to the user. "
                    "All tools authenticate with the web-service token (wstoken) over "
                    "Moodle's REST API; a 'missing_wstoken' or 'invalidtoken' error means "
                    "the token is missing or was revoked — enter the Moodle session key "
                    "in the server window again to create a new wstoken."
                ),
            )
            register_tools(server)
            starlette_app = server.streamable_http_app(stateless_http=True, json_response=True)
            State.server_host = self.host
            State.server_port = self.port
            asgi_app = _CalendarIcsASGIWrapper(starlette_app)

            config = uvicorn.Config(
                asgi_app,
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
            return json.dumps(_ws_user_courses(), ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("list_course_sections")
    def list_course_sections(course_id: int) -> str:
        """List the sections (folders) of a Moodle course. Use this first, then
        call list_section_files to see the files inside one section.

        Arguments:
            course_id: numeric id of the course, as returned by list_courses.
                       Pass the id (e.g. 1002) — never a URL.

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
            course_id = _positive_integer(course_id, "course_id")
            sections = [
                {"id": s["id"], "title": s["title"], "file_count": s["file_count"]}
                for s in _ws_sections(course_id)
            ]
            return json.dumps({"course_id": course_id, "sections": sections},
                              ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("list_section_files")
    def list_section_files(course_id: int, section_id: int) -> str:
        """List the files inside one section (folder) of a Moodle course.

        Arguments:
            course_id:  numeric id of the course, as returned by list_courses
                        (pass the id, never a URL).
            section_id: numeric id of the section, as returned by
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

        Regular files: pass their 'course_module_id' (numeric id) to
        download_file / read_file_text — preferred over the 'url', which also
        works. Modules with modtype='folder' (marked "is_folder": true) are
        themselves sub-folders: pass their 'course_module_id' to list_folder_files
        to see the files inside them."""
        try:
            course_id = _positive_integer(course_id, "course_id")
            section_id = _positive_integer(section_id, "section_id")
            for section in _ws_sections(course_id):
                if section["id"] == str(section_id):
                    files = [_ws_module_entry(m) for m in section["modules"]]
                    return json.dumps(
                        {"course_id": course_id, "section_id": section_id,
                         "files": files},
                        ensure_ascii=False, indent=2)
            raise RuntimeError(f"Section {section_id} not found in this course.")
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("download_file")
    def download_file(url: str = "", save_dir: str = "", filename: str = "",
                      module_id: int | None = None) -> str:
        """Download a file from Moodle and save it to disk.

        Arguments:
            module_id: PREFERRED — the numeric course_module_id of the activity,
                     exactly as returned by list_section_files / list_course_contents
                     (field 'course_module_id'). Pass the id, not a URL.
            url:      alternative for files listed by list_folder_files: their
                     pluginfile.php 'url' (a module link like
                     /mod/resource/view.php?id=46719 also works). Only use urls
                     that a listing tool returned — never construct your own.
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

        On failure returns {"error": "..."} — e.g. 'invalidtoken' if the wstoken
        was revoked, or a message if the id/URL could not be resolved."""
        try:
            content, resolved_name, content_type = _ws_download_bytes(
                url, module_id=module_id, max_bytes=500_000_000)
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
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("list_folder_files")
    def list_folder_files(module_id: int) -> str:
        """List the files inside a Moodle folder activity (a sub-folder in a course).

        Use this to drill into a module that list_section_files flagged with
        modtype='folder' / "is_folder": true — pass its 'course_module_id'.

        Arguments:
            module_id: numeric id of the folder activity, as returned by
                       list_section_files (field 'course_module_id') — pass the
                       id, never a URL.

        Returns a JSON object, e.g.:
            {"module_id": 144316,
             "files": [
               {"name": "2026-09-22 Tafelbild 1.jpg",
                "url": "https://moodle-hnbk.de/pluginfile.php/...?forcedownload=1",
                "is_file": true}
             ]}

        Each file's 'url' can be passed to download_file(url=...) /
        read_file_text(url=...) — these are the only tools that take a url."""
        try:
            module_id = _positive_integer(module_id, "module_id")
            files = _ws_folder_files(module_id)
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

        Arguments:
            course_id: numeric id of the course, as returned by list_courses
                       (pass the id, never a URL).
        """
        try:
            course_id = _positive_integer(course_id, "course_id")
            sections = [
                {"id": s["id"], "title": s["title"],
                 "summary": _html_text(s.get("summary_html") or ""),
                 "summary_html": s.get("summary_html") or "",
                 "activities": [_ws_module_entry(m) for m in s["modules"]]}
                for s in _ws_sections(course_id)
            ]
            return json.dumps({"course_id": course_id, "sections": sections},
                              ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("read_file_text")
    def read_file_text(url: str = "", max_chars: int = 30000,
                       module_id: int | None = None) -> str:
        """Download a Moodle file in memory and extract its readable text.

        Arguments:
            module_id: PREFERRED — numeric course_module_id from list_section_files /
                     list_course_contents (pass the id, not a URL).
            url:      alternative file url from list_folder_files (must belong to
                     the configured Moodle site).
            max_chars: maximum number of characters returned (1-100000).

        Supports text, CSV, JSON, HTML, DOCX, PPTX, XLSX and ODT. PDFs are read
        with pypdf; scanned PDFs without a text layer are OCR'd automatically
        (needs pymupdf or pdf2image, Pillow, pytesseract and the Tesseract
        engine). Images are OCR'd with Pillow, pytesseract and Tesseract.
        Files larger than 25 MB are refused.
        """
        try:
            if max_chars < 1 or max_chars > 100000:
                raise ValueError("max_chars must be between 1 and 100000.")
            content, filename, _content_type = _ws_download_bytes(
                url, module_id=module_id)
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

        The module_id is the numeric course-module id from list_course_contents /
        list_section_files ('course_module_id') — pass the id, never a URL. Results
        depend on the permissions and student-visible content of the wstoken account.
        """
        try:
            module_id = _positive_integer(module_id, "module_id")
            return json.dumps(
                _ws_assignment_details(module_id), ensure_ascii=False, indent=2)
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

        Uses the web-service token (REST upload into the assignment's draft area).
        Existing submitted files are preserved unless replace_existing is true.
        module_id is the numeric course-module id ('course_module_id') from the
        listing tools — pass the id, never a URL.
        """
        try:
            module_id = _positive_integer(module_id, "module_id")
            local_path = os.path.abspath(os.path.expanduser(file_path))
            if not os.path.isfile(local_path):
                raise ValueError("file_path must point to an existing regular file.")
            file_size = os.path.getsize(local_path)
            if not file_size:
                raise ValueError("The selected file is empty.")
            if file_size > 50_000_000:
                raise ValueError("Files larger than 50 MB cannot be uploaded.")
            return _ws_upload_assignment_file(
                module_id, local_path, file_size, replace_existing)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("search")
    def search(query: str, course_id: int | None = None,
               max_results: int = 50) -> str:
        """Search your Moodle courses for a text (case-insensitive).

        Searches course names, section titles and summaries, activity names and
        descriptions, and file names inside course activities/folders of your
        enrolled courses.

        Arguments:
            query:       the text to look for (required, not empty).
            course_id:   OPTIONAL numeric course id from list_courses to restrict
                         the search to one course; omit to search all your courses.
            max_results: OPTIONAL maximum number of matches returned (1-200).

        Returns a JSON object with 'results': each match has course_id,
        course_name, section_id, section_title, module_id (course_module_id),
        module_name, modtype, 'match' (course_name / section_title /
        section_summary / activity_name / activity_description / file_name) and
        a text 'snippet'. Use module_id with download_file / read_file_text /
        list_folder_files to open a matched file."""
        try:
            if not isinstance(query, str) or not query.strip():
                raise ToolValidationError("query", "Must not be empty.")
            if course_id is not None:
                course_id = _positive_integer(course_id, "course_id")
            if (isinstance(max_results, bool) or not isinstance(max_results, int)
                    or max_results < 1 or max_results > _SEARCH_MAX_RESULTS):
                raise ToolValidationError(
                    "max_results",
                    f"Must be an integer between 1 and {_SEARCH_MAX_RESULTS}.")
            return json.dumps(
                _ws_search(query.strip(), course_id, max_results),
                ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    _register_calendar_tools(server)
    _register_myfiles_tools(server)


def _register_myfiles_tools(server) -> None:
    """Register the 'My files' (private files area) tools (wstoken / REST only)."""

    @server.tool()
    @_logged_tool("list_my_files")
    def list_my_files(path: str = "/", recursive: bool = False) -> str:
        """List the files and folders in your Moodle 'My files' (private files).

        Arguments:
            path:      folder inside My files, e.g. '/' (default) or '/Documents/'.
            recursive: when true, sub-folders are listed too (bounded).

        Returns a JSON object with 'entries': each entry has 'name', 'path',
        'is_dir', 'size_bytes', 'modified', 'mimetype' and, for files, a 'url'
        that download_file(url=...) can fetch."""
        try:
            dir_path = _normalize_my_files_path(path, "path")
            listing = _ws_private_files_listing(dir_path, bool(recursive))
            return json.dumps({
                "area": "private (My files)",
                "path": dir_path,
                "recursive": bool(recursive),
                "entry_count": len(listing["entries"]),
                "truncated": listing["truncated"],
                "entries": listing["entries"],
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("my_files_storage")
    def my_files_storage() -> str:
        """Show storage usage of 'My files': file count, folder count, used
        bytes (human-readable) and, when the site exposes it, the quota."""
        try:
            return json.dumps(_ws_my_files_storage(), ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("upload_my_file")
    def upload_my_file(file_path: str, path: str = "/", filename: str = "") -> str:
        """Upload a local file into your Moodle 'My files' (private files).

        Arguments:
            file_path: path of the local file to upload (max 50 MB, not empty).
            path:      target folder inside My files ('/' by default).
            filename:  OPTIONAL file name; defaults to the local file's name.

        The file is uploaded to a draft area and then moved into My files;
        Moodle enforces your storage quota. Returns JSON with 'saved_to'."""
        try:
            dir_path = _normalize_my_files_path(path, "path")
            local_path = os.path.abspath(os.path.expanduser(file_path))
            if not os.path.isfile(local_path):
                raise ValueError("file_path must point to an existing regular file.")
            file_size = os.path.getsize(local_path)
            if not file_size:
                raise ValueError("The selected file is empty.")
            if file_size > _MY_FILES_MAX_UPLOAD_BYTES:
                raise ValueError("Files larger than 50 MB cannot be uploaded.")
            name = re.sub(r"[^A-Za-z0-9._-]", "_",
                          filename or os.path.basename(local_path))
            if not name or name in (".", ".."):
                raise ValueError("Invalid filename.")
            result = _ws_upload_my_file(local_path, dir_path, name, file_size)
            return json.dumps({
                "saved_to": result["path"],
                "bytes": file_size,
                "area": "private (My files)",
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("remove_my_file")
    def remove_my_file(path: str) -> str:
        """Remove a file (or empty folder entry) from 'My files' by its path.

        Confirm the deletion with the user before calling. Note: stock Moodle
        web services can only delete draft file areas, so on a stock site this
        returns an 'unsupported' error and the file must be removed in the
        Moodle web UI under 'My files'."""
        try:
            return json.dumps(_ws_remove_my_file(path), ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)


# ---------------------------------------------------------------------------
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
    icons_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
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
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Moodle MCP Server")
        self.icon_photo = _set_window_icon(root)
        root.geometry("560x700")
        root.minsize(480, 620)

        self.cookie_group = ttk.LabelFrame(
            root, text="Moodle session key (setup only)")
        self.cookie_group.pack(fill="x", padx=12, pady=(12, 0))
        tk.Label(
            self.cookie_group,
            text="Paste only the session key:",
            anchor="w").pack(fill="x", padx=8, pady=(6, 2))
        self.cookie_var = tk.StringVar()
        cookie_frame = tk.Frame(self.cookie_group)
        cookie_frame.pack(fill="x", padx=8)
        self.cookie_entry = tk.Entry(
            cookie_frame, textvariable=self.cookie_var, show="*",
            font=("TkDefaultFont", 10))
        self.cookie_entry.pack(side="left", fill="x", expand=True)
        self.paste_cookie_btn = tk.Button(
            cookie_frame,
            text="Paste from clipboard",
            command=self._paste_cookie)
        self.paste_cookie_btn.pack(side="left", padx=6)

        sign_in_frame = tk.Frame(self.cookie_group)
        sign_in_frame.pack(fill="x", padx=8, pady=(4, 0))
        self.browser_login_btn = tk.Button(
            sign_in_frame,
            text="Sign in with Microsoft (automatic)",
            command=self._start_browser_login)
        self.browser_login_btn.pack(side="left")
        tk.Label(
            self.cookie_group,
            text="Browser sign-in imports the session automatically; you can also "
                 "paste the key above. The cookie is used once to fetch the QR code — "
                 "afterwards all tools run via the wstoken and this group is disabled.",
            anchor="w",
            fg="#666",
            wraplength=510,
            justify="left").pack(fill="x", padx=8, pady=(4, 6))

        tk.Label(
            root,
            text="Web-service token (wstoken) — created automatically from the profile QR code:",
            anchor="w",
            wraplength=530,
            justify="left").pack(fill="x", padx=12, pady=(8, 2))
        token_frame = tk.Frame(root)
        token_frame.pack(fill="x", padx=12)
        self.forget_token_btn = tk.Button(
            token_frame, text="Remove", command=self._forget_token)
        self.forget_token_btn.pack(side="left")
        self.token_status = tk.Label(
            root, text="wstoken: none stored", anchor="w", fg="#555",
            wraplength=530, justify="left")
        self.token_status.pack(fill="x", padx=12, pady=(2, 0))
        tk.Label(
            root,
            text="With the session key, the QR code embedded in /user/profile.php "
                 "(#qrcode data-URI image) is fetched, decoded and redeemed via "
                 "tool_mobile_get_tokens_for_qr_login — the key was created from this PC's IP, so it matches. "
                 "QR keys are single-use and expire after a few minutes; the wstoken "
                 "itself stays valid until revoked and is stored in a local config file. "
                 "Once the wstoken is verified, all tools use Moodle's REST web services "
                 "and the server starts automatically.",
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
            self._log("Found a saved wstoken; checking it against Moodle.")
            self.root.after(700, self._check_saved_token)
        self._refresh_auth_ui()
        if saved_token:
            self.status.config(text="Checking saved wstoken …", fg="#0366d6")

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
        """Enable/disable the whole session-cookie group (entry, paste, browser sign-in)."""
        def walk(widget):
            for child in widget.winfo_children():
                try:
                    child.config(state=state)
                except tk.TclError:
                    pass
                walk(child)
        walk(self.cookie_group)
        if (state == "normal" and self.browser_login_thread
                and self.browser_login_thread.is_alive()):
            self.browser_login_btn.config(state="disabled")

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
            self.logged_in_label.config(text="Logged in as: " + " / ".join(names))
        else:
            self.status.config(text="No valid credentials set.", fg="#555")
            self.logged_in_label.config(text="Logged in as: —")
        self.token_status.config(text=self._token_status_text())
        # Once the wstoken is verified, the session key is no longer needed:
        # gray out the whole group instead of hiding it.
        if self.server_thread is None:
            self._set_cookie_group_state(
                "disabled" if State.wstoken and State.token_user else "normal")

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
            self.status.config(
                text="Fetching the profile QR code needs the Moodle session key first.",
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
            if not error:
                # The cookie was only needed to fetch the QR code; from now on
                # every function uses the wstoken, so drop the cookie.
                State.cookie = ""
                self.cookie_var.set("")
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
            # The field holds only the bare key (without 'MoodleSession=').
            self.cookie_var.set(cookie.partition("=")[2] or cookie)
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
        self.start_btn.config(text="Start server")
        self._refresh_auth_ui()
        self.port_dropdown.config(state="readonly")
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
        self.start_btn.config(text="Start server")
        self._refresh_auth_ui()
        self.port_dropdown.config(state="readonly")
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
    _set_app_user_model_id()  # taskbar: bind the button to this app, not pythonw.exe
    root = tk.Tk()
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app._on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
