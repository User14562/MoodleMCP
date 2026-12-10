"""Quiz tools — mod_quiz (attempts, review, grades).

Tools: quiz_info, quiz_list_attempts, quiz_get_attempt_access_information,
quiz_get_attempt_data, quiz_get_answer_fields, quiz_get_attempt_summary,
quiz_get_attempt_review, quiz_start_attempt, quiz_save_attempt, quiz_save_answers,
quiz_check_answer, quiz_get_attempt_feedback, quiz_open, quiz_set_answer,
quiz_check, quiz_feedback, quiz_review, quiz_submit,
quiz_finish_attempt, quiz_submit_attempt.

quiz_finish_attempt is state-changing and requires confirm=true.
"""

from __future__ import annotations

import json
import re
from html import unescape
from bs4 import BeautifulSoup

from ..core import (
    _logged_tool,
    moodle_ws,
)


def _extract_answer_fields(question_html: str) -> list[dict]:
    """Extract Moodle form names and possible values from question HTML."""
    soup = BeautifulSoup(question_html or "", "html.parser")
    fields: list[dict] = []
    seen_names: set[str] = set()

    for node in soup.find_all(["input", "textarea", "select"]):
        name = str(node.get("name") or "").strip()
        if not name or name in seen_names:
            continue

        tag = node.name
        input_type = str(node.get("type") or "").lower()
        if tag == "textarea":
            fields.append({
                "name": name,
                "type": "textarea",
                "value": unescape(node.get_text()),
            })
            seen_names.add(name)
            continue

        if tag == "select":
            options = [
                {
                    "value": str(option.get("value") or ""),
                    "text": unescape(option.get_text(" ", strip=True)),
                    "selected": option.has_attr("selected"),
                }
                for option in node.find_all("option")
            ]
            fields.append({
                "name": name,
                "type": "select",
                "value": next(
                    (option["value"] for option in options if option["selected"]),
                    options[0]["value"] if options else "",
                ),
                "options": options,
            })
            seen_names.add(name)
            continue

        if input_type in {"radio", "checkbox"}:
            if name not in seen_names:
                choices = []
                for choice in soup.find_all("input", {"name": name}):
                    choices.append({
                        "value": str(choice.get("value") or ""),
                        "text": unescape(choice.get("aria-label") or ""),
                        "checked": choice.has_attr("checked"),
                    })
                fields.append({
                    "name": name,
                    "type": input_type,
                    "value": [choice["value"] for choice in choices if choice["checked"]],
                    "options": choices,
                })
                seen_names.add(name)
            continue

        fields.append({
            "name": name,
            "type": input_type or "text",
            "value": str(node.get("value") or ""),
        })
        seen_names.add(name)

    return fields


def _extract_question_answer_fields(questions: list[dict]) -> list[dict]:
    result = []
    for question in questions:
        fields = _extract_answer_fields(str(question.get("html") or ""))
        result.append({
            "slot": question.get("slot"),
            "number": question.get("number"),
            "questionnumber": question.get("questionnumber"),
            "type": question.get("type"),
            "page": question.get("page"),
            "fields": fields,
        })
    return result


def _validate_answer_data(data: list[dict] | None) -> list[dict]:
    if data is None:
        return []
    if not isinstance(data, list):
        raise ValueError("data must be a list of {'name': ..., 'value': ...} objects")

    normalized = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("each answer must be an object")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("each answer must contain a non-empty string 'name'")
        if "value" not in item:
            raise ValueError("each answer must contain 'value'")
        normalized.append({"name": name, "value": item["value"]})
    return normalized


def _extract_attempt_feedback(questions: list[dict]) -> list[dict]:
    feedback = []
    for question in questions:
        soup = BeautifulSoup(str(question.get("html") or ""), "html.parser")
        outcome = soup.select_one(".outcome")
        feedback.append({
            "slot": question.get("slot"),
            "number": question.get("number"),
            "type": question.get("type"),
            "state": question.get("state"),
            "status": question.get("status"),
            "feedback_html": str(outcome) if outcome is not None else "",
            "feedback_text": outcome.get_text("\n", strip=True) if outcome is not None else "",
        })
    return feedback


def _quiz_error(exc: Exception) -> dict:
    text = str(exc)
    if "missing_wstoken" in text or "invalidtoken" in text:
        category = "authentication"
    elif "attemptclosed" in text:
        category = "closed_attempt"
    elif "invalidparameter" in text:
        category = "invalid_answer"
    elif "Syntaxfehler" in text or "syntax" in text.lower():
        category = "syntax_error"
    elif "time" in text.lower() and "up" in text.lower():
        category = "timeout"
    else:
        category = "moodle_error"
    return {"category": category, "message": text}


