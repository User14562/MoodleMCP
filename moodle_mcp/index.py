"""Fast local semantic index over the text of Moodle course files.

The index lives in ``Cache/index.sqlite3`` and
stores, per course file, its extracted text split into chunks plus a hashed
bag-of-words/bigram embedding per chunk (float32). Queries are answered with a
blend of cosine similarity (semantic-ish, works without any external model or
API key) and BM25 (keyword), aggregated per file.

Rebuilds are incremental: a file is only re-downloaded and re-embedded when its
fileurl/timemodified/size changed (or force=True), which makes repeated
build_index calls fast.
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import threading
import time
from array import array

from .paths import INDEX_DB, ensure_app_dirs
from .state import _LOGGER, _SEARCH_MAX_COURSES

_EMB_DIM = 1024
_CHUNK_CHARS = 1000
_CHUNK_OVERLAP = 150
_MAX_FILE_BYTES = 25_000_000
_MAX_FILES_PER_BUILD = 400

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

_LOCK = threading.Lock()


def _connect() -> sqlite3.Connection:
    ensure_app_dirs()
    conn = sqlite3.connect(str(INDEX_DB), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS files(
             fileurl TEXT PRIMARY KEY,
             course_id INTEGER, section_id TEXT, module_id TEXT,
             module_name TEXT, modtype TEXT, filename TEXT,
             mimetype TEXT, size_bytes INTEGER, timemodified INTEGER,
             chapter_id INTEGER, chapter_title TEXT,
             status TEXT, error TEXT, chars INTEGER, indexed_at REAL)""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS chunks(
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             fileurl TEXT NOT NULL, pos INTEGER NOT NULL,
             text TEXT NOT NULL, emb BLOB NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS chunks_fileurl ON chunks(fileurl)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS meta(
             key TEXT PRIMARY KEY, value TEXT)""")
    conn.commit()
    return conn


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.casefold())


def _embed(text: str) -> bytes:
    """Hashed unigram+bigram embedding, L2-normalized, as float32 bytes."""
    tokens = _tokenize(text)
    vec = array("f", [0.0]) * _EMB_DIM
    if not tokens:
        return vec.tobytes()

    def add(term: str, weight: float) -> None:
        digest = hashlib.blake2b(term.encode("utf-8"), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "little") % _EMB_DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[index] += sign * weight

    for token in tokens:
        add(token, 1.0)
    for i in range(len(tokens) - 1):
        add(tokens[i] + " " + tokens[i + 1], 0.5)
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    for i in range(_EMB_DIM):
        vec[i] /= norm
    return vec.tobytes()


