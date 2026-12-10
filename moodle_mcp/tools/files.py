"""File tools — download, list folder contents, extract text.

Tools: download_file, list_folder_files, read_file_text.
"""

from __future__ import annotations

import json
import os
import re

from ..core import (
    _logged_tool,
    _positive_integer,
    _ws_folder_files,
    _ws_resolve_file_url,
    _ws_download_bytes,
    convert_to_pdf,
    extract_file_text,
    _human_bytes,
)


def _register_file_tools(server) -> None:
    """Register file download, folder listing and text extraction tools."""

    @server.tool()
    @_logged_tool("download_file")
    def download_file(url: str = "", save_dir: str = "", filename: str = "",
                      module_id: int | None = None) -> str:
        """Download a file from Moodle and save it to disk.

        Arguments:
            module_id: PREFERRED — the numeric course_module_id of the activity,
                     exactly as returned by list_section_files
                     (field 'course_module_id'). Pass the id, not a URL.
            url:      alternative for files listed by list_folder_files: their
                     pluginfile.php 'url' (a module link like
                     /mod/resource/view.php?id=46719 also works). Must be an
                     HTTPS URL on the configured Moodle site. Only use urls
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
    @_logged_tool("read_file_text")
    def read_file_text(url: str = "", max_chars: int = 30000,
                       module_id: int | None = None) -> str:
        """Download a Moodle file in memory and extract its readable text.

        Arguments:
            module_id: PREFERRED — numeric course_module_id from list_section_files
                     (pass the id, not a URL).
            url:      alternative file url from list_folder_files (must belong to
                     the configured Moodle site).
            max_chars: maximum number of characters returned (1-100000).

        Supports text, CSV, JSON, HTML, DOC, DOCX, PPTX, XLSX and ODT. PDFs are read
        with pypdf; scanned PDFs without a text layer are OCR'd automatically
        at 300 dpi (needs pymupdf; OCR via the Tesseract engine when installed,
        otherwise via pure-Python EasyOCR — 'pip install easyocr torch', models
        download on first use). Images are OCR'd the same way.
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
    @_logged_tool("convert_file_to_pdf")
    def convert_file_to_pdf(url: str = "", save_dir: str = "", filename: str = "",
                            module_id: int | None = None) -> str:
        """Download a Moodle file and convert it to PDF, saved to disk.

        DOCX (and DOC, ODT, PPTX, XLSX, HTML, TXT, …) are converted with
        LibreOffice headless (soffice) when it is installed; on Windows with
        Microsoft Word, docx2pdf is used as a fallback for .docx. A .pdf input
        is saved as-is (no conversion needed).

        Arguments:
            module_id: PREFERRED — numeric course_module_id from list_section_files
                     (pass the id, not a URL).
            url:      alternative file url from list_folder_files (must belong to
                     the configured Moodle site).
            save_dir: OPTIONAL directory where the PDF is saved. Created if it does
                     not exist. Defaults to the server's current working directory.
            filename: OPTIONAL custom name for the PDF ('.pdf' is appended when
                     missing).

        Returns JSON on success, e.g.:
            {"saved_to": "…/file.pdf", "bytes": 812345, "converted": true,
             "source": "file.docx"}
        Read the PDF's text afterwards with read_file_text(module_id=...).
        On failure returns {"error": "..."} — e.g. when no converter is
        installed for the file type."""
        try:
            content, source_name, _content_type = _ws_download_bytes(
                url, module_id=module_id, max_bytes=500_000_000)
            directory = save_dir if save_dir else "."
            result = convert_to_pdf(content, source_name, directory)
            if filename:
                name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
                if not name.lower().endswith(".pdf"):
                    name += ".pdf"
                target = os.path.join(directory, name)
                if os.path.abspath(target) != os.path.abspath(result["saved_to"]):
                    os.replace(result["saved_to"], target)
                    result["saved_to"] = target
                    result["bytes"] = os.path.getsize(target)
            return json.dumps(result, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