def _normalise_question(question: dict) -> dict:
    html = str(question.get("html") or "")
    soup = BeautifulSoup(html, "html.parser")
    for node in soup(["script", "style", "noscript"]):
        node.decompose()
    formulation = soup.select_one(".formulation")
    prompt = formulation.get_text("\n", strip=True) if formulation else soup.get_text("\n", strip=True)
    fields = _extract_answer_fields(html)
    answer_fields = [
        field for field in fields
        if not str(field["name"]).endswith("_:flagged")
        and not str(field["name"]).endswith("_:sequencecheck")
        and field["type"] not in {"hidden", "submit", "button"}
    ]

    outcome = soup.select_one(".outcome")
    tests = []
    for row in soup.select(".coderunner-test-results tbody tr"):
        cells = row.find_all(["td", "th"], recursive=False)
        texts = [unescape(cell.get_text(" ", strip=True)) for cell in cells]
        if len(texts) >= 4:
            tests.append({
                "passed": "fa-circle-check" in str(row),
                "input": texts[1] if len(texts) > 1 else "",
                "expected": texts[2] if len(texts) > 2 else "",
                "received": texts[3] if len(texts) > 3 else "",
            })
    syntax_error = None
    syntax = soup.select_one(".pre_syntax_error")
    if syntax is not None:
        syntax_error = syntax.get_text("\n", strip=True)

    return {
        "slot": question.get("slot"),
        "number": question.get("number"),
        "questionnumber": question.get("questionnumber"),
        "type": question.get("type"),
        "page": question.get("page"),
        "prompt": prompt[:10000],
        "state": question.get("state"),
        "status": question.get("status"),
        "answer_fields": answer_fields,
        "feedback": {
            "status": question.get("status"),
            "text": outcome.get_text("\n", strip=True)[:12000] if outcome else "",
            "syntax_error": syntax_error,
            "tests": tests,
            "passed_tests": sum(test["passed"] for test in tests),
            "total_tests": len(tests),
        },
    }


def _normalise_attempt_attempt(attempt: dict) -> dict:
    if not isinstance(attempt, dict):
        return {}
    return {
        key: attempt.get(key)
        for key in (
            "id", "quiz", "attempt", "layout", "currentpage",
            "preview", "state", "timestart", "timefinish",
            "timemodified", "sumgrades",
        )
        if key in attempt
    }


def _read_attempt_pages(attemptid: int) -> dict:
    pages = []
    first = moodle_ws("mod_quiz_get_attempt_data", attemptid=attemptid, page=0)
    layout = str((first.get("attempt") or {}).get("layout") or "")
    page_count = max(1, len([part for part in layout.split(",") if part.strip()]))
    pages.append(first)
    seen_pages = {0}
    page = int(first.get("nextpage") if isinstance(first.get("nextpage"), int) else 1)
    while page >= 0 and page not in seen_pages:
        seen_pages.add(page)
        data = moodle_ws("mod_quiz_get_attempt_data", attemptid=attemptid, page=page)
        pages.append(data)
        page = int(data.get("nextpage") if isinstance(data.get("nextpage"), int) else -1)
        if len(seen_pages) >= page_count:
            break
    return {
        "attempt": _normalise_attempt_attempt(first.get("attempt") or {}),
        "pages": [
            {
                "page": index,
                "questions": [
                    _normalise_question(question)
                    for question in page_data.get("questions", [])
                ],
            }
            for index, page_data in enumerate(pages)
        ],
    }


def _find_question(attemptid: int, slot: int) -> tuple[dict, dict]:
    for page_number in range(50):
        data = moodle_ws(
            "mod_quiz_get_attempt_data",
            attemptid=attemptid,
            page=page_number,
        )
        for question in data.get("questions", []):
            if int(question.get("slot") or 0) == slot:
                return question, data
        if int(data.get("nextpage") if isinstance(data.get("nextpage"), int) else -1) < 0:
            break
    raise ValueError(f"Question slot {slot} was not found in the attempt")


