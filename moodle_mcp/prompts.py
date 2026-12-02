"""MCP prompt templates — reusable workflows the client can invoke by name.

Prompts are the MCP mechanism for telling the LLM *how* to work: the client
lists them (``prompts/list``) and renders one (``prompts/get``), which returns
messages that steer the agent through a fixed tool workflow. The server-level
``instructions`` in ``server.py`` describe the tools; these prompts describe
opinionated multi-step workflows on top of them.
"""

from __future__ import annotations


_EXAM_PREP_TEMPLATE = """Du sollst das Thema „{topic}" in Moodle für eine Klausur vorbereiten. Arbeite ALLE vier Schritte unten mit den MCP-Tools aus, sammle Belege (Dateinamen + module_id) und gib am Ende (a) eine strukturierte Zusammenfassung des Themas und (b) eine begründete Einschätzung des Unterrichtsstands / Lernfortschritts zu diesem Thema ab.

Kurs: {course_line}

Schritt 1 — Probeklausuren / Altklausuren finden:
- search(query="Altklausur", course_id=..., include_file_content=true, max_results=100) sowie die Varianten "Probeklausur", "Klausur", "Exam", "Testklausur", "Übungsklausur".
- list_course_sections(course_id) und list_section_files(course_id, section_id) durchgehen und nach modtype "quiz" suchen; gefundene Quizze mit quiz_info / quiz_list_attempts / quiz_get_attempt_review auswerten (Fragen, eigene Antworten, Feedback).
- Gefundene Klausurdateien mit read_file_text(module_id=...) bzw. download_file(module_id=..., save_dir=...) öffnen.

Schritt 2 — Lösungen / Bewertungshorizonte finden:
- search(...) mit "Lösung", "Musterlösung", "Lösungshinweis", "Bewertungshorizont", "Korrektur", "Punkteschema", "Rubric".
- Treffer mit read_file_text lesen; bei Assignment-Modulen get_assignment_details(module_id) für die Rubric-Kriterien.

Schritt 3 — Lernzettel / KI-Assistenten-Prompts finden:
- search(...) mit "Lernzettel", "Spickzettel", "Zusammenfassung", "Cheat Sheet", "Mindmap", "Lernkarten", "Prompt", "KI-Prompt", "KI-Assistent".
- Treffer mit read_file_text lesen.

Schritt 4 — ALLE Dokumente zum Thema, sortiert nach Upload:
- Falls index_status() leer ist: build_index(course_id=...). Dann semantic_search(query="{topic}", course_id=..., top_k=25) für inhaltsbasierte Treffer.
- search(query="{topic}", course_id=..., include_file_content=true, max_results=100).
- list_course_sections + list_section_files (+ list_folder_files für Ordner): alle Dateien sammeln, nach timemodified / timemodified_iso sortieren (ältestes zuerst = chronologischer Verlauf des Kurses) und die relevantesten mit read_file_text(module_id=..., max_chars=...) lesen.

Abschluss — bilde dir eine Meinung zum Thema:
1. Strukturierte Zusammenfassung: Kernbegriffe, Definitionen, Formeln, Abläufe und typische Klausurfragen (aus den Probeklausuren) — jeweils mit Quelle (Dateiname + module_id).
2. Fortschritt im Unterricht: Ordne die gefundenen Unterlagen nach Upload-Datum ein (früh = Grundlagen, spät = Vertiefung / Prüfungsrelevantes) und erkenne Lücken (Klausurthemen ohne Unterlage).
3. Offene Punkte / Lernplan: Welche Klausurfragen sind unbeantwortet, welche Dokumente fehlen, was ist als Nächstes zu lernen.

Sei präzise, nenne überall module_id / Dateinamen als Beleg und erfinde keine Inhalte — nur was die Moodle-Dateien tatsächlich hergeben."""


def register_prompts(server) -> None:
    """Register the MCP prompt templates on the server object."""

    @server.prompt(
        name="klausur_zusammenfassung",
        title="Klausur-Zusammenfassung eines Kursthemas",
        description=(
            "Fasst ein Thema eines Moodle-Kurses für eine Klausur zusammen: sucht "
            "Probeklausuren/Altklausuren, Lösungen/Bewertungshorizonte, Lernzettel/"
            "KI-Assistenten-Prompts und alle Dokumente zum Thema (sortiert nach "
            "Upload-Datum) und schätzt danach den Unterrichtsstand des Themas ein."
        ),
    )
    def klausur_zusammenfassung(topic: str, course_id: int | None = None) -> str:
        """Exam-prep workflow for one topic of a Moodle course.

        Arguments:
            topic:     the course topic to summarize for the exam (required).
            course_id: OPTIONAL numeric course id from list_courses; when omitted,
                       call list_courses() first and pick the right course.
        """
        if course_id is None:
            course_line = (
                "nicht angegeben — hole die course_id zuerst mit list_courses() "
                "und wähle den passenden Kurs; gib die course_id bei allen "
                "Aufrufen unten an diesen Kurs weiter."
            )
        else:
            course_line = f"course_id = {course_id} (aus list_courses)"
        return _EXAM_PREP_TEMPLATE.format(topic=topic, course_line=course_line)