def _chunk_text(text: str) -> list[str]:
    """Split text into overlapping chunks at whitespace boundaries."""
    text = text.strip()
    if len(text) <= _CHUNK_CHARS:
        return [text] if text else []
    chunks = []
    start = 0
    while start < len(text):
        end = min(len(text), start + _CHUNK_CHARS)
        if end < len(text):
            # back off to the last whitespace inside the window
            space = text.rfind(" ", start + _CHUNK_CHARS // 2, end)
            if space > start:
                end = space
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = max(end - _CHUNK_OVERLAP, start + 1)
    return chunks


def _dot(a: bytes, b: bytes) -> float:
    fa = array("f")
    fa.frombytes(a)
    fb = array("f")
    fb.frombytes(b)
    return sum(x * y for x, y in zip(fa, fb))


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def build_index(course_id: int | None = None, max_files: int = _MAX_FILES_PER_BUILD,
                force: bool = False) -> dict:
    """(Re)build the index for the enrolled courses (or one course).

    Incremental: unchanged files (same fileurl + timemodified + size) are
    skipped, so repeated runs are fast."""
    from .core import _iter_course_files, _ws_download_bytes, _ws_user_courses, extract_file_text

    if max_files < 1 or max_files > 5000:
        raise ValueError("max_files must be between 1 and 5000.")
    courses = _ws_user_courses()
    if course_id is not None:
        courses = [c for c in courses if c["id"] == course_id]
        if not courses:
            raise ValueError(f"Course {course_id} is not among your enrolled courses.")
    courses = courses[:_SEARCH_MAX_COURSES]

    stats = {"courses": len(courses), "files_seen": 0, "files_indexed": 0,
             "files_skipped": 0, "files_failed": 0, "chunks": 0, "force": force}
    started = time.time()
    with _LOCK:
        conn = _connect()
        try:
            for course in courses:
                if stats["files_seen"] >= max_files:
                    break
                try:
                    files = _iter_course_files(course)
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.warning("index: course %s failed: %s", course["id"], exc)
                    stats["files_failed"] += 1
                    continue
                for entry in files:
                    if stats["files_seen"] >= max_files:
                        break
                    stats["files_seen"] += 1
                    fileurl = entry["fileurl"]
                    size = entry.get("size_bytes")
                    timemodified = entry.get("timemodified")
                    row = conn.execute(
                        "SELECT size_bytes, timemodified, status FROM files WHERE fileurl=?",
                        (fileurl,)).fetchone()
                    if (not force and row and row[2] == "ok"
                            and row[0] == size and row[1] == timemodified):
                        stats["files_skipped"] += 1
                        continue
                    if isinstance(size, int) and size > _MAX_FILE_BYTES:
                        conn.execute(
                            "INSERT OR REPLACE INTO files(fileurl, course_id, section_id,"
                            " module_id, module_name, modtype, filename, mimetype,"
                            " size_bytes, timemodified, chapter_id, chapter_title, status,"
                            " error, chars, indexed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (fileurl, entry["course_id"], entry.get("section_id"),
                             entry.get("module_id"), entry.get("module_name"),
                             entry.get("modtype"), entry.get("filename"),
                             entry.get("mimetype"), size, timemodified,
                             entry.get("chapter_id"), entry.get("chapter_title"),
                             "skipped_size", "file too large", 0, time.time()))
                        conn.commit()
                        continue
                    try:
                        content, filename, _ct = _ws_download_bytes(
                            fileurl, max_bytes=_MAX_FILE_BYTES)
                        text = extract_file_text(content, filename)
                        chunks = _chunk_text(text)
                        conn.execute("DELETE FROM chunks WHERE fileurl=?", (fileurl,))
                        for pos, chunk in enumerate(chunks):
                            conn.execute(
                                "INSERT INTO chunks(fileurl, pos, text, emb) VALUES (?,?,?,?)",
                                (fileurl, pos, chunk, _embed(chunk)))
                        conn.execute(
                            "INSERT OR REPLACE INTO files(fileurl, course_id, section_id,"
                            " module_id, module_name, modtype, filename, mimetype,"
                            " size_bytes, timemodified, chapter_id, chapter_title, status,"
                            " error, chars, indexed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (fileurl, entry["course_id"], entry.get("section_id"),
                             entry.get("module_id"), entry.get("module_name"),
                             entry.get("modtype"), entry.get("filename"),
                             entry.get("mimetype"), size, timemodified,
                             entry.get("chapter_id"), entry.get("chapter_title"),
                             "ok", None, len(text), time.time()))
                        conn.commit()
                        stats["files_indexed"] += 1
                        stats["chunks"] += len(chunks)
                    except Exception as exc:  # noqa: BLE001
                        conn.execute(
                            "INSERT OR REPLACE INTO files(fileurl, course_id, section_id,"
                            " module_id, module_name, modtype, filename, mimetype,"
                            " size_bytes, timemodified, chapter_id, chapter_title, status,"
                            " error, chars, indexed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (fileurl, entry["course_id"], entry.get("section_id"),
                             entry.get("module_id"), entry.get("module_name"),
                             entry.get("modtype"), entry.get("filename"),
                             entry.get("mimetype"), size, timemodified,
                             entry.get("chapter_id"), entry.get("chapter_title"),
                             "error", str(exc)[:300], 0, time.time()))
                        conn.commit()
                        stats["files_failed"] += 1
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                         ("last_build", time.strftime("%Y-%m-%dT%H:%M:%S%z")))
            # Complete only when the run did not hit the max_files cap — an
            # incomplete index means files remain that search() must scan
            # directly.
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                ("build_complete", "1" if stats["files_seen"] < max_files else "0"))
            conn.commit()
        finally:
            conn.close()
    stats["seconds"] = round(time.time() - started, 2)
    _LOGGER.info("index build finished: %s", stats)
    return stats


