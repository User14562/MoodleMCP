"""Book tools — mod_book (modtype_book): chapters, chapter text, book search.

Tools: list_books, list_book_chapters, get_book_chapter, search_book.

Moodle exposes book chapters through core_course_get_contents: each book module
carries a 'structure' content entry (the table of contents as JSON) plus one
file entry per chapter (filepath '/<chapterid>/', a pluginfile URL that is
downloadable with the wstoken).
"""

from __future__ import annotations

import json

from ..core import (
    _book_chapters,
    _book_chapter_fileurl,
    _html_text,
    _images_in,
    _logged_tool,
    _positive_integer,
    _search_snippet,
    _ws_download_text,
    _ws_module_of_type,
    _ws_sections,
    _ws_user_courses,
)
from ..state import _SEARCH_MAX_COURSES
from bs4 import BeautifulSoup

_BOOK_MAX_CHAPTERS = 500


def _register_book_tools(server) -> None:
    """Register Moodle book (mod_book) tools."""

    @server.tool()
    @_logged_tool("list_books")
    def list_books(course_id: int | None = None) -> str:
        """List all book activities (modtype 'book') in your courses (or one course).

        Arguments:
            course_id: OPTIONAL numeric course id from list_courses; omit to scan
                       all enrolled courses.

        Returns JSON: [{"course_id":…, "course_name":…, "module_id":…,
        "name":…, "chapter_count":…}, …]. Pass a module_id to
        list_book_chapters / search_book."""
        try:
            if course_id is not None:
                course_id = _positive_integer(course_id, "course_id")
            courses = _ws_user_courses()
            if course_id is not None:
                courses = [c for c in courses if c["id"] == course_id]
            books = []
            for course in courses[:_SEARCH_MAX_COURSES]:
                for section in _ws_sections(course["id"]):
                    for module in section["modules"]:
                        if isinstance(module, dict) and module.get("modname") == "book":
                            chapters = _book_chapters(module)
                            books.append({
                                "course_id": course["id"],
                                "course_name": course["name"],
                                "section_id": section["id"],
                                "section_title": section["title"],
                                "module_id": str(module.get("id") or ""),
                                "name": str(module.get("name") or ""),
                                "chapter_count": len(chapters),
                            })
            return json.dumps({"book_count": len(books), "books": books},
                              ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("list_book_chapters")
    def list_book_chapters(module_id: int) -> str:
        """List the chapters (table of contents) of a book activity.

        Arguments:
            module_id: numeric course_module_id of a book (modtype 'book'), e.g.
                       from list_section_files or list_books — pass the id, never a URL.

        Returns JSON: {"module_id":…, "book":…, "course_id":…,
        "chapters": [{"chapter_id":…, "title":…, "level":…, "hidden":…}, …]}.
        Pass a chapter_id to get_book_chapter."""
        try:
            module_id = _positive_integer(module_id, "module_id")
            course_id, module = _ws_module_of_type(module_id, "book")
            chapters = _book_chapters(module)
            return json.dumps({
                "module_id": module_id,
                "book": str(module.get("name") or ""),
                "course_id": course_id,
                "chapter_count": len(chapters),
                "chapters": chapters,
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("get_book_chapter")
    def get_book_chapter(module_id: int, chapter_id: int,
                         max_chars: int = 100000) -> str:
        """Read one chapter of a book activity as text.

        Arguments:
            module_id:   numeric course_module_id of the book (from list_books /
                         list_section_files) — pass the id, never a URL.
            chapter_id:  numeric chapter id from list_book_chapters.
            max_chars:   maximum characters returned (1-100000).

        Returns JSON: {"module_id":…, "chapter_id":…, "title":…,
        "characters":…, "text":…, "truncated":…, "images":[…]}.
        The chapter HTML is downloaded via its pluginfile URL (wstoken) and
        converted to readable text."""
        try:
            module_id = _positive_integer(module_id, "module_id")
            chapter_id = _positive_integer(chapter_id, "chapter_id")
            if max_chars < 1 or max_chars > 100000:
                raise ValueError("max_chars must be between 1 and 100000.")
            _course_id, module = _ws_module_of_type(module_id, "book")
            file_url = _book_chapter_fileurl(module, chapter_id)
            if not file_url:
                chapters = _book_chapters(module)
                raise ValueError(
                    f"Chapter {chapter_id} not found in this book "
                    f"(available: {[c['chapter_id'] for c in chapters]}).")
            title = next((c["title"] for c in _book_chapters(module)
                          if c["chapter_id"] == chapter_id), "")
            html, _filename = _ws_download_text(file_url)
            text = _html_text(html)
            images = _images_in(BeautifulSoup(html, "html.parser"))
            return json.dumps({
                "module_id": module_id,
                "book": str(module.get("name") or ""),
                "chapter_id": chapter_id,
                "title": title,
                "characters": len(text),
                "text": text[:max_chars],
                "truncated": len(text) > max_chars,
                "images": images,
            }, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("search_book")
    def search_book(module_id: int, query: str, max_results: int = 30) -> str:
        """Search the full text of all chapters of a book activity.

        Arguments:
            module_id:   numeric course_module_id of the book.
            query:       text to look for (case-insensitive).
            max_results: maximum number of matches (1-200).

        Downloads each chapter (bounded by 500 chapters), extracts its text and
        returns matches: [{"chapter_id":…, "title":…, "snippet":…}, …]. Use
        get_book_chapter(module_id, chapter_id) to read a full chapter."""
        try:
            module_id = _positive_integer(module_id, "module_id")
            if not isinstance(query, str) or not query.strip():
                raise ValueError("query must not be empty.")
            if max_results < 1 or max_results > 200:
                raise ValueError("max_results must be between 1 and 200.")
            needle = query.strip().casefold()
            _course_id, module = _ws_module_of_type(module_id, "book")
            chapters = _book_chapters(module)[:_BOOK_MAX_CHAPTERS]
            results = []
            for chapter in chapters:
                if len(results) >= max_results:
                    break
                file_url = _book_chapter_fileurl(module, chapter["chapter_id"])
                if not file_url:
                    continue
                try:
                    html, _filename = _ws_download_text(file_url)
                except Exception:  # noqa: BLE001 - unreadable chapter is skipped
                    continue
                text = _html_text(html)
                if needle in text.casefold():
                    results.append({
                        "chapter_id": chapter["chapter_id"],
                        "title": chapter["title"],
                        "hidden": chapter["hidden"],
                        "snippet": _search_snippet(text, needle),
                    })
            return json.dumps({
                "module_id": module_id,
                "book": str(module.get("name") or ""),
                "query": query,
                "chapters_scanned": len(chapters),
                "match_count": len(results),
                "results": results,
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
