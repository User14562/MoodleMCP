"""Course browsing tools — list courses, sections, files, and search.

Tools: list_courses, list_course_sections, list_section_files, search.
"""

from __future__ import annotations

import json

from ..core import (
    _logged_tool,
    _positive_integer,
    _ws_user_courses,
    _ws_course_sections,
    _ws_sections,
    _ws_module_entry,
    _ws_search,
)
from ..state import _SEARCH_MAX_RESULTS, ToolValidationError


def _register_course_tools(server) -> None:
    """Register course browsing and search tools."""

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
        to see the files inside them. Activity modules (e.g. modtype='quiz' or
        'chat') may include an 'instance' field: that is the activity's instance
        id (quiz id, chat id, …) used by the corresponding activity tools such
        as quiz_info or chat_login — pass that, not the course_module_id."""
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
    @_logged_tool("search")
    def search(query: str, course_id: int | None = None,
               max_results: int = 50, include_file_content: bool = False,
               max_files: int = 25) -> str:
        """Search your Moodle courses for a text (case-insensitive).

        Searches course names, section titles and summaries, activity names and
        descriptions, and file names inside course activities/folders of your
        enrolled courses. With include_file_content=true it also searches the
        TEXT INSIDE the files (PDF, DOC, DOCX, PPTX, XLSX, ODT, HTML, TXT, …) —
        the GLOBAL content search: the local semantic index is used
        automatically (a bounded index is built on first use when the index is
        empty; keyword-BM25 and embedding-cosine hits are merged), and only
        files the index does not cover yet are downloaded and scanned directly
        (bounded by max_files). The result's 'file_content_info' shows whether
        the index was used, how many chunks it holds and how many files were
        scanned.

        Arguments:
            query:                the text to look for (required, not empty).
                                  Several words are combined with AND: every word
                                  must occur in the matched text (case-insensitive,
                                  substrings count — "Formel" also matches
                                  "Formelsammlung"). An exact phrase match ranks
                                  higher. Prefer 2-4 specific keywords over long
                                  sentences.
            course_id:            OPTIONAL numeric course id from list_courses to
                                  restrict the search to one course; omit to search
                                  all your courses. Narrowing to one course is
                                  much faster when you already know the course.
            max_results:          OPTIONAL maximum number of matches returned (1-200).
            include_file_content: OPTIONAL, default false — also match inside the
                                  extracted text of course files.
            max_files:            OPTIONAL, only with include_file_content — maximum
                                  number of not-yet-indexed files scanned directly
                                  (1-100).

        Returns a JSON object with 'results', ranked best-first: activity and
        file-name hits come before course/section names, descriptions and file
        content; exact-phrase matches come before token matches. Each match has
        course_id, course_name, section_id, section_title, module_id
        (course_module_id), module_name, modtype, 'match' (course_name /
        section_title / section_summary / activity_name / activity_description
        / file_name / file_content), 'file_name'/'file_url' for file hits, and
        a text 'snippet' around the match. Use module_id with download_file /
        read_file_text / list_folder_files — or file_url with download_file —
        to open a matched file. Repeated searches are fast: the course
        structure is cached briefly on the server. semantic_search() queries
        the index with embeddings for meaning-based matches."""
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
            if (isinstance(max_files, bool) or not isinstance(max_files, int)
                    or max_files < 1 or max_files > 100):
                raise ToolValidationError(
                    "max_files", "Must be an integer between 1 and 100.")
            return json.dumps(
                _ws_search(query.strip(), course_id, max_results,
                           include_file_content=bool(include_file_content),
                           max_files=max_files),
                ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)


