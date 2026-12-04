"""Assignment tools — details, status, file/link upload.

Tools: get_assignment_details, upload_assignment_file.
"""

from __future__ import annotations

import json
import os
import re
import tempfile

from ..core import (
    _logged_tool,
    _positive_integer,
    _ws_assignment_details,
    _ws_upload_assignment_file,
    build_link_html,
    link_html_filename,
)
from ..paths import CACHE_DIR, ensure_app_dirs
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
        file_path: str = "",
        url: str = "",
        replace_existing: bool = False,
        submit_for_grading: bool = False,
    ) -> str:
        """Upload a file — or a LINK — to a Moodle assignment via the web-service
        token (REST only — no session cookie needed).

        Pass exactly one of file_path / url:
          - file_path: path of a local file to upload (max 50 MB).
          - url: an absolute http(s) URL to submit as the assignment. The server
            automatically converts it into a small HTML file that opens the link
            (meta refresh + JS redirect + clickable fallback link, e.g.
            'link-example-com.html') and uploads THAT file as the submission.

        By default the submission is saved as a DRAFT only. With
        submit_for_grading=true it is additionally submitted for grading via
        mod_assign_submit_for_grading (this accepts the assignment's submission
        statement for the logged-in user; Moodle then locks the submission
        against further edits until a teacher reverts it).

        Arguments:
            module_id:          numeric course-module id ('course_module_id') from
                                the listing tools — pass the id, never a URL.
            file_path:          local file to upload (max 50 MB) — or use url.
            url:                http(s) link to submit (converted to HTML) — or use
                                file_path.
            replace_existing:   when true, replaces the existing submitted file list.
            submit_for_grading: when true, submits the draft for grading after saving.

        Existing submitted files are preserved unless replace_existing is true."""
        tmp_dir = None
        try:
            module_id = _positive_integer(module_id, "module_id")
            if bool(file_path) == bool(url):
                raise ValueError(
                    "Pass exactly one of 'file_path' (a local file) or 'url' "
                    "(a link to submit).")
            link_url = ""
            if url:
                from ..core import validate_http_url
                link_url = validate_http_url(url, "url")
                html = build_link_html(link_url, title=link_url)
                ensure_app_dirs()
                tmp_dir = tempfile.TemporaryDirectory(
                    prefix="moodle-link-", dir=str(CACHE_DIR))
                local_path = os.path.join(
                    tmp_dir.name, link_html_filename(link_url))
                with open(local_path, "w", encoding="utf-8") as handle:
                    handle.write(html)
            else:
                local_path = os.path.abspath(os.path.expanduser(file_path))
            if not os.path.isfile(local_path):
                raise ValueError("file_path must point to an existing regular file.")
            file_size = os.path.getsize(local_path)
            if not file_size:
                raise ValueError("The selected file is empty.")
            if file_size > 50_000_000:
                raise ValueError("Files larger than 50 MB cannot be uploaded.")
            result = json.loads(_ws_upload_assignment_file(
                module_id, local_path, file_size, replace_existing,
                submit_for_grading=bool(submit_for_grading)))
            if link_url:
                result["submitted"] = "link"
                result["link_url"] = link_url
                result["generated_file"] = os.path.basename(local_path)
                result["note"] = ("The link was converted to an HTML file that "
                                  "opens the URL automatically; that HTML file was "
                                  "uploaded as the submission.")
            return json.dumps(result, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
        finally:
            if tmp_dir is not None:
                tmp_dir.cleanup()

