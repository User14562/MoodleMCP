"""Shared state, logging, errors and constants for the Moodle MCP server."""

from __future__ import annotations

import html as _html
import ipaddress
import json
import logging
import re
import socket
from collections import deque
from functools import wraps
from bs4 import BeautifulSoup
from typing_extensions import TypedDict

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


