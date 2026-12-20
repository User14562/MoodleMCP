"""Core helpers: HTTP session, QR login, Moodle web services, file extraction, iCal.

Imported by every tool module under moodle_mcp.tools.*.
"""

from __future__ import annotations

import base64
import binascii
import html as _html
import json
import os
import re
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime, time as datetime_time, timezone
from io import BytesIO
from typing import Literal
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from .state import (
    State,
    MoodleError,
    ToolValidationError,
    RepeatSpec,
    _LOGGER,
    _LOG_HANDLER,
    _logged_tool,
    _lan_ipv4_addresses,
    _extract_logged_in_user,
    _extract_profile_name,
    _CALENDAR_ISO_WITH_OFFSET,
    _CALENDAR_MAX_EVENTS,
    _SEARCH_MAX_RESULTS,
    _SEARCH_MAX_COURSES,
    _MY_FILES_MAX_UPLOAD_BYTES,
    _MY_FILES_MAX_LIST_ENTRIES,
    _MY_FILES_MAX_LIST_DEPTH,
    _ICAL_MAX_IMPORT_BYTES,
    _ICAL_MAX_EVENTS,
    _ICAL_IMPORT_BATCH,
    _CALENDAR_ICS_CACHE,
    _CALENDAR_ICS_MIN_AGE,
)
from .paths import (
    CACHE_DIR,
    CONFIG_DIR,
    LEGACY_TOKEN_STORE,
    TOKEN_STORE,
    TESSERACT_BIN,
    ensure_app_dirs,
)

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
_PDF_OCR_MAX_PAGES = 60
_PDF_OCR_DPI = 300

_OCR_HELP = (
    "This file has no text layer (scanned image), so OCR is needed. Two backends "
    "are supported, no system installer required for the second one: "
    "(1) the Tesseract engine — install 'Tesseract OCR' (UB Mannheim installer on "
    "Windows) so tesseract.exe is on PATH or in a standard install folder (or place "
    "a portable copy in Cache/bin), with "
    "'pip install pytesseract'; or (2) pure-Python EasyOCR — 'pip install easyocr "
    "torch' (CPU-only torch: pip install torch --index-url "
    "https://download.pytorch.org/whl/cpu), its models download automatically on "
    "first use. A PDF rasterizer is also needed: 'pip install pymupdf Pillow'."
)

_ocr_lock = threading.Lock()
_easyocr_reader = None


def _tesseract_executable() -> str | None:
    """Find Tesseract on PATH, in standard install folders, or Cache/bin."""
    import shutil
    found = shutil.which("tesseract")
    if found:
        return found
    candidates = ["/usr/bin/tesseract", "/usr/local/bin/tesseract",
                  str(TESSERACT_BIN)]
    if sys.platform == "win32":
        for root in (os.environ.get("ProgramFiles"),
                     os.environ.get("ProgramFiles(x86)"),
                     os.environ.get("LOCALAPPDATA")):
            if root:
                candidates.append(os.path.join(root, "Tesseract-OCR", "tesseract.exe"))
                candidates.append(os.path.join(root, "Programs", "Tesseract-OCR",
                                               "tesseract.exe"))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _tesseract_languages(tesseract_cmd: str) -> str:
    """Pick installed tesseract languages: prefer deu+eng, then eng, then deu."""
    tessdata_dirs = []
    env_prefix = os.environ.get("TESSDATA_PREFIX")
    if env_prefix:
        tessdata_dirs.append(env_prefix)
    tessdata_dirs.append(os.path.join(os.path.dirname(tesseract_cmd), "tessdata"))
    langs = set()
    for directory in tessdata_dirs:
        try:
            for name in os.listdir(directory):
                if name.endswith(".traineddata"):
                    langs.add(name[:-len(".traineddata")])
        except OSError:
            continue
    if "deu" in langs and "eng" in langs:
        return "deu+eng"
    if "eng" in langs:
        return "eng"
    if "deu" in langs:
        return "deu"
    return ""


def _easyocr_reader():
    """Lazy singleton EasyOCR reader (German + English, CPU)."""
    global _easyocr_reader
    with _ocr_lock:
        if _easyocr_reader is None:
            import easyocr
            ensure_app_dirs()
            _LOGGER.info("Loading EasyOCR models (de+en, CPU) — first run downloads them.")
            _easyocr_reader = easyocr.Reader(
                ["de", "en"], gpu=False, verbose=False,
                model_storage_directory=str(CACHE_DIR / "easyocr"))
        return _easyocr_reader


def _ocr_image(image) -> str:
    """OCR one PIL image. Uses the Tesseract engine when installed, otherwise
    the pure-Python EasyOCR backend (no system dependency)."""
    tesseract = _tesseract_executable()
    if tesseract is not None:
        try:
            import pytesseract
            pytesseract.pytesseract.tesseract_cmd = tesseract
            lang = _tesseract_languages(tesseract) or None
            text = pytesseract.image_to_string(image, lang=lang) or ""
            if text.strip():
                return text
        except ImportError:
            pass
        except Exception as exc:
            if "tesseractnotfound" in type(exc).__name__.lower():
                pass  # engine vanished — fall through to EasyOCR
            else:
                raise
    try:
        import numpy as np
        reader = _easyocr_reader()
    except ImportError as exc:
        raise RuntimeError(_OCR_HELP) from exc
    results = reader.readtext(np.array(image.convert("RGB"))) or []

    def reading_order(item):
        box = item[0]
        return (round(float(box[0][1]) / 20.0), float(box[0][0]))

    results = sorted(results, key=reading_order)
    return "\n".join(str(item[1]) for item in results)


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

    Rasterizes each page at 300 dpi with PyMuPDF (pymupdf — pure wheel,
    preferred) or pdf2image (needs poppler), then OCRs the page images via
    _ocr_image (Tesseract engine when installed, else pure-Python EasyOCR).
    At most _PDF_OCR_MAX_PAGES pages are OCR'd."""
    from PIL import Image
    try:
        import pymupdf
    except ImportError:
        pymupdf = None
    if pymupdf is not None:
        pages_text = []
        with pymupdf.open(stream=content, filetype="pdf") as doc:
            total = len(doc)
            matrix = pymupdf.Matrix(_PDF_OCR_DPI / 72.0, _PDF_OCR_DPI / 72.0)
            for index, page in enumerate(doc):
                if index >= _PDF_OCR_MAX_PAGES:
                    pages_text.append(
                        f"[OCR stopped after {_PDF_OCR_MAX_PAGES} of {total} pages]")
                    break
                pixmap = page.get_pixmap(matrix=matrix, alpha=False)
                image = Image.open(BytesIO(pixmap.tobytes("png")))
                pages_text.append(_ocr_image(image))
        return "\n".join(pages_text)
    try:
        from pdf2image import convert_from_bytes
    except ImportError as exc:
        raise RuntimeError(
            "Rasterizing a scanned PDF needs pymupdf (pip install pymupdf) or "
            "pdf2image plus poppler. " + _OCR_HELP
        ) from exc
    images = convert_from_bytes(content, dpi=_PDF_OCR_DPI)[:_PDF_OCR_MAX_PAGES]
    return "\n".join(_ocr_image(image) for image in images)


