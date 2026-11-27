import asyncio
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from mcp.server.mcpserver import MCPServer

from moodle_calendar_mcp_server import (
    MoodleClient,
    MoodleError,
    _register_tools,
    parse_iso_datetime,
)


class FakeServer:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def register(function):
            self.tools[function.__name__] = function
            return function
        return register


class CalendarToolTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.client = Mock()
        _register_tools(self.server, self.client)

    def test_exact_five_calendar_tools_are_registered(self):
        self.assertEqual(set(self.server.tools), {
            "list_courses",
            "get_calendar_events",
            "create_calendar_event",
            "update_calendar_event",
            "delete_calendar_event",
        })

    def test_mcp_sdk_exposes_expected_enums_repeat_shape_and_delete_warning(self):
        server = MCPServer(name="calendar-test")
        _register_tools(server, self.client)
        tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
        self.assertEqual(set(tools), set(self.server.tools))
        get_schema = tools["get_calendar_events"].input_schema
        self.assertEqual(
            get_schema["properties"]["eventtype"]["anyOf"][0]["enum"],
            ["user", "course", "site"],
        )
        create_schema = tools["create_calendar_event"].input_schema
        self.assertEqual(
            create_schema["properties"]["eventtype"]["enum"],
            ["user", "course", "group"],
        )
        repeat_schema = create_schema["$defs"]["RepeatSpec"]
        self.assertEqual(repeat_schema["required"], ["repeats", "period_minutes"])
        self.assertIn(
            "Löscht das Event endgültig und unwiderruflich. "
            "Bestätige die Löschung beim Nutzer, bevor du dieses Tool aufrufst.",
            tools["delete_calendar_event"].description,
        )

    def test_iso_conversion_requires_offset_and_handles_dst_offsets(self):
        before = parse_iso_datetime("2026-03-29T01:30:00+01:00")
        after = parse_iso_datetime("2026-03-29T03:30:00+02:00")
        self.assertEqual(int(after.timestamp()) - int(before.timestamp()), 3600)
        with self.assertRaisesRegex(ValueError, "timezone offset"):
            parse_iso_datetime("2026-03-29T01:30:00")

    def test_create_rejects_invalid_combinations_without_calling_moodle(self):
        create = self.server.tools["create_calendar_event"]
        common = {
            "name": "Planning",
            "timestart": "2026-11-27T14:00:00+01:00",
            "eventtype": "user",
        }
        cases = [
            ({**common, "name": " "}, "name"),
            ({**common, "timestart": "2026-11-27T14:00:00"}, "timestart"),
            ({**common, "eventtype": "course"}, "courseid"),
            ({**common, "eventtype": "group"}, "courseid"),
            ({**common, "courseid": 42}, "courseid"),
            ({**common, "duration_minutes": -1}, "duration_minutes"),
            ({**common, "repeat": {"repeats": 0, "period_minutes": 5}}, "repeat.repeats"),
            ({**common, "repeat": {"repeats": 2, "period_minutes": 0}}, "repeat.period_minutes"),
        ]
        for arguments, parameter in cases:
            with self.subTest(parameter=parameter):
                result = create(**arguments)
                self.assertEqual(result["error"]["parameter"], parameter)
        self.client.moodle_call.assert_not_called()

    def test_create_maps_minutes_to_moodle_seconds_and_normalizes_result(self):
        self.client.moodle_call.return_value = {"events": [{"id": 9}]}
        result = self.server.tools["create_calendar_event"](
            name=" Planning ",
            timestart="2026-11-27T14:00:00+01:00",
            eventtype="course",
            courseid=42,
            duration_minutes=30,
            repeat={"repeats": 2, "period_minutes": 90},
        )
        function, params = self.client.moodle_call.call_args.args
        self.assertEqual(function, "core_calendar_create_calendar_events")
        self.assertEqual(params["events[0][name]"], "Planning")
        self.assertEqual(params["events[0][duration]"], 1800)
        self.assertEqual(params["events[0][repeat]"], 5400)
        self.assertEqual(params["events[0][repeats]"], 2)
        self.assertEqual(result["id"], 9)
        self.assertIn("T", result["timestart"])
        self.assertRegex(result["timestart"], r"[+-]\d{2}:\d{2}$")

    def test_get_events_applies_query_sorts_and_caps_results(self):
        self.client.moodle_call.return_value = {
            "events": [
                {
                    "id": index,
                    "name": "MATCH event",
                    "description": "",
                    "timestart": 1_800_000_000 + (51 - index) * 60,
                    "duration": 900,
                    "eventtype": "user",
                    "courseid": 0,
                    "timemodified": 1_800_000_000,
                }
                for index in range(52)
            ]
        }
        result = self.server.tools["get_calendar_events"](
            start="2026-11-27T00:00:00+01:00",
            end="2026-12-27T00:00:00+01:00",
            query="match",
        )
        self.assertEqual(result["total_matching"], 52)
        self.assertEqual(result["returned_count"], 50)
        self.assertTrue(result["truncated"])
        timestamps = [event["timestart"] for event in result["events"]]
        self.assertEqual(timestamps, sorted(timestamps))

    def test_moodle_error_is_returned_as_structured_tool_error(self):
        self.client.moodle_call.side_effect = MoodleError(
            "core_calendar_delete_calendar_events", "accessexception", "Denied."
        )
        result = self.server.tools["delete_calendar_event"](eventid=12)
        self.assertEqual(result["error"]["tool"], "delete_calendar_event")
        self.assertEqual(result["error"]["errorcode"], "accessexception")
        self.assertEqual(result["error"]["message"], "Denied.")

    def test_each_tool_returns_structured_moodle_errors_and_timeout_errors(self):
        calls = {
            "list_courses": {},
            "get_calendar_events": {
                "start": "2026-11-27T00:00:00+01:00",
                "end": "2026-11-28T00:00:00+01:00",
            },
            "create_calendar_event": {
                "name": "Planning",
                "timestart": "2026-11-27T14:00:00+01:00",
                "eventtype": "user",
            },
            "update_calendar_event": {"eventid": 7, "name": "Updated"},
            "delete_calendar_event": {"eventid": 7},
        }
        successful_results = {
            "list_courses": [],
            "get_calendar_events": {"events": []},
            "create_calendar_event": {"events": [{"id": 100}]},
            "update_calendar_event": {},
            "delete_calendar_event": {},
        }
        for tool_name, arguments in calls.items():
            with self.subTest(tool=tool_name):
                self.client.moodle_call.side_effect = None
                self.client.moodle_call.return_value = successful_results[tool_name]
                result = self.server.tools[tool_name](**arguments)
                self.assertNotIn("error", result)

                self.client.moodle_call.side_effect = MoodleError(
                    "moodle_function", "accessexception", "Denied."
                )
                result = self.server.tools[tool_name](**arguments)
                self.assertEqual(result["error"]["errorcode"], "accessexception")

                self.client.moodle_call.side_effect = MoodleError(
                    "moodle_function", "timeout", "Timed out."
                )
                result = self.server.tools[tool_name](**arguments)
                self.assertEqual(result["error"]["errorcode"], "timeout")
        self.client.moodle_call.side_effect = None

    def test_update_sends_only_provided_fields(self):
        self.server.tools["update_calendar_event"](
            eventid=7,
            description="Updated",
        )
        _, params = self.client.moodle_call.call_args.args
        self.assertEqual(params, {
            "events[0][eventid]": 7,
            "events[0][description]": "Updated",
        })


class MoodleClientTests(unittest.TestCase):
    def test_moodle_error_object_includes_function_and_code(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = json.dumps({
            "exception": "invalid_parameter_exception",
            "errorcode": "invalidparameter",
            "message": "Bad course id.",
        }).encode()
        with patch("moodle_calendar_mcp_server.urlopen", return_value=response):
            with self.assertRaises(MoodleError) as caught:
                MoodleClient("https://moodle.example", "secret").moodle_call(
                    "core_calendar_get_calendar_events", {}
                )
        self.assertEqual(caught.exception.function, "core_calendar_get_calendar_events")
        self.assertEqual(caught.exception.code, "invalidparameter")

    def test_timeout_is_limited_to_15_seconds_and_reported(self):
        with patch(
            "moodle_calendar_mcp_server.urlopen",
            side_effect=URLError(TimeoutError("timeout")),
        ) as open_url:
            with self.assertRaises(MoodleError) as caught:
                MoodleClient("https://moodle.example", "secret").moodle_call(
                    "core_calendar_get_calendar_events", {}
                )
        self.assertEqual(caught.exception.code, "timeout")
        self.assertEqual(open_url.call_args.kwargs["timeout"], 15)


if __name__ == "__main__":
    unittest.main()
