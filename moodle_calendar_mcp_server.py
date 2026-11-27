#!/usr/bin/env python3
"""Moodle calendar MCP server using the stdio transport."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, time as datetime_time, timezone
from typing import Literal
from typing_extensions import TypedDict
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


_LOGGER = logging.getLogger("moodle_calendar_mcp")
_ISO_WITH_OFFSET = re.compile(r"^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$")
_MAX_EVENTS = 50


class MoodleError(Exception):
    def __init__(self, function: str, code: str, message: str):
        self.function = function
        self.code = code
        self.message = message
        super().__init__(f"{function} failed ({code}): {message}")


class ToolValidationError(ValueError):
    def __init__(self, parameter: str, message: str):
        self.parameter = parameter
        super().__init__(message)


class RepeatSpec(TypedDict):
    repeats: int
    period_minutes: int


def parse_iso_datetime(value: str, parameter: str = "time") -> datetime:
    """Parse an ISO-8601 datetime only when it explicitly includes an offset."""
    if not isinstance(value, str) or not _ISO_WITH_OFFSET.fullmatch(value):
        raise ToolValidationError(
            parameter,
            "Must be an ISO-8601 datetime with a timezone offset, "
            "for example 2026-11-27T14:00:00+01:00.",
        )
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ToolValidationError(parameter, "Invalid ISO-8601 datetime.") from exc
    if parsed.utcoffset() is None:
        raise ToolValidationError(parameter, "A timezone offset is required.")
    return parsed


def _local_midnight_today() -> datetime:
    local_date = datetime.now().astimezone().date()
    return datetime.combine(local_date, datetime_time.min).astimezone()


def _timestamp(value: str, parameter: str) -> int:
    return int(parse_iso_datetime(value, parameter).timestamp())


def _iso_from_timestamp(value) -> str:
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).astimezone().isoformat()
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise MoodleError(
            "core_calendar_get_calendar_events",
            "invalid_response",
            "Moodle returned an invalid event timestamp.",
        ) from exc


class MoodleClient:
    def __init__(self, base_url: str, token: str, ws_format: str = "json"):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.ws_format = ws_format

    @classmethod
    def from_env(cls) -> "MoodleClient":
        base_url = os.environ.get("MOODLE_URL", "").strip()
        token = os.environ.get("MOODLE_TOKEN", "").strip()
        if not base_url:
            raise RuntimeError("MOODLE_URL is required.")
        if not token:
            raise RuntimeError("MOODLE_TOKEN is required.")
        return cls(base_url, token, os.environ.get("MOODLE_WS_FORMAT", "json"))

    def moodle_call(self, wsfunction: str, params: dict) -> object:
        payload = {
            "wstoken": self.token,
            "wsfunction": wsfunction,
            "moodlewsrestformat": self.ws_format,
            **params,
        }
        safe_params = {key: value for key, value in payload.items() if key != "wstoken"}
        _LOGGER.info("Moodle request %s params=%s", wsfunction, safe_params)
        request = Request(
            f"{self.base_url}/webservice/rest/server.php",
            data=urlencode(payload, doseq=True).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=15) as response:
                body = response.read()
        except HTTPError as exc:
            raise MoodleError(wsfunction, f"http_{exc.code}", "Moodle HTTP request failed.") from exc
        except (TimeoutError, URLError) as exc:
            code = "timeout" if isinstance(exc, TimeoutError) or isinstance(
                getattr(exc, "reason", None), TimeoutError
            ) else "connection_error"
            message = "Moodle request timed out after 15 seconds." if code == "timeout" else (
                "Could not connect to Moodle."
            )
            raise MoodleError(wsfunction, code, message) from exc
        try:
            result = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MoodleError(
                wsfunction, "invalid_response", "Moodle did not return valid JSON."
            ) from exc
        if isinstance(result, dict) and (result.get("exception") or result.get("errorcode")):
            raise MoodleError(
                wsfunction,
                str(result.get("errorcode") or result.get("exception")),
                str(result.get("message") or "Moodle web-service request failed."),
            )
        return result


def _output_event(event: dict) -> dict:
    start = event.get("timestart")
    modified = event.get("timemodified")
    try:
        duration_minutes = int(event.get("duration", 0)) // 60
    except (TypeError, ValueError) as exc:
        raise MoodleError(
            "core_calendar_get_calendar_events",
            "invalid_response",
            "Moodle returned an invalid event duration.",
        ) from exc
    return {
        "id": event.get("id"),
        "name": event.get("name", ""),
        "description": event.get("description", ""),
        "timestart": _iso_from_timestamp(start) if start is not None else None,
        "duration_minutes": duration_minutes,
        "eventtype": event.get("eventtype"),
        "courseid": event.get("courseid"),
        "timemodified": _iso_from_timestamp(modified) if modified is not None else None,
    }


def _result_events(result) -> list:
    if isinstance(result, dict):
        events = result.get("events", [])
    else:
        events = result
    if not isinstance(events, list):
        raise MoodleError(
            "core_calendar_get_calendar_events",
            "invalid_response",
            "Moodle returned an unexpected calendar response.",
        )
    return [event for event in events if isinstance(event, dict)]


def _tool_error(tool_name: str, error: Exception) -> dict:
    if isinstance(error, ToolValidationError):
        details = {
            "tool": tool_name,
            "parameter": error.parameter,
            "message": str(error),
        }
    elif isinstance(error, MoodleError):
        details = {
            "tool": tool_name,
            "wsfunction": error.function,
            "errorcode": error.code,
            "message": error.message,
        }
    else:
        _LOGGER.exception("Unexpected error in %s", tool_name, exc_info=error)
        details = {
            "tool": tool_name,
            "code": "internal_error",
            "message": str(error) or "The operation failed.",
        }
    return {"error": details}


def _positive_integer(value, parameter: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolValidationError(parameter, "Must be a positive integer.")
    return value


def _register_tools(server, client: MoodleClient) -> None:
    @server.tool()
    def list_courses() -> dict:
        """List your enrolled Moodle courses to resolve a course name to its id.
        Call this before creating a course or group event; no arguments are needed."""
        try:
            result = client.moodle_call("core_enrol_get_users_enrolled_courses", {})
            if not isinstance(result, list):
                raise MoodleError(
                    "core_enrol_get_users_enrolled_courses",
                    "invalid_response",
                    "Moodle returned an unexpected course response.",
                )
            return [{
                key: course.get(key)
                for key in ("id", "fullname", "shortname", "category")
            } for course in result if isinstance(course, dict)]
        except Exception as exc:
            return _tool_error("list_courses", exc)

    @server.tool()
    def get_calendar_events(
        start: str | None = None,
        end: str | None = None,
        courseid: int | None = None,
        eventtype: Literal["user", "course", "site"] | None = None,
        eventids: list[int] | None = None,
        query: str | None = None,
    ) -> dict:
        """Get calendar events in a time range, optionally filtering by course, type,
        ids, or a case-insensitive text match. Times must be ISO-8601 with an offset;
        omitted dates default to local midnight today through 30 days later."""
        try:
            start_value = start if start is not None else _local_midnight_today().isoformat()
            start_ts = _timestamp(start_value, "start")
            if end is None:
                end_ts = start_ts + 30 * 24 * 60 * 60
            else:
                end_ts = _timestamp(end, "end")
            if end_ts <= start_ts:
                raise ToolValidationError("end", "Must be later than start.")
            if eventtype not in (None, "user", "course", "site"):
                raise ToolValidationError("eventtype", "Must be user, course, or site.")
            if courseid is not None:
                _positive_integer(courseid, "courseid")
            if eventids is not None and any(
                isinstance(item, bool) or not isinstance(item, int) or item <= 0
                for item in eventids
            ):
                raise ToolValidationError("eventids", "All event ids must be positive integers.")

            params = {
                "options[timestart]": start_ts,
                "options[timeend]": end_ts,
                "options[userevents]": int(eventtype in (None, "user")),
                "options[siteevents]": int(eventtype in (None, "site")),
                "options[ignorehidden]": 1,
            }
            if courseid is not None:
                params["events[courseids][0]"] = courseid
            if eventids is not None:
                for index, eventid in enumerate(eventids):
                    params[f"events[eventids][{index}]"] = eventid

            result = client.moodle_call("core_calendar_get_calendar_events", params)
            events = _result_events(result)
            if eventtype is not None:
                events = [event for event in events if event.get("eventtype") == eventtype]
            if courseid is not None:
                events = [event for event in events if event.get("courseid") == courseid]
            if eventids is not None:
                requested_ids = set(eventids)
                events = [event for event in events if event.get("id") in requested_ids]
            if query:
                needle = query.casefold()
                events = [
                    event for event in events
                    if needle in str(event.get("name", "")).casefold()
                    or needle in str(event.get("description", "")).casefold()
                ]
            events.sort(key=lambda event: int(event.get("timestart", 0)))
            total = len(events)
            selected = events[:_MAX_EVENTS]
            return {
                "total_matching": total,
                "returned_count": len(selected),
                "truncated": total > _MAX_EVENTS,
                "events": [_output_event(event) for event in selected],
            }
        except Exception as exc:
            return _tool_error("get_calendar_events", exc)

    @server.tool()
    def create_calendar_event(
        name: str,
        timestart: str,
        eventtype: Literal["user", "course", "group"],
        description: str = "",
        duration_minutes: int = 0,
        courseid: int | None = None,
        repeat: RepeatSpec | None = None,
    ) -> dict:
        """Create one user, course, or group event. Use list_courses first for the
        course id; course/group events require courseid and user events forbid it.
        timestart must be ISO-8601 with an explicit timezone offset."""
        try:
            if not isinstance(name, str) or not name.strip():
                raise ToolValidationError("name", "Must not be empty.")
            start_ts = _timestamp(timestart, "timestart")
            if eventtype not in ("user", "course", "group"):
                raise ToolValidationError("eventtype", "Must be user, course, or group.")
            if eventtype in ("course", "group") and courseid is None:
                raise ToolValidationError("courseid", "Required for course and group events.")
            if eventtype == "user" and courseid is not None:
                raise ToolValidationError("courseid", "Not allowed for user events.")
            if courseid is not None:
                _positive_integer(courseid, "courseid")
            if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, int) or duration_minutes < 0:
                raise ToolValidationError("duration_minutes", "Must be a non-negative integer.")

            params = {
                "events[0][name]": name.strip(),
                "events[0][description]": description or "",
                "events[0][eventtype]": eventtype,
                "events[0][timestart]": start_ts,
                "events[0][duration]": duration_minutes * 60,
            }
            if courseid is not None:
                params["events[0][courseid]"] = courseid
            if repeat is not None:
                if not isinstance(repeat, dict):
                    raise ToolValidationError("repeat", "Must be an object.")
                repeats = repeat.get("repeats")
                period_minutes = repeat.get("period_minutes")
                if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
                    raise ToolValidationError("repeat.repeats", "Must be an integer of at least 1.")
                if (
                    isinstance(period_minutes, bool)
                    or not isinstance(period_minutes, int)
                    or period_minutes < 1
                ):
                    raise ToolValidationError(
                        "repeat.period_minutes", "Must be an integer of at least 1."
                    )
                params["events[0][repeats]"] = repeats
                params["events[0][repeat]"] = period_minutes * 60

            result = client.moodle_call("core_calendar_create_calendar_events", params)
            events = result.get("events", []) if isinstance(result, dict) else result
            created = events[0] if isinstance(events, list) and events else {}
            if not isinstance(created, dict) or created.get("id") is None:
                raise MoodleError(
                    "core_calendar_create_calendar_events",
                    "invalid_response",
                    "Moodle did not return the id of the created event.",
                )
            normalized = _output_event({
                **created,
                "name": created.get("name", name.strip()),
                "description": created.get("description", description or ""),
                "timestart": created.get("timestart", start_ts),
                "duration": created.get("duration", duration_minutes * 60),
                "eventtype": created.get("eventtype", eventtype),
                "courseid": created.get("courseid", courseid),
            })
            return normalized
        except Exception as exc:
            return _tool_error("create_calendar_event", exc)

    @server.tool()
    def update_calendar_event(
        eventid: int,
        name: str | None = None,
        description: str | None = None,
        timestart: str | None = None,
        duration_minutes: int | None = None,
    ) -> dict:
        """Update only the fields you provide on an existing calendar event.
        Omitted values remain unchanged; timestart must include an ISO-8601 timezone offset."""
        try:
            _positive_integer(eventid, "eventid")
            params = {"events[0][eventid]": eventid}
            supplied = {
                "name": name,
                "description": description,
                "timestart": timestart,
                "duration_minutes": duration_minutes,
            }
            if all(value is None for value in supplied.values()):
                raise ToolValidationError("fields", "Provide at least one field to update.")
            if name is not None:
                if not name.strip():
                    raise ToolValidationError("name", "Must not be empty.")
                params["events[0][name]"] = name
            if description is not None:
                params["events[0][description]"] = description
            if timestart is not None:
                params["events[0][timestart]"] = _timestamp(timestart, "timestart")
            if duration_minutes is not None:
                if (
                    isinstance(duration_minutes, bool)
                    or not isinstance(duration_minutes, int)
                    or duration_minutes < 0
                ):
                    raise ToolValidationError(
                        "duration_minutes", "Must be a non-negative integer."
                    )
                params["events[0][duration]"] = duration_minutes * 60
            client.moodle_call("core_calendar_update_calendar_events", params)
            return {"updated": True, "eventid": eventid}
        except Exception as exc:
            return _tool_error("update_calendar_event", exc)

    @server.tool()
    def delete_calendar_event(eventid: int) -> dict:
        """Löscht das Event endgültig und unwiderruflich. Bestätige die Löschung beim Nutzer, bevor du dieses Tool aufrufst."""
        try:
            _positive_integer(eventid, "eventid")
            client.moodle_call(
                "core_calendar_delete_calendar_events",
                {"events[0][eventid]": eventid},
            )
            return {"deleted": True, "eventid": eventid}
        except Exception as exc:
            return _tool_error("delete_calendar_event", exc)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    try:
        client = MoodleClient.from_env()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:
        print(
            "The MCP Python SDK is required. Install project dependencies with "
            "'python -m pip install -r requirements.txt'.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    server = MCPServer(
        name="moodle-calendar",
        title="Moodle Calendar MCP Server",
        description="Read and manage Moodle calendar events.",
        instructions="Use list_courses before creating course or group events. "
        "All input times must be ISO-8601 strings with an explicit timezone offset.",
    )
    _register_tools(server, client)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