def _doc_text(content: bytes) -> str:
    """Extract text from a legacy binary .doc file (Word 6/95/97-2003, OLE2).

    Reads the WordDocument stream, follows the CLX piece table in the table
    stream (so fast-saved and multi-piece documents are read correctly) and
    decodes each piece as UTF-16LE or CP1252 according to its fCompressed
    flag.  Requires olefile (``pip install olefile``).
    """
    try:
        import olefile
    except ImportError as exc:
        raise RuntimeError(
            "Text extraction for .doc requires olefile. Install it with: pip install olefile"
        ) from exc
    if not olefile.isOleFile(BytesIO(content)):
        raise ValueError("The .doc document is corrupt or unreadable.")
    with olefile.OleFileIO(BytesIO(content)) as ole:
        word = ole.openstream("WordDocument").read()
        flags = int.from_bytes(word[0x0A:0x0C], "little")
        if flags & 0x0100:
            raise ValueError("The .doc document is encrypted (password-protected).")
        table_name = "1Table" if flags & 0x0200 else "0Table"
        table = ole.openstream(table_name).read() if ole.exists(table_name) else b""
    if len(word) < 0x200:
        raise ValueError("The .doc document is corrupt or unreadable.")

    pieces: list[tuple[int, int, bool]] = []  # (char_count, byte_offset, compressed)
    n_fib = int.from_bytes(word[0x02:0x04], "little")
    if n_fib < 0x00C1:
        # Word 6/95: a single piece between fcMin (0x18) and fcMac (0x1C).
        fc_min = int.from_bytes(word[0x18:0x1C], "little")
        fc_mac = int.from_bytes(word[0x1C:0x20], "little")
        pieces.append((max(fc_mac - fc_min, 0), fc_min, not (flags & 0x0200)))
    else:
        # Word 97+: the CLX piece table lives at fcClx (FIB offset 0x1A2, pair
        # index 33 of the FibRgFcLcb97 block) in the table stream.
        fc_clx = int.from_bytes(word[0x1A2:0x1A6], "little")
        lcb_clx = int.from_bytes(word[0x1A6:0x1AA], "little")
        if lcb_clx > 0 and fc_clx + lcb_clx <= len(table):
            clx = table[fc_clx:fc_clx + lcb_clx]
            pos = 0
            while pos < len(clx) and clx[pos] == 0x01:  # skip Prc entries
                pos += 3 + int.from_bytes(clx[pos + 1:pos + 3], "little")
            if pos < len(clx) and clx[pos] == 0x02:  # PlcPcd
                pos += 1
                n_pcd = (len(clx) - pos - 4) // 12
                if n_pcd >= 1:
                    cps = [int.from_bytes(clx[pos + 4 * i:pos + 4 * i + 4], "little")
                           for i in range(n_pcd + 1)]
                    pcd_base = pos + 4 * (n_pcd + 1)
                    for i in range(n_pcd):
                        fc = int.from_bytes(
                            clx[pcd_base + 8 * i + 2:pcd_base + 8 * i + 6], "little")
                        compressed = bool(fc & 0x40000000)
                        offset = fc & 0x3FFFFFFF
                        if compressed:
                            offset //= 2  # 8-bit text: the real offset is fc/2
                        pieces.append((max(cps[i + 1] - cps[i], 0), offset, compressed))
    if not pieces:
        raise ValueError("The .doc document is corrupt or unreadable.")

    parts = []
    for char_count, offset, compressed in pieces:
        if compressed:
            raw = word[offset:offset + char_count]
            parts.append(raw.decode("cp1252", errors="replace"))
        else:
            raw = word[offset:offset + char_count * 2]
            parts.append(raw.decode("utf-16-le", errors="replace"))
    text = "".join(parts)
    # Map Word control characters to readable breaks; drop the rest.
    text = (text.replace("\x0d", "\n").replace("\x0b", "\n").replace("\x0c", "\n")
                .replace("\x07", "\t").replace("\x1e", "-").replace("\x1f", ""))
    text = re.sub(r"[\x00-\x08\x0e-\x1d\x1f]", "", text)
    lines = [line.strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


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
        except ImportError as exc:
            raise RuntimeError("Image OCR requires Pillow: pip install Pillow") from exc
        return _ocr_image(Image.open(BytesIO(content)))
    if extension == ".doc":
        return _doc_text(content)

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


def _token_store_path() -> str:
    """The encrypted wstoken file in the application Config directory."""
    return str(TOKEN_STORE)


def _save_wstoken(token: str) -> None:
    """Persist the encrypted wstoken, with its key protected by the OS."""
    from .crypto import seal_token_store

    ensure_app_dirs()
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=".wstoken-", suffix=".tmp", dir=str(CONFIG_DIR))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(seal_token_store(token, State.base_url), handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, _token_store_path())
        try:
            os.chmod(_token_store_path(), 0o600)
        except OSError:
            pass
        _LOGGER.info(
            "wstoken stored encrypted; its key is protected by the OS credential store.")
    except Exception:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
        raise