def index_status() -> dict:
    """Counts and per-course coverage of the local index."""
    with _LOCK:
        conn = _connect()
        try:
            total = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            ok = conn.execute(
                "SELECT COUNT(*) FROM files WHERE status='ok'").fetchone()[0]
            err = conn.execute(
                "SELECT COUNT(*) FROM files WHERE status='error'").fetchone()[0]
            other = conn.execute(
                "SELECT COUNT(*) FROM files WHERE status NOT IN ('ok','error')"
            ).fetchone()[0]
            chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            per_course = conn.execute(
                "SELECT course_id, COUNT(*), SUM(status='ok') FROM files "
                "GROUP BY course_id ORDER BY course_id").fetchall()
            last_build = conn.execute(
                "SELECT value FROM meta WHERE key='last_build'").fetchone()
        finally:
            conn.close()
    return {
        "db_path": str(INDEX_DB),
        "files_total": total,
        "files_indexed": ok,
        "files_error": err,
        "files_other": other,
        "chunks": chunks,
        "last_build": last_build[0] if last_build else None,
        "courses": [{"course_id": c, "files": n, "indexed": i}
                    for c, n, i in per_course],
    }


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------

def _load_chunks(course_ids: list[int] | None):
    """Load (file meta, chunks) — optionally restricted to course ids."""
    conn = _connect()
    try:
        if course_ids:
            placeholders = ",".join("?" for _ in course_ids)
            files = conn.execute(
                f"SELECT fileurl, course_id, section_id, module_id, module_name,"
                f" modtype, filename, chapter_id, chapter_title FROM files "
                f"WHERE status='ok' AND course_id IN ({placeholders})",
                course_ids).fetchall()
            chunks = conn.execute(
                f"SELECT c.fileurl, c.pos, c.text, c.emb FROM chunks c "
                f"JOIN files f ON f.fileurl = c.fileurl "
                f"WHERE f.status='ok' AND f.course_id IN ({placeholders}) "
                f"ORDER BY c.fileurl, c.pos",
                course_ids).fetchall()
        else:
            files = conn.execute(
                "SELECT fileurl, course_id, section_id, module_id, module_name,"
                " modtype, filename, chapter_id, chapter_title FROM files "
                "WHERE status='ok'").fetchall()
            chunks = conn.execute(
                "SELECT fileurl, pos, text, emb FROM chunks ORDER BY fileurl, pos"
            ).fetchall()
    finally:
        conn.close()
    meta = {f[0]: {"course_id": f[1], "section_id": f[2], "module_id": f[3],
                   "module_name": f[4], "modtype": f[5], "filename": f[6],
                   "chapter_id": f[7], "chapter_title": f[8]} for f in files}
    return meta, chunks


def _bm25_scores(query_tokens: list[str], chunk_texts: list[str]) -> list[float]:
    """BM25 over the loaded chunks (Okapi BM25, k1=1.5, b=0.75)."""
    n = len(chunk_texts)
    if not n or not query_tokens:
        return [0.0] * n
    tokenized = [_tokenize(t) for t in chunk_texts]
    df: dict[str, int] = {}
    for toks in tokenized:
        for term in set(toks):
            df[term] = df.get(term, 0) + 1
    avgdl = sum(len(t) for t in tokenized) / n or 1.0
    k1, b = 1.5, 0.75
    scores = []
    for toks in tokenized:
        tf: dict[str, int] = {}
        for term in toks:
            tf[term] = tf.get(term, 0) + 1
        score = 0.0
        for term in query_tokens:
            if term not in tf:
                continue
            idf = math.log(1 + (n - df.get(term, 0) + 0.5) / (df.get(term, 0) + 0.5))
            score += idf * (tf[term] * (k1 + 1)) / (tf[term] + k1 * (1 - b + b * len(toks) / avgdl))
        scores.append(score)
    return scores


