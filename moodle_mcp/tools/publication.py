"""Publication tools — mod_publication (modtype_publication), read-only.

Tools: list_publications, get_publication_files, list_publication_submitters.

mod_publication ("Student folder") stores each user's submitted files in the
module context, component 'mod_publication', filearea 'attachment', with
itemid = the user's id. Those files are listed via core_files_get_files and
downloaded via their pluginfile URL with the wstoken. Moodle's permission
checks apply: a student sees their own files and other users' approved
(published) files.

The plugin exposes NO web service for saving submissions (only
mod_publication_get_onlinetextpreview exists, and it is not in the mobile
service), so uploads cannot be done via the wstoken — there is no
upload_publication_file tool. Students upload in the Moodle web UI.
"""

from __future__ import annotations

import json

from ..core import (
    _logged_tool,
    _positive_integer,
    _resolve_user_by_name,
    _ws_publication_files,
    _ws_publication_module,
    _ws_sections,
    _ws_user_courses,
)
from ..state import State, _SEARCH_MAX_COURSES, MoodleError


def _register_publication_tools(server) -> None:
    """Register Moodle publication (mod_publication) tools."""

    @server.tool()
    @_logged_tool("list_publications")
    def list_publications(course_id: int | None = None) -> str:
        """List all publication activities (modtype 'publication') in your courses.

        Arguments:
            course_id: OPTIONAL numeric course id from list_courses; omit to scan
                       all enrolled courses.

        Returns JSON: {"publication_count":…, "publications": [
        {"course_id":…, "course_name":…, "module_id":…, "name":…,
         "contextid":…, "url":…}, …]}. Pass a module_id to get_publication_files."""
        try:
            if course_id is not None:
                course_id = _positive_integer(course_id, "course_id")
            courses = _ws_user_courses()
            if course_id is not None:
                courses = [c for c in courses if c["id"] == course_id]
            publications = []
            for course in courses[:_SEARCH_MAX_COURSES]:
                for section in _ws_sections(course["id"]):
                    for module in section["modules"]:
                        if isinstance(module, dict) and module.get("modname") == "publication":
                            publications.append({
                                "course_id": course["id"],
                                "course_name": course["name"],
                                "section_id": section["id"],
                                "section_title": section["title"],
                                "module_id": str(module.get("id") or ""),
                                "name": str(module.get("name") or ""),
                                "contextid": module.get("contextid"),
                                "url": str(module.get("url") or ""),
                            })
            return json.dumps({
                "publication_count": len(publications),
                "publications": publications,
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("get_publication_files")
    def get_publication_files(module_id: int, student_name: str) -> str:
        """Read one student's submission files (with full file info) in a publication.

        Arguments:
            module_id:    numeric course_module_id of the publication activity
                          (from list_section_files / list_publications) — pass the
                          id, never a URL.
            student_name: REQUIRED — the student's full name as shown in Moodle
                          (e.g. "Max Mustermann"). It is resolved to the Moodle
                          user id first; only then are that user's files listed.

        Returns JSON: {"module_id":…, "title":…, "course_id":…,
        "student": {"id":…, "fullname":…, "username":…, "matches": […]},
        "file_count":…, "files": [{"name":…, "url":… (download with
        download_file(url=...)), "size_bytes":…, "mimetype":…, "modified":…,
        "author":…, "role": "submission"|"intro"}, …]}.
        Moodle's permissions apply: you see the student's files when you are
        that student or when they are approved/published (or you are a teacher)."""
        try:
            module_id = _positive_integer(module_id, "module_id")
            course_id, _module = _ws_publication_module(module_id)
            student = _resolve_user_by_name(student_name, course_id)
            data = _ws_publication_files(module_id, student["id"])
            data["student"] = {
                "id": student["id"],
                "fullname": student["fullname"],
                "username": student["username"],
                "email": student["email"],
                "matches": student.get("matches", []),
            }
            return json.dumps(data, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("list_publication_submitters")
    def list_publication_submitters(module_id: int, max_users: int = 100) -> str:
        """List all users who have files in a publication activity, with file counts.

        Probes every participant of the publication's course (bounded by
        max_users; falls back to the message user directory when the course
        participant list is not visible). Your own entry is always included.

        Arguments:
            module_id: numeric course_module_id of the publication activity.
            max_users: maximum number of users probed (1-200).

        Returns JSON: {"module_id":…, "title":…, "course_id":…,
        "probed_users":…, "submitters": [{"userid":…, "fullname":…,
        "file_count":…}, …]}. Use get_publication_files(module_id, student_name)
        to get the actual files of one of them."""
        try:
            module_id = _positive_integer(module_id, "module_id")
            if max_users < 1 or max_users > 200:
                raise ValueError("max_users must be between 1 and 200.")
            course_id, _module = _ws_publication_module(module_id)
            users: dict[int, str] = {}
            try:
                for user in _enrolled_users(course_id):
                    users[int(user["id"])] = str(user.get("fullname") or "")
            except MoodleError:
                pass
            if not users:
                # Course participant list not visible — use the message directory.
                for letter in ("a", "e", "i", "o", "u", "s", "m", "l", "r", "n"):
                    try:
                        from ..core import moodle_ws
                        result = moodle_ws(
                            "core_message_message_search_users",
                            userid=State.userid or 0, search=letter,
                            limitfrom=0, limitnum=100)
                        for key in ("noncontacts", "contacts"):
                            for user in result.get(key) or []:
                                users[int(user["id"])] = str(user.get("fullname") or "")
                    except MoodleError:
                        break
            if State.userid:
                users.setdefault(State.userid, State.token_user or "you")
            submitters = []
            probed = 0
            for userid, fullname in list(users.items())[:max(1, max_users)]:
                probed += 1
                try:
                    data = _ws_publication_files(module_id, userid)
                except MoodleError:
                    continue
                if data["file_count"]:
                    submitters.append({
                        "userid": userid,
                        "fullname": fullname,
                        "file_count": data["file_count"],
                    })
            submitters.sort(key=lambda s: s["fullname"].casefold())
            return json.dumps({
                "module_id": module_id,
                "title": str(_module.get("name") or ""),
                "course_id": course_id,
                "probed_users": probed,
                "submitter_count": len(submitters),
                "submitters": submitters,
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)



def _enrolled_users(course_id: int) -> list[dict]:
    from ..core import moodle_ws
    result = moodle_ws("core_enrol_get_enrolled_users", courseid=course_id)
    if not isinstance(result, list):
        raise MoodleError("core_enrol_get_enrolled_users", "invalid_response",
                          "Unexpected participant list.")
    return [u for u in result if isinstance(u, dict) and u.get("id")]