def _load_saved_wstoken() -> str:
    """Load and, where possible, migrate legacy token files to Config/."""
    from .crypto import (
        TokenDecryptionError,
        TokenEncryptionError,
        open_token_store,
    )

    ensure_app_dirs()
    candidates = (TOKEN_STORE, LEGACY_TOKEN_STORE)
    for path in candidates:
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            _LOGGER.warning("Could not read saved wstoken from %s: %s", path, exc)
            continue
        try:
            token, base = open_token_store(data)
        except (TokenDecryptionError, TokenEncryptionError) as exc:
            _LOGGER.warning("Saved wstoken in %s could not be decrypted: %s", path, exc)
            continue
        if not token:
            continue
        is_current_format = (
            path == TOKEN_STORE and isinstance(data, dict) and data.get("v") == 3)
        if (base and not is_current_format
                and base.rstrip("/") != State.base_url.rstrip("/")):
            _LOGGER.warning(
                "Saved wstoken in %s targets a different Moodle site; not loading it.",
                path)
            continue
        if base:
            State.base_url = base.rstrip("/")

        if not is_current_format:
            try:
                _save_wstoken(token)
            except (OSError, TokenDecryptionError, TokenEncryptionError) as exc:
                _LOGGER.warning(
                    "Could not migrate the saved wstoken to Config/: %s", exc)
                return ""
            else:
                if path == LEGACY_TOKEN_STORE:
                    try:
                        path.unlink()
                    except OSError as exc:
                        _LOGGER.warning(
                            "Migrated the wstoken but could not remove old file %s: %s",
                            path, exc)
        return token
    return ""


def _clear_saved_wstoken() -> None:
    from .crypto import TokenEncryptionError, clear_token_encryption_key

    for path in (TOKEN_STORE, LEGACY_TOKEN_STORE):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            _LOGGER.warning("Could not remove saved wstoken file %s: %s", path, exc)
    try:
        clear_token_encryption_key()
    except TokenEncryptionError as exc:
        _LOGGER.warning("%s", exc)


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

    ensure_app_dirs()
    debug_path = str(CACHE_DIR / "moodle_profile_qr_debug.png")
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
    for key, value in kwargs.items():
        # Form-encoded PARAM_BOOL expects 1/0 — Python's True would go out as "True".
        if isinstance(value, bool):
            payload[key] = "1" if value else "0"
        elif key == "data" and isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    for field_name, field_value in item.items():
                        payload[f"data[{index}][{field_name}]"] = field_value
                else:
                    payload[f"data[{index}]"] = item
        else:
            payload[key] = value
    if wsfunction in {
        "core_user_get_users_by_field",
        "core_user_update_users",
        "core_user_update_user_preferences",
        "core_message_message_search_users",
    }:
        _LOGGER.info("Moodle web-service request %s (parameters redacted)", wsfunction)
    else:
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

# Short-lived in-memory cache for the course list and per-course sections.
# The LLM fires many search/list calls in a row and every core_course_get_contents
# costs one HTTP round trip — caching makes repeated searches (and query
# variants) effectively instant within the TTL.
_CACHE_TTL_SECONDS = 300
_courses_cache: tuple[float, list[dict]] | None = None
_sections_cache: dict[int, tuple[float, list[dict]]] = {}
_cache_lock = threading.Lock()


def _ws_user_courses() -> list[dict]:
    """Enrolled courses via core_enrol_get_users_courses (wstoken only, cached)."""
    global _courses_cache
    with _cache_lock:
        if (_courses_cache is not None
                and time.time() - _courses_cache[0] < _CACHE_TTL_SECONDS):
            return _courses_cache[1]
    courses = _fetch_user_courses()
    with _cache_lock:
        _courses_cache = (time.time(), courses)
    return courses


def _fetch_user_courses() -> list[dict]:
    """Enrolled courses via core_enrol_get_users_courses (uncached fetch)."""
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
    """Raw sections (with modules) via core_course_get_contents (cached)."""
    with _cache_lock:
        hit = _sections_cache.get(course_id)
        if hit is not None and time.time() - hit[0] < _CACHE_TTL_SECONDS:
            return hit[1]
    sections = _fetch_course_sections(course_id)
    with _cache_lock:
        _sections_cache[course_id] = (time.time(), sections)
    return sections


