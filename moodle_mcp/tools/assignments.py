"""Assignment tools — details, status, file upload.

Tools: get_assignment_details, upload_assignment_file.
"""

from __future__ import annotations

import json
import os
import re

from ..core import (
    _logged_tool,
    _positive_integer,
    _ws_assignment_details,
    _ws_upload_assignment_file,
)
from ..state import _MY_FILES_MAX_UPLOAD_BYTES


def _register_assignment_tools(server) -> None:
    """Register assignment detail and upload tools."""

    @server.tool()
    @_logged_tool("get_assignment_details")
    def get_assignment_details(module_id: int) -> str:
        """Read a Moodle assignment's instructions, visible status, files and rubric.

        The module_id is the numeric course-module id from list_section_files
        ('course_module_id') — pass the id, never a URL. Results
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

