import json
import os
import tempfile
import unittest
from unittest.mock import patch

import moodle_mcp_server as server


class FakeResponse:
    def __init__(self, *, data=None, text="", status=200, headers=None, url=""):
        self._data = data
        self.text = text
        self.status_code = status
        self.headers = headers or {}
        self.url = url

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    assignment_page = '<html><body data-contextid="17" data-courseid="42"></body></html>'
    submission_page = """
        <html><body data-contextid="17" data-courseid="42">
        <script>M.cfg = {"wwwroot":"https://moodle.example","sesskey":"session-key"};</script>
        <script>
        M.form_filemanager.init(Y, {
            "itemid": 123,
            "maxbytes": 5000000,
            "areamaxbytes": 10000000,
            "context": {"id": 17},
            "filepicker": {
                "repositories": [{"id": 9, "type": "upload"}]
            }
        });
        </script>
        <form class="mform" action="/mod/assign/view.php?id=77&amp;action=editsubmission">
            <input type="hidden" name="sesskey" value="session-key">
            <input type="hidden" name="files_filemanager" value="123">
            <input type="hidden" name="_qf__mod_assign_submission_form" value="1">
            <button type="submit" name="submitbutton" value="Save changes">Save changes</button>
        </form></body></html>
    """

    def __init__(self):
        self.get_calls = []
        self.post_calls = []

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        page = (
            self.submission_page
            if "action=editsubmission" in url
            else self.assignment_page
        )
        return FakeResponse(text=page, url=url)

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        if url.endswith("/repository/draftfiles_ajax.php"):
            action = kwargs.get("params", {}).get("action")
            if action == "list":
                return FakeResponse(data={"list": [{
                    "type": "file",
                    "filepath": "/",
                    "filename": "old.txt",
                }]}, url=url)
            return FakeResponse(data={"filepath": "/"}, url=url)
        if url.endswith("/repository/repository_ajax.php"):
            return FakeResponse(data={"id": 123, "file": "draft.txt"}, url=url)
        return FakeResponse(
            status=303,
            headers={"Location": "/mod/assign/view.php?id=77"},
            url=url,
        )


class ToolRegistry:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


class MoodleSessionAssignmentUploadTests(unittest.TestCase):
    def setUp(self):
        self.original_cookie = server.State.cookie
        self.original_base_url = server.State.base_url
        server.State.cookie = "MoodleSession=test-session"
        server.State.base_url = "https://moodle.example"
        self.session = FakeSession()
        self.registry = ToolRegistry()
        server.register_tools(self.registry)

    def tearDown(self):
        server.State.cookie = self.original_cookie
        server.State.base_url = self.original_base_url

    def _upload(self, replace_existing, details=None):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "draft.txt")
            with open(path, "w", encoding="utf-8") as file_handle:
                file_handle.write("draft content")
            with (
                patch.object(server, "_session", return_value=self.session),
                patch.object(
                    server,
                    "parse_assignment_details",
                    return_value=details or {"files": []},
                ),
            ):
                return json.loads(self.registry.tools["upload_assignment_file"](
                    module_id=77,
                    file_path=path,
                    replace_existing=replace_existing,
                ))

    def test_assignment_upload_uses_session_sesskey_without_webservice_token(self):
        result = self._upload(replace_existing=False)

        self.assertTrue(result["saved_as_draft"])
        self.assertFalse(result["submitted_for_grading"])
        _, upload_request = next(
            call for call in self.session.post_calls
            if call[0].endswith("/repository/repository_ajax.php")
        )
        self.assertEqual(upload_request["data"][0:6], [
            ("action", "upload"),
            ("repo_id", "9"),
            ("ctx_id", "17"),
            ("env", "filemanager"),
            ("itemid", "123"),
            ("sesskey", "session-key"),
        ])
        self.assertIn("repo_upload_file", upload_request["files"])
        self.assertNotIn("wstoken", str(upload_request["data"]))

        form_url, form_request = self.session.post_calls[-1]
        self.assertTrue(form_url.endswith("/mod/assign/view.php?id=77&action=editsubmission"))
        self.assertEqual(form_request["data"]["sesskey"], "session-key")
        self.assertEqual(form_request["data"]["files_filemanager"], "123")
        self.assertEqual(form_request["data"]["submitbutton"], "Save changes")

    def test_replacing_existing_submission_files_clears_the_draft_first(self):
        result = self._upload(
            replace_existing=True,
            details={
                "files": [{
                    "role": "submission",
                    "url": "https://moodle.example/pluginfile.php/old.txt",
                }]
            },
        )

        self.assertTrue(result["saved_as_draft"])
        draft_calls = [
            (kwargs["params"]["action"], kwargs["data"])
            for url, kwargs in self.session.post_calls
            if url.endswith("/repository/draftfiles_ajax.php")
        ]
        self.assertEqual([action for action, _ in draft_calls], ["list", "delete"])
        self.assertEqual(draft_calls[1][1]["filename"], "old.txt")
        self.assertEqual(draft_calls[1][1]["sesskey"], "session-key")


if __name__ == "__main__":
    unittest.main()
