"""Semantic index tools — build, status, semantic search over course file text.

Tools: build_index, index_status, semantic_search.
"""

from __future__ import annotations

import json

from ..core import _logged_tool, _positive_integer
from ..index import build_index as _build_index
from ..index import index_status as _index_status
from ..index import semantic_search as _semantic_search


def _register_index_tools(server) -> None:
    """Register the local semantic-index tools."""

    @server.tool()
    @_logged_tool("build_index")
    def build_index(course_id: int | None = None, max_files: int = 400,
                         force: bool = False) -> str:
        """Build/update the local semantic index of your course files.

        Downloads the files of your courses (text is extracted from PDF, DOCX,
        PPTX, XLSX, ODT, HTML, TXT, images via OCR, …), splits the text into
        chunks and stores hashed embeddings + full text in a local SQLite index
        (~/.moodle_mcp_index.sqlite3). The index is what makes search() with
        include_file_content and semantic_search() fast.

        Repeated runs are incremental: unchanged files are skipped.

        Arguments:
            course_id: OPTIONAL numeric course id from list_courses; omit to index
                       all enrolled courses.
            max_files: OPTIONAL maximum number of files processed in this run
                       (1-5000, default 400).
            force:     when true, re-download and re-index every file even if
                       unchanged.

        Returns JSON stats: {"courses":…, "files_seen":…, "files_indexed":…,
        "files_skipped":…, "files_failed":…, "chunks":…, "seconds":…}."""
        try:
            if course_id is not None:
                course_id = _positive_integer(course_id, "course_id")
            return json.dumps(
                _build_index(course_id, max_files=max_files, force=force),
                ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("index_status")
    def index_status() -> str:
        """Show the state of the local semantic index: file/chunk counts,
        per-course coverage, last build time and the database path."""
        try:
            return json.dumps(_index_status(), ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("semantic_search")
    def semantic_search(query: str, course_id: int | None = None,
                             top_k: int = 10, min_score: float = 0.05) -> str:
        """Semantic search over the indexed text of your course files.

        Scores every indexed chunk with a blend of embedding cosine similarity
        (hashed bag-of-words/bigrams — local, no external API) and BM25, then
        aggregates the best chunk per file.

        Arguments:
            query:     natural-language query, e.g. "Was steht zur Binomialverteilung?"
            course_id: OPTIONAL numeric course id to restrict the search.
            top_k:     maximum number of files returned (1-100).
            min_score: minimum combined score (0-1, default 0.05).

        Call build_index first. Returns JSON: {"query":…, "indexed_chunks":…,
        "results": [{"course_id":…, "module_id":…, "module_name":…,
        "modtype":…, "file_name":…, "file_url":…, "score":…, "cosine":…,
        "bm25":…, "snippet":…}, …]}. Open a hit with download_file /
        read_file_text via its file_url or module_id."""
        try:
            if course_id is not None:
                course_id = _positive_integer(course_id, "course_id")
            return json.dumps(
                _semantic_search(query, course_id=course_id, top_k=top_k,
                                   min_score=min_score),
                ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
