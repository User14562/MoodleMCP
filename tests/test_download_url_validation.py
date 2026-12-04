import json
import unittest
from unittest.mock import patch

from moodle_mcp.state import State
from moodle_mcp.tools.files import _register_file_tools


class _ToolRegistry:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def register(func):
            self.tools[func.__name__] = func
            return func
        return register


class DownloadUrlValidationTests(unittest.TestCase):
    def setUp(self):
        self.previous_base_url = State.base_url
        self.previous_wstoken = State.wstoken
        State.base_url = "https://moodle-hnbk.de"
        State.wstoken = "test-token"
        self.registry = _ToolRegistry()
        _register_file_tools(self.registry)

    def tearDown(self):
        State.base_url = self.previous_base_url
        State.wstoken = self.previous_wstoken

    def test_download_file_rejects_non_moodle_url_before_network_request(self):
        with patch("requests.get") as request:
            result = json.loads(self.registry.tools["download_file"](
                url="https://attacker.example/file.pdf"))

        self.assertIn("configured Moodle site", result["error"])
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