def _search_chunks(query: str, course_ids: list[int] | None, top_k: int,
                   min_score: float, semantic_weight: float):
    meta, chunks = _load_chunks(course_ids)
    if not chunks:
        return None, 0
    qemb = _embed(query)
    qtokens = _tokenize(query)
    bm25 = _bm25_scores(qtokens, [c[2] for c in chunks])
    max_bm25 = max(bm25) or 1.0
    best_per_file: dict[str, dict] = {}
    for (fileurl, pos, text, emb), bm in zip(chunks, bm25):
        cos = _dot(qemb, emb)
        score = semantic_weight * cos + (1 - semantic_weight) * (bm / max_bm25)
        if score < min_score:
            continue
        current = best_per_file.get(fileurl)
        if current is None or score > current["score"]:
            best_per_file[fileurl] = {
                "fileurl": fileurl, "chunk_pos": pos, "score": round(score, 4),
                "cosine": round(cos, 4), "bm25": round(bm, 4),
                "snippet": " ".join(text.split())[:300],
                **meta[fileurl],
            }
    ranked = sorted(best_per_file.values(), key=lambda r: r["score"], reverse=True)
    return ranked[:top_k], len(chunks)


def semantic_search(query: str, course_id: int | None = None, top_k: int = 10,
                    min_score: float = 0.05) -> dict:
    """Semantic (embedding cosine + BM25) search over the indexed file text."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must not be empty.")
    if top_k < 1 or top_k > 100:
        raise ValueError("top_k must be between 1 and 100.")
    course_ids = [course_id] if course_id is not None else None
    results, n_chunks = _search_chunks(query.strip(), course_ids, top_k,
                                       min_score, semantic_weight=0.65)
    if results is None:
        return {"query": query, "indexed_chunks": 0,
                "hint": "The index is empty — call build_index first, or use "
                        "search(include_file_content=true), which builds a "
                        "bounded index automatically on first use.",
                "results": []}
    return {
        "query": query,
        "course_scope": course_id if course_id is not None else "all indexed courses",
        "indexed_chunks": n_chunks,
        "match_count": len(results),
        "results": [{
            "course_id": r["course_id"], "module_id": r["module_id"],
            "module_name": r["module_name"], "modtype": r["modtype"],
            "file_name": r["filename"], "chapter_id": r["chapter_id"],
            "chapter_title": r["chapter_title"], "file_url": r["fileurl"],
            "score": r["score"], "cosine": r["cosine"], "bm25": r["bm25"],
            "snippet": r["snippet"],
        } for r in results],
    }


def keyword_content_search(needle: str, course_ids: list[int] | None,
                           max_results: int,
                           tokens: list[str] | None = None) -> list[dict] | None:
    """BM25-only search over the indexed file text, shaped like _ws_search
    results (match='file_content'). Returns None when the index is empty so
    the caller can fall back to a direct scan."""
    meta, chunks = _load_chunks(course_ids)
    if not chunks:
        return None
    qtokens = _tokenize(needle)
    if tokens is None:
        tokens = qtokens
    texts = [c[2] for c in chunks]
    bm25 = _bm25_scores(qtokens, texts)
    needle_folded = needle.casefold()
    # Substring bonus per query token: German compounds ("Formel" inside
    # "Formelbuchstaben") would not match as whole tokens.
    best_per_file: dict[str, dict] = {}
    for (fileurl, pos, text, emb), bm in zip(chunks, bm25):
        folded = text.casefold()
        sub = 0.0
        anchor = -1
        if len(needle_folded) >= 3 and needle_folded in folded:
            sub += 2.0
            anchor = folded.find(needle_folded)
        for token in tokens:
            if len(token) >= 3 and token in folded:
                sub += 1.5
                token_pos = folded.find(token)
                if anchor < 0 or token_pos < anchor:
                    anchor = token_pos
        bm = bm + sub
        if bm <= 0:
            continue
        current = best_per_file.get(fileurl)
        if current is None or bm > current["bm25"]:
            m = meta[fileurl]
            if anchor >= 0:
                start = max(0, anchor - 60)
                snippet = ("..." if start > 0 else "") + " ".join(
                    text[start:anchor + 180].split()) + "..."
            else:
                snippet = " ".join(text.split())[:300]
            best_per_file[fileurl] = {
                "course_id": m["course_id"], "course_name": None,
                "section_id": m["section_id"], "section_title": None,
                "module_id": m["module_id"], "module_name": m["module_name"],
                "modtype": m["modtype"],
                "file_name": m["filename"], "file_url": fileurl,
                "match": "file_content", "bm25": round(bm, 4),
                "snippet": snippet,
            }
    ranked = sorted(best_per_file.values(), key=lambda r: r["bm25"], reverse=True)
    return ranked[:max_results]


def index_scope_stats(course_ids: list[int] | None) -> dict:
    """Coverage of the index for the given courses (None = all courses)."""
    with _LOCK:
        conn = _connect()
        try:
            if course_ids:
                placeholders = ",".join("?" for _ in course_ids)
                ok = conn.execute(
                    f"SELECT COUNT(*) FROM files WHERE status='ok' "
                    f"AND course_id IN ({placeholders})", course_ids).fetchone()[0]
                total = conn.execute(
                    f"SELECT COUNT(*) FROM files WHERE course_id IN ({placeholders})",
                    course_ids).fetchone()[0]
                chunks = conn.execute(
                    f"SELECT COUNT(*) FROM chunks c JOIN files f ON f.fileurl=c.fileurl "
                    f"WHERE f.status='ok' AND f.course_id IN ({placeholders})",
                    course_ids).fetchone()[0]
            else:
                ok = conn.execute(
                    "SELECT COUNT(*) FROM files WHERE status='ok'").fetchone()[0]
                total = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                chunks = conn.execute(
                    "SELECT COUNT(*) FROM chunks c JOIN files f ON f.fileurl=c.fileurl "
                    "WHERE f.status='ok'").fetchone()[0]
            complete = conn.execute(
                "SELECT value FROM meta WHERE key='build_complete'").fetchone()
            last_build = conn.execute(
                "SELECT value FROM meta WHERE key='last_build'").fetchone()
        finally:
            conn.close()
    return {
        "files_ok": ok,
        "files_total": total,
        "chunks": chunks,
        "build_complete": bool(complete and complete[0] == "1"),
        "last_build": last_build[0] if last_build else None,
    }


def index_indexed_fileurls(course_ids: list[int] | None) -> set[str]:
    """fileurls of all successfully indexed files in the scope (None = all)."""
    conn = _connect()
    try:
        if course_ids:
            placeholders = ",".join("?" for _ in course_ids)
            rows = conn.execute(
                f"SELECT fileurl FROM files WHERE status='ok' "
                f"AND course_id IN ({placeholders})", course_ids).fetchall()
        else:
            rows = conn.execute(
                "SELECT fileurl FROM files WHERE status='ok'").fetchall()
    finally:
        conn.close()
    return {row[0] for row in rows}


def semantic_file_search(query: str, course_ids: list[int] | None, top_k: int,
                         min_score: float = 0.05) -> list[dict]:
    """Embedding-cosine + BM25 search over the index, shaped like
    keyword_content_search results (match='file_content'). Returns [] when the
    index is empty."""
    ranked, _n_chunks = _search_chunks(query, course_ids, top_k, min_score,
                                       semantic_weight=0.65)
    if ranked is None:
        return []
    return [{
        "course_id": r["course_id"], "course_name": None,
        "section_id": r["section_id"], "section_title": None,
        "module_id": r["module_id"], "module_name": r["module_name"],
        "modtype": r["modtype"],
        "file_name": r["filename"], "file_url": r["fileurl"],
        "match": "file_content", "score": r["score"],
        "cosine": r["cosine"], "bm25": r["bm25"],
        "snippet": r["snippet"],
    } for r in ranked]
