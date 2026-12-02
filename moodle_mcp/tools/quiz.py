"""Quiz tools — mod_quiz (attempts, review, grades).

Tools: quiz_info, quiz_list_attempts, quiz_get_attempt_review,
quiz_start_attempt, quiz_save_attempt, quiz_finish_attempt.

quiz_finish_attempt is state-changing and requires confirm=true.
"""

from __future__ import annotations

import json

from ..core import (
    _logged_tool,
    moodle_ws,
)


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
    @_logged_tool("quiz_get_attempt_review")
    def quiz_get_attempt_review(quizid: int, attemptid: int) -> str:
        """Get the full review of a finished quiz attempt."""
        try:
            result = moodle_ws(
                "mod_quiz_get_attempt_review",
                quizid=quizid, attemptid=attemptid,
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
            kwargs = {"quizid": quizid, "attemptid": attemptid}
            if data:
                kwargs["data"] = data
            result = moodle_ws("mod_quiz_save_attempt", **kwargs)
            return json.dumps(result, ensure_ascii=False, indent=2)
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
                "mod_quiz_process_attempt", quizid=quizid, attemptid=attemptid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
