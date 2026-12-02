"""My files (private area) tools — list, storage, upload, remove.

Tools: list_my_files, my_files_storage, upload_my_file, remove_my_file.
"""

from __future__ import annotations

import json
import os
import re

from ..core import (
    _logged_tool,
    _normalize_my_files_path,
    _ws_private_files_listing,
    _ws_my_files_storage,
    _ws_upload_my_file,
    _ws_remove_my_file,
)
from ..state import _MY_FILES_MAX_UPLOAD_BYTES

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