def _fetch_course_sections(course_id: int) -> list[dict]:
    """Raw sections (with modules) via core_course_get_contents (uncached)."""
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
    # Expose the activity's instance id (the id in the mod_* database table)
    # when the web service provides it, so tools like quiz_info / chat_login
    # can use it directly instead of the course-module id.
    for key in ("instance", "instanceid"):
        value = module.get(key)
        if value is not None and str(value).strip():
            entry["instance"] = str(value)
            break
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
    """Files of a folder activity (wstoken only).

    Primary source: the module's 'contents' from core_course_get_contents
    (carries fileurl/filesize/mimetype/timemodified/author per file).
    Fallback: mod_folder_get_folders_by_courses (some Moodle versions omit the
    contents there, and the cmid field is 'coursemodule' vs 'coursemoduleid')."""
    _course_id, module = _ws_module_by_cmid(module_id)
    if module is None or module.get("modname") != "folder":
        raise MoodleError(
            "mod_folder_get_folders_by_courses", "not_found",
            "No folder activity with this module id was found in your courses.",
        )
    files = []
    for item in module.get("contents") or []:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        file_url = item.get("fileurl")
        if not file_url:
            continue
        file_url = str(file_url)
        entry = {
            "name": str(item.get("filename")
                        or os.path.basename(urlparse(file_url).path)),
            "url": file_url,
            "is_file": True,
        }
        for extra, key in (("filesize", "filesize"), ("mimetype", "mimetype"),
                           ("timemodified", "timemodified"), ("author", "author")):
            if item.get(key) is not None:
                entry[extra] = item[key]
        files.append(entry)
    if files:
        return files
    # Fallback via the folder web service.
    courses = _ws_user_courses()
    params = {f"courseids[{index}]": course["id"] for index, course in enumerate(courses)}
    folders = moodle_ws("mod_folder_get_folders_by_courses", **params)
    if isinstance(folders, dict):
        folders = folders.get("folders")
    if not isinstance(folders, list):
        raise MoodleError(
            "mod_folder_get_folders_by_courses", "invalid_response",
            "Moodle returned unexpected folder data.",
        )
    for folder in folders:
        if not isinstance(folder, dict):
            continue
        cmid = (folder.get("coursemodule") or folder.get("coursemoduleid")
                or folder.get("id"))
        if str(cmid) != str(module_id):
            continue
        for item in folder.get("contents") or []:
            if not isinstance(item, dict) or item.get("type") == "folder":
                continue
            file_url = item.get("fileurl")
            if not file_url:
                continue
            file_url = str(file_url)
            entry = {
                "name": str(item.get("filename")
                            or os.path.basename(urlparse(file_url).path)),
                "url": file_url,
                "is_file": True,
            }
            for extra, key in (("filesize", "filesize"), ("mimetype", "mimetype"),
                               ("timemodified", "timemodified"), ("author", "author")):
                if item.get(key) is not None:
                    entry[extra] = item[key]
            files.append(entry)
        return files
    return files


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
                "pass the numeric 'course_module_id' from list_section_files, not a URL.")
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
    # A wstoken only authorizes the web-service file endpoint: the regular
    # /pluginfile.php ignores the token parameter and would serve the login
    # page instead of the file, so route token downloads through
    # /webservice/pluginfile.php.
    path = parsed.path
    if "/pluginfile.php/" in path and "/webservice/pluginfile.php/" not in path:
        path = path.replace("/pluginfile.php/", "/webservice/pluginfile.php/", 1)
    return parsed._replace(path=path, query=urlencode(query)).geturl()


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
    module_id: int, local_path: str, file_size: int, replace_existing: bool,
    submit_for_grading: bool = False,
) -> str:
    """Save a local file as an assignment submission via the REST API (wstoken
    only — no cookie/sesskey). With submit_for_grading=True the submission is
    also submitted for grading via mod_assign_submit_for_grading (this accepts
    the assignment's submission statement on the user's behalf)."""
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
    submitted = False
    if submit_for_grading:
        submit_warnings = moodle_ws(
            "mod_assign_submit_for_grading",
            assignmentid=assignment_id,
            acceptsubmissionstatement=True,
        )
        if submit_warnings:
            raise RuntimeError(
                "The file was saved as a draft, but submitting it for grading "
                "failed: " + json.dumps(submit_warnings, ensure_ascii=False)
            )
        submitted = True
    if submitted:
        message = ("Draft saved and submitted for grading. Moodle now locks the "
                   "submission against further edits (until a teacher reverts it).")
    else:
        message = ("Draft saved. Review it in Moodle and submit it for grading "
                   "there — or call again with submit_for_grading=true.")
    return json.dumps({
        "module_id": module_id,
        "filename": os.path.basename(local_path),
        "bytes": file_size,
        "saved_as_draft": True,
        "submitted_for_grading": submitted,
        "message": message,
    }, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Search across the enrolled courses (issue #6) — REST (wstoken) only
# ---------------------------------------------------------------------------

def _query_tokens(query: str) -> list[str]:
    """Case-folded word tokens of a query (used for AND matching)."""
    return [token for token in re.split(r"[^\w]+", query.casefold(), flags=re.UNICODE)
            if token]


def _field_matches(text: str, needle: str, tokens: list[str]) -> bool:
    """True when the whole needle occurs in text, or when every query token
    occurs as a substring (case-insensitive) — multi-word LLM queries like
    "Binomialverteilung Formel" therefore match without requiring the exact
    phrase."""
    folded = text.casefold()
    if needle in folded:
        return True
    return bool(tokens) and all(token in folded for token in tokens)


def _search_snippet(text: str, needle: str, width: int = 90,
                    tokens: list[str] | None = None) -> str:
    """Short context snippet around the first case-insensitive match
    (the whole needle, or otherwise the earliest query token)."""
    folded = text.casefold()
    index = folded.find(needle)
    if index < 0 and tokens:
        positions = [folded.find(token) for token in tokens]
        positions = [pos for pos in positions if pos >= 0]
        index = min(positions) if positions else -1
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


# Match-field priority for ranking: concrete artifacts (activity/file names)
# first, prose matches (descriptions, file content) last.
_MATCH_PRIORITY = {
    "activity_name": 0,
    "file_name": 1,
    "course_name": 2,
    "section_title": 3,
    "section_summary": 4,
    "activity_description": 5,
    "file_content": 6,
}


def _fetch_sections_parallel(courses: list[dict]) -> dict[int, list[dict] | None]:
    """Fetch the sections of all courses concurrently (fills the section
    cache). A course that fails to load yields None and is reported as a
    warning instead of aborting the whole search."""
    from concurrent.futures import ThreadPoolExecutor

    if not courses:
        return {}

    def _fetch(course: dict):
        try:
            return course["id"], _ws_course_sections(course["id"])
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("search: sections of course %s failed: %s",
                            course["id"], exc)
            return course["id"], None

    workers = min(8, len(courses))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(pool.map(_fetch, courses))


def _ws_search(query: str, course_id: int | None, max_results: int,
               include_file_content: bool = False, max_files: int = 25) -> dict:
    """Full-text search over the enrolled courses (wstoken only): course names,
    section titles/summaries, activity names, descriptions and file names —
    plus, when include_file_content is true, the extracted text of the course
    files themselves (via the semantic index when it exists, otherwise by
    downloading and scanning up to max_files files directly)."""
    needle = query.casefold()
    tokens = _query_tokens(query)
    courses = _ws_user_courses()
    if course_id is not None:
        courses = [course for course in courses if course["id"] == course_id]
        if not courses:
            raise RuntimeError(
                f"Course {course_id} is not among your enrolled courses (see list_courses).")
    scanned = courses[:_SEARCH_MAX_COURSES]
    sections_by_course = _fetch_sections_parallel(scanned)
    # Scan all courses (sections are cached after the first fetch), collect
    # more than max_results, then rank and truncate — best hits first.
    collect_cap = max(max_results * 4, 100)
    results = []
    warnings = []
    for course in scanned:
        if len(results) >= collect_cap:
            break
        sections = sections_by_course.get(course["id"])
        if sections is None:
            warnings.append(
                f"course {course['id']} ({course['name']}) could not be read")
            continue
        if _field_matches(course["name"], needle, tokens):
            results.append({
                "course_id": course["id"],
                "course_name": course["name"],
                "section_id": None,
                "section_title": None,
                "module_id": None,
                "module_name": None,
                "modtype": None,
                "match": "course_name",
                "phrase": needle in course["name"].casefold(),
                "snippet": _search_snippet(course["name"], needle, tokens=tokens),
            })
        for section in sections:
            base = {
                "course_id": course["id"],
                "course_name": course["name"],
                "section_id": section["id"],
                "section_title": section["title"],
            }
            if _field_matches(section["title"], needle, tokens):
                results.append({**base, "module_id": None, "module_name": None,
                                "modtype": None, "match": "section_title",
                                "phrase": needle in section["title"].casefold(),
                                "snippet": _search_snippet(section["title"], needle,
                                                           tokens=tokens)})
            summary = _html_text(section.get("summary_html") or "")
            if _field_matches(summary, needle, tokens):
                results.append({**base, "module_id": None, "module_name": None,
                                "modtype": None, "match": "section_summary",
                                "phrase": needle in summary.casefold(),
                                "snippet": _search_snippet(summary, needle,
                                                           tokens=tokens)})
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
                    if text and _field_matches(text, needle, tokens):
                        results.append({
                            **base,
                            "module_id": module.get("id"),
                            "module_name": mod_name,
                            "modtype": str(module.get("modname") or ""),
                            "match": match_field,
                            "phrase": needle in text.casefold(),
                            "snippet": _search_snippet(text, needle, tokens=tokens),
                        })
                        break
            if len(results) >= collect_cap:
                break
    content_info = None
    if include_file_content and len(results) < collect_cap:
        content_results, content_info = _search_file_contents(
            needle, tokens, scanned, collect_cap - len(results), max_files,
            query=query)
        results.extend(content_results)
    results.sort(key=lambda r: (
        _MATCH_PRIORITY.get(r["match"], 9),
        0 if r.get("phrase") else 1,
        -float(r.get("score") or 0.0) if r["match"] == "file_content" else 0.0,
        r["course_id"],
        r["section_id"] or "",
        str(r["module_id"] or ""),
    ))
    total = len(results)
    ranked = results[:max_results]
    for result in ranked:
        result.pop("phrase", None)
    output = {
        "query": query,
        "query_tokens": tokens,
        "course_scope": course_id if course_id is not None else "all enrolled courses",
        "scanned_courses": len(scanned),
        "file_content_searched": include_file_content,
        "match_count": total,
        "returned_count": len(ranked),
        "truncated": total > max_results,
        "results": ranked,
    }
    if warnings:
        output["warnings"] = warnings
    if content_info is not None:
        output["file_content_info"] = content_info
        if content_info.get("index_used") and not content_info.get("build_complete"):
            output["hint"] = (
                "The local index covers only part of your files — call "
                "build_index() once for full coverage; search() then uses the "
                "index alone and is much faster.")
    if total > max_results:
        output["hint"] = ("More matches available — narrow the scope with "
                          "course_id=... or use more specific keywords.")
    return output


# ---------------------------------------------------------------------------
# File-content search: collect course files, extract text, match the needle.
# Uses the semantic index (moodle_mcp.index) when it has chunks for the scope,
# otherwise downloads and scans the files directly (bounded by max_files).
# ---------------------------------------------------------------------------

_SEARCH_CONTENT_MAX_FILE_BYTES = 10_000_000


def _iter_course_files(course: dict) -> list[dict]:
    """All downloadable files of one course (wstoken only).

    One entry per file: {fileurl, filename, mimetype, size_bytes, timemodified,
    course_id, course_name, section_id, section_title, module_id, module_name,
    modtype, ...}. Folder modules contribute their files via contents (with a
    mod_folder_get_folders_by_courses fallback); book modules contribute one
    pseudo-file per chapter (modtype 'book', chapter_id/chapter_title set)."""
    entries = []
    for section in _ws_course_sections(course["id"]):
        base = {
            "course_id": course["id"],
            "course_name": course["name"],
            "section_id": section["id"],
            "section_title": section["title"],
        }
        for module in section["modules"]:
            if not isinstance(module, dict):
                continue
            mod = {
                **base,
                "module_id": str(module.get("id") or ""),
                "module_name": str(module.get("name") or ""),
                "modtype": str(module.get("modname") or ""),
            }
            modname = mod["modtype"]
            if modname == "book":
                chapter_files = {
                    str(item.get("filepath") or "").strip("/").split("/")[0]: item
                    for item in module.get("contents") or []
                    if isinstance(item, dict) and item.get("type") == "file"
                    and item.get("fileurl")
                }
                for chapter in _book_chapters(module):
                    file_url = _book_chapter_fileurl(module, chapter["chapter_id"])
                    if not file_url:
                        continue
                    file_item = chapter_files.get(str(chapter["chapter_id"])) or {}
                    entries.append({
                        **mod,
                        "fileurl": file_url,
                        "filename": f"{chapter['title']} (Kapitel {chapter['chapter_id']})",
                        "mimetype": "text/html",
                        "size_bytes": file_item.get("filesize"),
                        "timemodified": file_item.get("timemodified"),
                        "chapter_id": chapter["chapter_id"],
                        "chapter_title": chapter["title"],
                    })
                continue
            contents = [
                item for item in module.get("contents") or []
                if isinstance(item, dict) and item.get("type") == "file"
                and item.get("fileurl")
            ]
            if not contents and modname == "folder":
                # Some Moodle configs omit folder contents in get_contents.
                try:
                    for f in _ws_folder_files(int(mod["module_id"])):
                        entries.append({
                            **mod,
                            "fileurl": f["url"],
                            "filename": f["name"],
                            "mimetype": None,
                            "size_bytes": None,
                            "timemodified": None,
                        })
                except MoodleError:
                    pass
                continue
            for item in contents:
                file_url = str(item["fileurl"])
                entries.append({
                    **mod,
                    "fileurl": file_url,
                    "filename": str(item.get("filename")
                                    or os.path.basename(urlparse(file_url).path)),
                    "mimetype": item.get("mimetype"),
                    "size_bytes": item.get("filesize"),
                    "timemodified": item.get("timemodified"),
                    "author": item.get("author"),
                    "uploaded_by_userid": item.get("userid"),
                })
    return entries


def _merge_content_results(kw_results: list[dict], sem_results: list[dict],
                           max_results: int) -> list[dict]:
    """Merge keyword (BM25 + substring) and semantic (cosine + BM25) index hits
    by file_url. Scores are min-max normalized per list and blended 70/30 —
    keyword first, because search queries are usually literal."""
    by_url: dict[str, dict] = {}
    for results, weight, score_key in ((kw_results, 0.7, "bm25"),
                                       (sem_results, 0.3, "score")):
        if not results:
            continue
        max_value = max(float(r.get(score_key) or 0.0) for r in results) or 1.0
        for r in results:
            url = r["file_url"]
            norm = float(r.get(score_key) or 0.0) / max_value
            entry = by_url.get(url)
            if entry is None:
                entry = {
                    "course_id": r.get("course_id"),
                    "course_name": r.get("course_name"),
                    "section_id": r.get("section_id"),
                    "section_title": r.get("section_title"),
                    "module_id": r.get("module_id"),
                    "module_name": r.get("module_name"),
                    "modtype": r.get("modtype"),
                    "file_name": r.get("file_name"),
                    "file_url": url,
                    "match": "file_content",
                    "phrase": bool(r.get("phrase")),
                    "snippet": r.get("snippet") or "",
                    "score": 0.0,
                }
                by_url[url] = entry
            entry["score"] = round(entry["score"] + weight * norm, 4)
            if r.get("phrase"):
                entry["phrase"] = True
            if not entry["snippet"] and r.get("snippet"):
                entry["snippet"] = r["snippet"]
    merged = sorted(by_url.values(), key=lambda r: r["score"], reverse=True)
    return merged[:max_results]


def _search_file_contents(needle: str, tokens: list[str], courses: list[dict],
                          max_results: int, max_files: int,
                          query: str = "") -> tuple[list[dict], dict]:
    """Global content search over the extracted text of course files.

    Uses the local semantic index automatically: when the index is empty for
    the scope, a bounded index is built on the fly; keyword (BM25 + substring)
    and semantic (cosine + BM25) hits are merged. Files the index does not
    cover are scanned directly (bounded parallel download scan, max_files).
    Returns (results, info)."""
    from concurrent.futures import ThreadPoolExecutor
    from .index import (
        build_index,
        index_indexed_fileurls,
        index_scope_stats,
        keyword_content_search,
        semantic_file_search,
    )

    course_ids = [c["id"] for c in courses]
    info = {"index_used": False, "index_chunks": 0, "build_complete": None,
            "auto_built": False, "scanned_files": 0}

    stats = index_scope_stats(course_ids)
    if stats["chunks"] == 0:
        # No index yet — build a bounded one automatically so the semantic
        # index is used from the first content search on.
        budget = min(max(max_files * 2, 50), 200)
        try:
            build_index(course_ids[0] if len(course_ids) == 1 else None,
                        max_files=budget, force=False)
            stats = index_scope_stats(course_ids)
            info["auto_built"] = stats["chunks"] > 0
        except Exception as exc:  # noqa: BLE001 - direct scan below
            _LOGGER.warning("search: auto index build failed: %s", exc)

    results = []
    indexed_urls: set[str] = set()
    if stats["chunks"] > 0:
        kw = keyword_content_search(needle, course_ids, max_results,
                                    tokens=tokens) or []
        # Semantic-only hits need a higher floor: hashed-embedding cosine alone
        # produces noise below ~0.25 blend score (keyword hits are unaffected).
        sem = semantic_file_search(query or needle, course_ids, max_results,
                                   min_score=0.25)
        results = _merge_content_results(kw, sem, max_results)
        indexed_urls = index_indexed_fileurls(course_ids)
        info.update(index_used=True, index_chunks=stats["chunks"],
                    build_complete=stats["build_complete"])

    # Direct scan of the files the index does not cover (all files when there
    # is no index at all), bounded by max_files.
    candidates = []
    for course in courses:
        if len(candidates) >= max_files:
            break
        try:
            files = _iter_course_files(course)
        except MoodleError:
            continue
        for entry in files:
            if len(candidates) >= max_files:
                break
            if indexed_urls and entry["fileurl"] in indexed_urls:
                continue
            size = entry.get("size_bytes")
            if isinstance(size, int) and size > _SEARCH_CONTENT_MAX_FILE_BYTES:
                continue
            candidates.append(entry)
    info["scanned_files"] = len(candidates)

    seen_urls = {r["file_url"] for r in results}

    def _scan(entry: dict):
        try:
            content, filename, _ct = _ws_download_bytes(
                entry["fileurl"], max_bytes=_SEARCH_CONTENT_MAX_FILE_BYTES)
            text = extract_file_text(content, filename)
        except Exception:  # noqa: BLE001 - unreadable/unsupported files are skipped
            return None
        if not _field_matches(text, needle, tokens):
            return None
        return {
            "course_id": entry["course_id"],
            "course_name": entry["course_name"],
            "section_id": entry["section_id"],
            "section_title": entry["section_title"],
            "module_id": entry["module_id"],
            "module_name": entry["module_name"],
            "modtype": entry["modtype"],
            "file_name": entry["filename"],
            "file_url": entry["fileurl"],
            "match": "file_content",
            "phrase": needle in text.casefold(),
            "snippet": _search_snippet(text, needle, tokens=tokens),
        }

    workers = min(4, max(1, len(candidates)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for hit in pool.map(_scan, candidates):
            if hit is None or hit["file_url"] in seen_urls:
                continue
            results.append(hit)
            seen_urls.add(hit["file_url"])
            if len(results) >= max_results:
                break
    return results, info


# ---------------------------------------------------------------------------
# Link submission: turn a URL into a small HTML file that opens the link
# ---------------------------------------------------------------------------

def validate_http_url(url: str, parameter: str = "url") -> str:
    """Accept only absolute http(s) URLs; returns the normalized URL."""
    if not isinstance(url, str) or not url.strip():
        raise ToolValidationError(parameter, "Must not be empty.")
    candidate = url.strip()
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ToolValidationError(
            parameter, "Only absolute http:// or https:// URLs are allowed.")
    return candidate


def build_link_html(url: str, title: str = "") -> str:
    """HTML page that immediately opens the given URL (meta refresh + JS
    redirect + clickable fallback link). Used to submit a link as an
    assignment file."""
    target = validate_http_url(url)
    safe_title = _html.escape(title or target, quote=True)
    attr = _html.escape(target, quote=True)
    js = json.dumps(target)  # safe JS string literal
    return (
        "<!DOCTYPE html>\n"
        '<html lang="de">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{safe_title}</title>\n"
        f'<meta http-equiv="refresh" content="0; url={attr}">\n'
        f"<script>window.location.replace({js});</script>\n"
        "</head>\n<body>\n"
        f'<p>Weiterleitung zu <a href="{attr}">{attr}</a> …</p>\n'
        f'<p>Falls die Weiterleitung nicht startet, hier klicken: '
        f'<a href="{attr}">{attr}</a></p>\n'
        "</body>\n</html>\n"
    )


def link_html_filename(url: str) -> str:
    """File name for the generated link HTML, e.g. 'link-example-com.html'."""
    host = urlparse(validate_http_url(url)).netloc.split(":")[0]
    name = re.sub(r"[^A-Za-z0-9.-]", "-", host).strip("-.") or "link"
    return f"link-{name}.html"


# ---------------------------------------------------------------------------
# DOCX/PDF conversion (LibreOffice headless, docx2pdf fallback on Windows)
# ---------------------------------------------------------------------------

_CONVERTIBLE_EXTENSIONS = {
    ".docx", ".doc", ".odt", ".rtf",
    ".pptx", ".ppt",
    ".xlsx", ".xls",
    ".html", ".htm", ".txt", ".md",
}


def _find_soffice() -> str | None:
    """Locate a LibreOffice/OpenOffice executable (soffice) on this machine."""
    import shutil
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    candidates = []
    if sys.platform == "win32":
        for root in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if root:
                candidates.append(os.path.join(
                    root, "LibreOffice", "program", "soffice.exe"))
    elif sys.platform == "darwin":
        candidates.append("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def convert_to_pdf(content: bytes, filename: str, out_dir: str) -> dict:
    """Convert a document (DOCX/ODT/PPTX/XLSX/HTML/TXT/...) to PDF.

    A .pdf input is simply copied (no conversion needed). Conversion runs via
    LibreOffice headless (soffice); on Windows the docx2pdf package (Microsoft
    Word) is used as a fallback for .docx when no LibreOffice is installed.
    Returns {"path": ..., "bytes": ..., "converted": bool, "source": filename}."""
    extension = os.path.splitext(filename.lower())[1]
    os.makedirs(out_dir, exist_ok=True)
    ensure_app_dirs()
    stem = os.path.splitext(os.path.basename(filename))[0] or "document"
    safe_stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem)
    target = os.path.join(out_dir, safe_stem + ".pdf")
    counter = 1
    while os.path.exists(target):
        target = os.path.join(out_dir, f"{safe_stem}_{counter}.pdf")
        counter += 1
    if extension == ".pdf":
        with open(target, "wb") as handle:
            handle.write(content)
        return {"saved_to": target, "bytes": len(content), "converted": False,
                "source": filename}
    if extension not in _CONVERTIBLE_EXTENSIONS:
        raise ValueError(
            f"Cannot convert {extension or 'this file type'} to PDF. Supported: "
            + ", ".join(sorted(_CONVERTIBLE_EXTENSIONS)) + ", .pdf (copy).")
    soffice = _find_soffice()
    if soffice is None and sys.platform == "win32" and extension == ".docx":
        try:
            import docx2pdf  # type: ignore
            with tempfile.TemporaryDirectory(dir=str(CACHE_DIR)) as tmp:
                src = os.path.join(tmp, "in.docx")
                with open(src, "wb") as handle:
                    handle.write(content)
                docx2pdf.convert(src, target)
            return {"saved_to": target, "bytes": os.path.getsize(target),
                    "converted": True, "source": filename}
        except ImportError:
            pass
    if soffice is None:
        raise RuntimeError(
            "DOCX→PDF conversion needs LibreOffice (soffice) on this machine — "
            "install LibreOffice or, on Windows with Microsoft Word, "
            "'pip install docx2pdf'. The text of the file can still be read "
            "directly with read_file_text.")
    import subprocess
    with tempfile.TemporaryDirectory(dir=str(CACHE_DIR)) as tmp:
        src = os.path.join(tmp, "in" + extension)
        with open(src, "wb") as handle:
            handle.write(content)
        try:
            proc = subprocess.run(
                [soffice, "--headless", "--norestore", "--convert-to", "pdf",
                 "--outdir", tmp, src],
                capture_output=True, timeout=240,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"LibreOffice conversion failed to start: {exc}") from exc
        produced = os.path.join(tmp, "in.pdf")
        if proc.returncode != 0 or not os.path.isfile(produced):
            detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace")[:300]
            raise RuntimeError(
                f"LibreOffice could not convert the file (exit {proc.returncode}). "
                f"{detail}".strip())
        with open(produced, "rb") as handle:
            pdf_bytes = handle.read()
    with open(target, "wb") as handle:
        handle.write(pdf_bytes)
    return {"saved_to": target, "bytes": len(pdf_bytes), "converted": True,
            "source": filename}


# ---------------------------------------------------------------------------
# Book modules (modtype_book): chapter structure + chapter content files
# ---------------------------------------------------------------------------

def _ws_module_of_type(module_id: int, modname: str):
    """Locate a course module by cmid and require its modname."""
    course_id, module = _ws_module_by_cmid(module_id)
    if module is None or module.get("modname") != modname:
        raise MoodleError(
            f"mod_{modname}", "not_found",
            f"No {modname} activity with module id {module_id} was found in your courses.")
    return course_id, module


def _book_chapters(module: dict) -> list[dict]:
    """Flattened chapter list of a book module from the 'structure' content entry.

    Each chapter: {chapter_id, title, level, hidden}. chapter_id is the number
    in the href ("2878/index.html"), which is also the pluginfile itemid."""
    for item in module.get("contents") or []:
        if (isinstance(item, dict) and item.get("filename") == "structure"
                and item.get("content")):
            try:
                toc = json.loads(str(item["content"]))
            except ValueError:
                return []
            chapters = []

            def walk(nodes, level):
                for node in nodes or []:
                    if not isinstance(node, dict):
                        continue
                    href = str(node.get("href") or "")
                    match = re.match(r"(\d+)/", href)
                    if match:
                        chapters.append({
                            "chapter_id": int(match.group(1)),
                            "title": str(node.get("title") or "").strip(),
                            "level": int(node.get("level") or level),
                            "hidden": str(node.get("hidden") or "0") == "1",
                        })
                    walk(node.get("subitems"), level + 1)

            walk(toc, 0)
            return chapters
    return []


def _book_chapter_fileurl(module: dict, chapter_id: int) -> str | None:
    """pluginfile URL of a book chapter's HTML content (itemid = chapter id)."""
    wanted = f"/{chapter_id}/"
    for item in module.get("contents") or []:
        if (isinstance(item, dict) and item.get("type") == "file"
                and str(item.get("filepath") or "") == wanted
                and item.get("fileurl")):
            return str(item["fileurl"])
    return None


def _ws_download_text(url: str, max_bytes: int = 25_000_000) -> tuple[str, str]:
    """Download a Moodle file URL (token auth) and return (text, filename)."""
    content, filename, _ct = _ws_download_bytes(url, max_bytes=max_bytes)
    return content.decode("utf-8", errors="replace"), filename


# ---------------------------------------------------------------------------
# Publication modules (modtype_publication): per-student submission files
# ---------------------------------------------------------------------------

def _ws_publication_module(module_id: int):
    """Locate a publication activity by cmid; returns (course_id, module)."""
    return _ws_module_of_type(module_id, "publication")


def _resolve_user_by_name(name: str, course_id: int | None = None) -> dict:
    """Resolve a student's name to a Moodle user (wstoken only).

    Searches the participants of the given course first
    (core_enrol_get_enrolled_users), then the message user directory
    (core_message_message_search_users), then by e-mail/username
    (core_user_get_users_by_field). Returns the best match
    {id, fullname, username, email, matches: [...]} — raises when nobody
    matches."""
    if not isinstance(name, str) or not name.strip():
        raise ToolValidationError("student_name", "Must not be empty.")
    wanted = " ".join(name.split()).casefold()
    candidates: list[dict] = []

    def add(user: dict) -> None:
        if isinstance(user, dict) and isinstance(user.get("id"), int):
            if not any(c["id"] == user["id"] for c in candidates):
                candidates.append({
                    "id": user["id"],
                    "fullname": str(user.get("fullname") or "").strip(),
                    "username": str(user.get("username") or "").strip(),
                    "email": str(user.get("email") or "").strip(),
                    "firstname": str(user.get("firstname") or "").strip(),
                    "lastname": str(user.get("lastname") or "").strip(),
                })

    if course_id is not None:
        try:
            for user in moodle_ws("core_enrol_get_enrolled_users", courseid=course_id):
                add(user)
        except MoodleError:
            pass
    try:
        result = moodle_ws(
            "core_message_message_search_users",
            userid=State.userid or 0, search=name.strip(),
            limitfrom=0, limitnum=30)
        for key in ("noncontacts", "contacts"):
            for user in result.get(key) or []:
                add(user)
    except MoodleError:
        pass
    if "@" in wanted:
        try:
            for user in moodle_ws("core_user_get_users_by_field",
                                  field="email", **{"values[0]": name.strip()}):
                add(user)
        except MoodleError:
            pass
    else:
        try:
            for user in moodle_ws("core_user_get_users_by_field",
                                  field="username", **{"values[0]": name.strip()}):
                add(user)
        except MoodleError:
            pass

    def score(user: dict) -> int:
        full = " ".join([user["firstname"], user["lastname"]]).casefold()
        if user["fullname"].casefold() == wanted or full == wanted:
            return 4
        if user["username"].casefold() == wanted or user["email"].casefold() == wanted:
            return 3
        if wanted in user["fullname"].casefold() or user["fullname"].casefold() in wanted:
            return 2
        if wanted in (user["firstname"] + " " + user["lastname"]).casefold():
            return 1
        return 0

    scored = [(score(u), u) for u in candidates]
    scored = [(s, u) for s, u in scored if s > 0]
    if not scored:
        raise ToolValidationError(
            "student_name",
            f"No Moodle user matching '{name}' was found"
            + (f" among the participants of course {course_id}." if course_id else ".")
            + " Pass the full name exactly as shown in Moodle.")
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best = scored[0][1]
    best["matches"] = [u["fullname"] for _s, u in scored[:10]]
    return best


def _ws_publication_files(module_id: int, userid: int) -> dict:
    """All submission files of one user in a publication activity (wstoken only).

    mod_publication stores each user's uploaded files in the module context,
    component 'mod_publication', filearea 'attachment', itemid = userid. The
    listing is permission-checked by Moodle: a student sees their own files
    and other users' approved/published files."""
    course_id, module = _ws_publication_module(module_id)
    context_id = int(module.get("contextid") or 0)
    if not context_id:
        raise MoodleError(
            "core_files_get_files", "no_context",
            "The publication module has no context id in the course contents.")
    files = []
    for filearea, role in (("attachment", "submission"), ("intro", "intro")):
        try:
            result = moodle_ws(
                "core_files_get_files",
                contextid=context_id,
                component="mod_publication",
                filearea=filearea,
                itemid=userid if filearea == "attachment" else 0,
                filepath="/",
                filename="",
            )
        except MoodleError:
            continue
        items = result.get("files") if isinstance(result, dict) else result
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("filename") or "")
            if not name or name == "." or item.get("isdir"):
                continue
            raw_url = item.get("fileurl") or item.get("url")
            timemodified = item.get("timemodified")
            files.append({
                "name": name,
                "path": str(item.get("filepath") or "/") + name,
                # No token in the returned URL — the wstoken is injected only
                # at download time (_ws_download_bytes), so the secret never
                # leaks into tool results / LLM context (fixes #19).
                "url": _same_origin_url(str(raw_url)) if raw_url else None,
                "size_bytes": int(item.get("filesize") or 0),
                "mimetype": item.get("mimetype") or None,
                "modified": _iso_from_timestamp(timemodified)
                            if timemodified is not None else None,
                "author": item.get("author") or None,
                "uploaded_by_userid": item.get("userid"),
                "role": role,
            })
    return {
        "course_id": course_id,
        "module_id": module_id,
        "title": str(module.get("name") or ""),
        "contextid": context_id,
        "userid": userid,
        "file_count": len(files),
        "files": files,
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
        # core_files_get_files returns the download URL in "url"; accept the
        # "fileurl" spelling too so the code works across Moodle versions.
        file_url = item.get("url") or item.get("fileurl")
        timemodified = item.get("timemodified")
        entries.append({
            "name": name,
            "path": str(item.get("filepath") or dir_path) + name,
            "is_dir": is_dir,
            "size_bytes": 0 if is_dir else int(item.get("filesize") or 0),
            "modified": (_iso_from_timestamp(timemodified)
                         if timemodified is not None else None),
            "mimetype": item.get("mimetype") or None,
            # No token in the returned URL — the wstoken is injected only at
            # download time (_ws_download_bytes), so the secret never leaks
            # into tool results / LLM context (fixes #19).
            "url": (_same_origin_url(str(file_url))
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
        while chunk:
            try:
                text = chunk.decode("utf-8")
                break
            except UnicodeDecodeError:
                chunk = chunk[:-1]
        out.append(("" if first else " ") + text)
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