def _register_quiz_tools(server) -> None:
    """Register Moodle quiz (mod_quiz) tools."""

    @server.tool()
    @_logged_tool("quiz_info")
    def quiz_info(quizid: int) -> str:
        """Get quiz access information and best grade for the current user.

        Arguments:
            quizid: the quiz instance id — the 'instance' field of a module with
                    modtype='quiz' in list_section_files (NOT the
                    course_module_id)."""
        try:
            access = moodle_ws("mod_quiz_get_quiz_access_information", quizid=quizid)
            best = moodle_ws("mod_quiz_get_user_best_grade", quizid=quizid)
            return json.dumps({"access": access, "best_grade": best},
                              ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_list_attempts")
    def quiz_list_attempts(quizid: int) -> str:
        """List the current user's attempts on a quiz."""
        try:
            result = moodle_ws("mod_quiz_get_user_attempts", quizid=quizid, userid=0)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_get_attempt_access_information")
    def quiz_get_attempt_access_information(quizid: int) -> str:
        """Get access information for starting or continuing quiz attempts."""
        try:
            result = moodle_ws(
                "mod_quiz_get_attempt_access_information",
                quizid=quizid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_get_attempt_data")
    def quiz_get_attempt_data(attemptid: int, page: int = 0) -> str:
        """Get the questions and answer fields for one page of a running attempt.

        Arguments:
            attemptid: attempt id from quiz_start_attempt.
            page: zero-based quiz page. Use the attempt layout to determine pages.
        """
        try:
            result = moodle_ws(
                "mod_quiz_get_attempt_data",
                attemptid=attemptid,
                page=page,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_get_answer_fields")
    def quiz_get_answer_fields(attemptid: int, page: int = 0) -> str:
        """Extract Moodle answer field names and allowed values from a quiz page.

        This is a generic adapter for Moodle question types: text, number,
        radio, checkbox, select, textarea, embedded/cloze fields and CodeRunner.
        Pass the returned field names and chosen values to quiz_save_answers.
        File-upload question types require Moodle's file-upload repository flow
        and are identified by an answer field without a direct text value.
        """
        try:
            result = moodle_ws(
                "mod_quiz_get_attempt_data",
                attemptid=attemptid,
                page=page,
            )
            return json.dumps({
                "attempt": result.get("attempt"),
                "nextpage": result.get("nextpage"),
                "questions": _extract_question_answer_fields(
                    result.get("questions", [])
                ),
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_get_attempt_summary")
    def quiz_get_attempt_summary(attemptid: int) -> str:
        """Get the question summary and completion status for a running attempt."""
        try:
            result = moodle_ws(
                "mod_quiz_get_attempt_summary",
                attemptid=attemptid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_get_attempt_review")
    def quiz_get_attempt_review(attemptid: int, page: int = 0) -> str:
        """Get the full review of a finished quiz attempt."""
        try:
            result = moodle_ws(
                "mod_quiz_get_attempt_review",
                attemptid=attemptid,
                page=page,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_start_attempt")
    def quiz_start_attempt(quizid: int) -> str:
        """Start a new quiz attempt. Returns the attempt id and layout."""
        try:
            result = moodle_ws("mod_quiz_start_attempt", quizid=quizid)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_open")
    def quiz_open(quizid: int | None = None, attemptid: int | None = None) -> str:
        """Open or start a quiz and return compact questions, fields and feedback.

        Preferred high-level entry point. When quizid is supplied, an existing
        in-progress attempt is reused; otherwise a new attempt is started.
        """
        try:
            if attemptid is None:
                if quizid is None:
                    raise ValueError("Provide either quizid or attemptid")
                attempts = moodle_ws(
                    "mod_quiz_get_user_attempts",
                    quizid=quizid,
                    userid=0,
                )
                running = next(
                    (
                        attempt for attempt in attempts.get("attempts", [])
                        if attempt.get("state") in {"inprogress", "overdue"}
                    ),
                    None,
                )
                if running:
                    attemptid = int(running["id"])
                else:
                    started = moodle_ws("mod_quiz_start_attempt", quizid=quizid)
                    attemptid = int(started["attempt"]["id"])

            result = _read_attempt_pages(int(attemptid))
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            error = e if isinstance(e, dict) else _quiz_error(e)
            return json.dumps({"error": error}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_set_answer")
    def quiz_set_answer(attemptid: int, slot: int, answer: dict) -> str:
        """Set one question answer using a simple high-level answer structure.

        Supports {"type":"code","value":"..."} or {"type":"text","value":"..."},
        {"type":"number","value":42}, {"type":"choice","value":"A"},
        {"type":"choices","values":["A","C"]}, and {"fields":[{"name":...,"value":...}]}.
        """
        try:
            question, _ = _find_question(attemptid, slot)
            html = str(question.get("html") or "")
            soup = BeautifulSoup(html, "html.parser")
            fields = _extract_answer_fields(html)
            data = []

            for field in fields:
                name = str(field["name"])
                if name.endswith("_:sequencecheck"):
                    data.append({"name": name, "value": str(field["value"])})

            if not isinstance(answer, dict):
                raise ValueError("answer must be an object")

            if "fields" in answer:
                data.extend(_validate_answer_data(answer["fields"]))
            else:
                answer_type = str(answer.get("type") or "text").lower()
                value = answer.get("value")

                if answer_type in {"code", "text", "number", "textarea"}:
                    candidates = [
                        field for field in fields
                        if field["type"] in {"textarea", "text", "number"}
                        and not str(field["name"]).endswith("_:sequencecheck")
                        and not str(field["name"]).endswith("_:flagged")
                    ]
                    if not candidates:
                        raise ValueError("No text or code answer field was found")
                    data.append({"name": candidates[0]["name"], "value": str(value if value is not None else "")})

                elif answer_type in {"choice", "select", "radio"}:
                    selected = str(answer.get("value", ""))
                    matched = False
                    for field in fields:
                        if field["type"] not in {"radio", "select"}:
                            continue
                        for option in field.get("options", []):
                            if selected in {str(option["value"]), str(option["text"])}:
                                data.append({"name": field["name"], "value": str(option["value"])})
                                matched = True
                                break
                        if matched:
                            break
                    if not matched:
                        raise ValueError(f"Choice {selected!r} was not found")

                elif answer_type in {"choices", "checkboxes"}:
                    selected = {str(item) for item in answer.get("values", [])}
                    matched = False
                    for field in fields:
                        if field["type"] != "checkbox":
                            continue
                        for option in field.get("options", []):
                            if str(option["value"]) in selected or str(option["text"]) in selected:
                                data.append({"name": field["name"], "value": str(option["value"])})
                                matched = True
                    if not matched:
                        raise ValueError("No matching checkbox choices were found")

                elif "parts" in answer:
                    data.extend(_validate_answer_data(answer["parts"]))
                else:
                    raise ValueError(
                        "Unsupported answer type; use text, code, number, choice, "
                        "choices, parts or fields"
                    )

            result = moodle_ws(
                "mod_quiz_save_attempt",
                attemptid=attemptid,
                data=data,
            )
            return json.dumps({
                "attemptid": attemptid,
                "slot": slot,
                "saved": result,
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            error = e if isinstance(e, dict) else _quiz_error(e)
            return json.dumps({"error": error}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_save_attempt")
    def quiz_save_attempt(quizid: int, attemptid: int, data: list[dict] | None = None) -> str:
        """Save (draft) answers for a running quiz attempt without finishing.

        Arguments:
            quizid:    the quiz instance id.
            attemptid: the attempt id from quiz_start_attempt.
            data:      list of answer objects, e.g.
                       [{"name": "1:1", "value": "answer text"}].
        """
        try:
            data = _validate_answer_data(data)
            kwargs = {"attemptid": attemptid}
            if data:
                kwargs["data"] = data
            result = moodle_ws("mod_quiz_save_attempt", **kwargs)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_save_answers")
    def quiz_save_answers(
        quizid: int,
        attemptid: int,
        answers: list[dict],
    ) -> str:
        """Save answers for any text-based or choice-based Moodle quiz question.

        Each answer is {"name": "<exact Moodle field name>", "value": <value>}.
        Multiple checkbox choices use separate objects with the same or
        appropriate Moodle field names and Moodle's checkbox values.
        """
        try:
            normalized = _validate_answer_data(answers)
            result = moodle_ws(
                "mod_quiz_save_attempt",
                attemptid=attemptid,
                data=normalized,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_check_answer")
    def quiz_check_answer(attemptid: int, data: list[dict]) -> str:
        """Check saved quiz answers and return feedback without finishing the attempt.

        Pass exact Moodle field names and values from quiz_get_answer_fields.
        For a CodeRunner/submit-button question, include the question submit field
        (for example {"name":"q44739:1_-submit","value":"1"}) if immediate
        per-question grading is desired. The quiz attempt is not finished.
        """
        try:
            normalized = _validate_answer_data(data)
            result = moodle_ws(
                "mod_quiz_process_attempt",
                attemptid=attemptid,
                data=normalized,
                finishattempt=False,
            )
            checked = moodle_ws(
                "mod_quiz_get_attempt_data",
                attemptid=attemptid,
                page=0,
            )
            return json.dumps({
                "process": result,
                "attempt": checked.get("attempt"),
                "feedback": _extract_attempt_feedback(
                    checked.get("questions", [])
                ),
            }, ensure_ascii=False, indent=2)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_get_attempt_feedback")
    def quiz_get_attempt_feedback(attemptid: int, page: int = 0) -> str:
        """Read current CodeRunner or question feedback for a running attempt."""
        try:
            result = moodle_ws(
                "mod_quiz_get_attempt_data",
                attemptid=attemptid,
                page=page,
            )
            return json.dumps({
                "attempt": result.get("attempt"),
                "feedback": _extract_attempt_feedback(
                    result.get("questions", [])
                ),
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_check")
    def quiz_check(attemptid: int) -> str:
        """Save and per-question-check a running attempt without submitting it.

        This is the preferred non-final checking action. It keeps
        finishattempt=false and returns compact feedback for every question.
        """
        try:
            data = moodle_ws(
                "mod_quiz_get_attempt_data",
                attemptid=attemptid,
                page=0,
            )
            check_data = []
            for question in data.get("questions", []):
                html = str(question.get("html") or "")
                soup = BeautifulSoup(html, "html.parser")
                for field in soup.select("input[name$='_:sequencecheck'], input[name$='_:sequencecheck']"):
                    check_data.append({
                        "name": str(field.get("name")),
                        "value": str(field.get("value") or ""),
                    })
                for button in soup.select("input[name$='_-submit'][value='1'], button[name$='_-submit'][value='1']"):
                    check_data.append({
                        "name": str(button.get("name")),
                        "value": "1",
                    })
            result = moodle_ws(
                "mod_quiz_process_attempt",
                attemptid=attemptid,
                data=check_data,
                finishattempt=False,
            )
            checked = _read_attempt_pages(attemptid)
            return json.dumps({
                "process": result,
                "attempt": checked["attempt"],
                "questions": checked["pages"],
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": _quiz_error(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_feedback")
    def quiz_feedback(attemptid: int) -> str:
        """Return compact feedback for all pages of a running attempt."""
        try:
            result = _read_attempt_pages(attemptid)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": _quiz_error(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_submit")
    def quiz_submit(attemptid: int, confirm: bool = False) -> str:
        """Submit and grade the whole quiz attempt.

        This state-changing action requires confirm=true.
        """
        if not confirm:
            return json.dumps({
                "error": {
                    "category": "confirmation_required",
                    "message": "Quiz submission is final. Pass confirm=true.",
                }
            }, ensure_ascii=False)
        try:
            result = moodle_ws(
                "mod_quiz_process_attempt",
                attemptid=attemptid,
                finishattempt=True,
            )
            return json.dumps({
                "process": result,
                "attemptid": attemptid,
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": _quiz_error(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_review")
    def quiz_review(attemptid: int) -> str:
        """Return a compact review of a finished quiz attempt."""
        try:
            result = moodle_ws(
                "mod_quiz_get_attempt_review",
                attemptid=attemptid,
                page=0,
            )
            questions = [
                _normalise_question(question)
                for question in result.get("questions", [])
            ]
            return json.dumps({
                "grade": result.get("grade"),
                "attempt": _normalise_attempt_attempt(result.get("attempt") or {}),
                "questions": questions,
                "warnings": result.get("warnings", []),
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": _quiz_error(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_finish_attempt")
    def quiz_finish_attempt(quizid: int, attemptid: int, confirm: bool = False) -> str:
        """Finish and submit a quiz attempt. Requires confirm=true (state-changing).

        Arguments:
            quizid:    the quiz instance id.
            attemptid: the attempt id.
            confirm:   must be true — finishing submits the attempt for grading.
        """
        if not confirm:
            return json.dumps({
                "error": "Finishing a quiz attempt submits it for grading. "
                         "Pass confirm=true to proceed."
            }, ensure_ascii=False)
        try:
            result = moodle_ws(
                "mod_quiz_process_attempt",
                attemptid=attemptid,
                finishattempt=True,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("quiz_submit_attempt")
    def quiz_submit_attempt(quizid: int, attemptid: int, confirm: bool = False) -> str:
        """Submit a quiz attempt for grading.

        This is an explicit submission action. It requires confirm=true and
        calls Moodle's quiz processing endpoint after all answers are saved.
        """
        if not confirm:
            return json.dumps({
                "error": "Submitting a quiz attempt is final and starts grading. "
                         "Pass confirm=true to proceed."
            }, ensure_ascii=False)
        try:
            result = moodle_ws(
                "mod_quiz_process_attempt",
                attemptid=attemptid,
                finishattempt=True,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
