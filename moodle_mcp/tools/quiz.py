"""Quiz tools — mod_quiz (attempts, review, grades).

Tools: quiz_info, quiz_list_attempts, quiz_get_attempt_access_information,
quiz_get_attempt_data, quiz_get_answer_fields, quiz_get_attempt_summary,
quiz_get_attempt_review, quiz_start_attempt, quiz_save_attempt, quiz_save_answers,
quiz_check_answer, quiz_get_attempt_feedback,
quiz_finish_attempt, quiz_submit_attempt.

quiz_finish_attempt is state-changing and requires confirm=true.
"""

from __future__ import annotations

import json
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


def _register_quiz_tools(server) -> None:
    """Register Moodle quiz (mod_quiz) tools."""

    @server.tool()
    @_logged_tool("quiz_info")
    def quiz_info(quizid: int) -> str:
        """Get quiz access information and best grade for the current user."""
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
