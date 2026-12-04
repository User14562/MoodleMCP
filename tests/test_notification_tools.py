import json
import unittest
from unittest.mock import patch

from moodle_mcp.state import State
from moodle_mcp.tools.messages import _register_message_tools


class _ToolRegistry:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def register(func):
            self.tools[func.__name__] = func
            return func
        return register


class NotificationToolTests(unittest.TestCase):
    def setUp(self):
        self.previous_user_id = State.userid
        State.userid = 7
        self.registry = _ToolRegistry()
        _register_message_tools(self.registry)

    def tearDown(self):
        State.userid = self.previous_user_id

    def test_notifications_list_filters_page_and_requests_unread_only(self):
        notifications = {
            "11": {"id": 11, "subject": "Login alert", "text": "New login"},
            "12": {"id": 12, "subject": "Assignment", "text": "Submitted"},
        }
        with patch(
            "moodle_mcp.tools.messages.moodle_ws",
            return_value={"messages": notifications, "warnings": []},
        ) as webservice:
            result = json.loads(self.registry.tools["notifications_list"](
                query="login", read="unread", limit=10, offset=20))

        self.assertEqual([item["id"] for item in result["notifications"]], [11])
        self.assertEqual(result["count"], 1)
        self.assertEqual(webservice.call_args.args[0], "core_message_get_messages")
        self.assertEqual(webservice.call_args.kwargs, {
            "useridto": 7,
            "type": "notifications",
            "read": 0,
            "newestfirst": True,
            "limitfrom": 20,
            "limitnum": 10,
        })

    def test_notifications_list_rejects_unknown_read_filter(self):
        with patch("moodle_mcp.tools.messages.moodle_ws") as webservice:
            result = json.loads(self.registry.tools["notifications_list"](
                read="archived"))

        self.assertIn("error", result)
        webservice.assert_not_called()

    def test_notifications_mark_read_uses_notification_api(self):
        with patch(
            "moodle_mcp.tools.messages.moodle_ws",
            return_value={"notificationid": 41, "warnings": []},
        ) as webservice:
            result = json.loads(
                self.registry.tools["notifications_mark_read"](41))

        self.assertEqual(result["notificationid"], 41)
        self.assertEqual(
            webservice.call_args.args[0],
            "core_message_mark_notification_read",
        )
        self.assertEqual(
            webservice.call_args.kwargs, {"notificationid": 41})

    def test_notifications_mark_read_rejects_invalid_id(self):
        with patch("moodle_mcp.tools.messages.moodle_ws") as webservice:
            result = json.loads(
                self.registry.tools["notifications_mark_read"](0))

        self.assertIn("error", result)
        webservice.assert_not_called()


if __name__ == "__main__":
    unittest.main()
