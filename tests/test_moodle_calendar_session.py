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


class FakeSession:
    def __init__(self):
        self.get_calls = []
        self.post_calls = []
        self.ajax_response = FakeResponse(
            data=[{"error": False, "data": {"ok": True}}],
            url="https://moodle.example/lib/ajax/service.php",
        )
        self.form_response = FakeResponse(
            status=303,
            headers={
                "Location": "https://moodle.example/calendar/view.php#event_42"
            },
            url="https://moodle.example/calendar/event.php",
        )

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        if url.endswith("/calendar/event.php"):
            return FakeResponse(
                text=(
                    '<form class="mform" id="mform1" '
                    'action="/calendar/event.php?action=new">'
                    '<input type="hidden" name="sesskey" value="form-key">'
                    '<input type="hidden" name="_qf__mform1_submit" value="1">'
                    '<input type="hidden" name="id" value="0">'
                    '<input type="text" name="name" value="">'
                    '<textarea name="description[text]"></textarea>'
                    '<input type="hidden" name="description[format]" value="1">'
                    '<input type="hidden" name="description[itemid]" value="7">'
                    '<input type="radio" name="duration" value="0" checked>'
                    '<input type="text" name="timedurationminutes" value="">'
                    '<select name="timestart[day]"><option value="1" selected>1</option>'
                    '</select>'
                    '</form>'
                ),
                url=url,
            )
        return FakeResponse(
            text='<script>M.cfg = {"wwwroot":"https://moodle.example",'
                 '"sesskey":"ajax-key"};</script>',
            url=url,
        )

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        if "/lib/ajax/service.php" in url:
            return self.ajax_response
        return self.form_response


class ToolRegistry:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def register(function):
            self.tools[function.__name__] = function
            return function

        return register


class FakeCalendarClient:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def moodle_call(self, function, args):
        self.calls.append((function, args))
        return self.result


class MoodleSessionCalendarTests(unittest.TestCase):
    def setUp(self):
        self.original_cookie = server.State.cookie
        server.State.cookie = "MoodleSession=test-session"
        self.session = FakeSession()

    def tearDown(self):
        server.State.cookie = self.original_cookie

    def test_calendar_queries_keep_seconds_but_form_times_require_minutes(self):
        precise = "2026-11-27T14:00:30+01:00"
        self.assertIsInstance(server._calendar_timestamp(precise, "start"), int)
        with self.assertRaises(server.ToolValidationError):
            server._calendar_form_timestamp(precise, "timestart")

    def test_ajax_call_uses_session_cookie_and_page_sesskey(self):
        client = server.MoodleClient("https://moodle.example")
        with patch.object(server, "_session", return_value=self.session):
            result = client.moodle_call("core_calendar_delete_calendar_events", {
                "events": [{"eventid": 42, "repeat": False}]
            })

        self.assertEqual(result, {"ok": True})
        url, request = self.session.post_calls[0]
        self.assertTrue(url.endswith("/lib/ajax/service.php"))
        self.assertEqual(request["params"], {"sesskey": "ajax-key"})
        self.assertEqual(
            request["json"],
            [{
                "index": 0,
                "methodname": "core_calendar_delete_calendar_events",
                "args": {"events": [{"eventid": 42, "repeat": False}]},
            }],
        )
        self.assertNotIn("wstoken", str(request["json"]))

    def test_ajax_permission_error_is_returned_as_moodle_error(self):
        self.session.ajax_response = FakeResponse(
            data=[{
                "error": True,
                "errorcode": "nopermissions",
                "message": "No permission",
            }],
            url="https://moodle.example/lib/ajax/service.php",
        )
        client = server.MoodleClient("https://moodle.example")
        with patch.object(server, "_session", return_value=self.session):
            with self.assertRaises(server.MoodleError) as caught:
                client.moodle_call("core_calendar_delete_calendar_events", {})

        self.assertEqual(caught.exception.code, "nopermissions")
        self.assertEqual(caught.exception.message, "No permission")

    def test_event_form_submission_keeps_form_sesskey_and_returns_created_id(self):
        client = server.MoodleClient("https://moodle.example")
        timestamp = 1_700_000_000
        with (
            patch.object(server, "_session", return_value=self.session),
            patch.object(
                client,
                "moodle_call",
                return_value={
                    "timestamps": [{
                        "key": "calendar-event",
                        "timestamp": timestamp,
                    }]
                },
            ),
        ):
            eventid = client.submit_event_form(
                "new",
                {
                    "name": "Test event",
                    "description[text]": "Details",
                    "eventtype": "user",
                    "courseid": 0,
                    "duration": 2,
                    "timedurationminutes": 30,
                },
                timestart=timestamp,
            )

        self.assertEqual(eventid, 42)
        url, request = self.session.post_calls[0]
        self.assertTrue(url.startswith("https://moodle.example/calendar/event.php"))
        self.assertEqual(request["data"]["sesskey"], "form-key")
        self.assertEqual(request["data"]["name"], "Test event")
        self.assertEqual(request["data"]["description[text]"], "Details")
        self.assertEqual(request["data"]["duration"], "2")
        self.assertEqual(request["data"]["timedurationminutes"], "30")
        self.assertIn("timestart[year]", request["data"])

    def test_calendar_month_view_events_are_deduplicated_and_filtered(self):
        event_start = server._calendar_timestamp(
            "2026-11-27T14:00:00+01:00", "start"
        )
        window_start = server._calendar_timestamp(
            "2026-11-27T00:00:00+01:00", "start"
        )
        event = {
            "id": 15,
            "name": "Algebra review",
            "description": "Review exercises",
            "eventtype": "course",
            "timestart": event_start,
            "timeduration": 3600,
            "timemodified": event_start,
            "course": {"id": 57},
        }
        overlapping_event = {
            **event,
            "id": 16,
            "name": "Algebra earlier event",
            "timestart": window_start - 1800,
            "timeduration": 3600,
        }
        client = FakeCalendarClient({
            "weeks": [{
                "days": [
                    {"events": [event, overlapping_event]},
                    {"events": [event, overlapping_event]},
                ]
            }]
        })
        registry = ToolRegistry()
        server._register_calendar_tools(registry, client)

        result = registry.tools["get_calendar_events"](
            start="2026-11-27T00:00:00+01:00",
            end="2026-11-28T00:00:00+01:00",
            courseid=57,
            eventtype="course",
            query="algebra",
        )

        self.assertEqual(result["returned_count"], 2)
        self.assertEqual(
            [event["id"] for event in result["events"]],
            [16, 15],
        )
        self.assertEqual(result["events"][0]["duration_minutes"], 60)
        self.assertTrue(all(
            function == "core_calendar_get_calendar_monthly_view"
            for function, _ in client.calls
        ))


if __name__ == "__main__":
    unittest.main()
