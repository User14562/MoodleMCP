"""Calendar tools — events, import/export, ICS serving.

Tools: get_calendar_events, create_calendar_event, update_calendar_event,
delete_calendar_event, import_calendar_from_url, export_calendar_ics,
get_calendar_export_url.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, time as datetime_time, timezone
from typing import Literal
from urllib.parse import urlparse

from ..core import (
    State,
    _logged_tool,
    _positive_integer,
    _CALENDAR_ICS_CACHE,
    _CALENDAR_ICS_MIN_AGE,
    _ICAL_MAX_IMPORT_BYTES,
    _ICAL_MAX_EVENTS,
    _ICAL_IMPORT_BATCH,
    _CALENDAR_MAX_EVENTS,
    _CALENDAR_ISO_WITH_OFFSET,
    moodle_ws,
    _ws_calendar_events,
    _ws_calendar_authtoken,
    _ws_calendar_export_url,
    _ws_import_calendar_events,
    _parse_ical_events,
    _build_ical,
    _calendar_ics_for_serving,
    _serve_calendar_ics_url,
)
from ..state import MoodleError, ToolValidationError, RepeatSpec, _LOGGER

class _CalendarIcsASGIWrapper:
    """ASGI wrapper serving the exported Moodle calendar as GET /calendar.ics.

    The MCP endpoint itself is unauthenticated on localhost, so this adds no new
    exposure class; with network access enabled (bind 0.0.0.0) every device on
    the LAN can read the calendar at this URL."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope.get("type") == "http" and scope.get("method") == "GET"
                and scope.get("path") == "/calendar.ics"):
            ics, error = _calendar_ics_for_serving()
            if error is not None:
                body = json.dumps({"error": error}).encode("utf-8")
                await send({"type": "http.response.start", "status": 503,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
            body = ics.encode("utf-8")
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/calendar; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def parse_iso_datetime(value: str, parameter: str = "time") -> datetime:
    """Parse an ISO-8601 datetime only when it explicitly includes an offset."""
    if not isinstance(value, str) or not _CALENDAR_ISO_WITH_OFFSET.fullmatch(value):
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


def _calendar_timestamp(value: str, parameter: str) -> int:
    return int(parse_iso_datetime(value, parameter).timestamp())


def _calendar_form_timestamp(value: str, parameter: str) -> int:
    parsed = parse_iso_datetime(value, parameter)
    if parsed.second or parsed.microsecond:
        raise ToolValidationError(
            parameter,
            "Moodle calendar forms support minute precision only.",
        )
    return int(parsed.timestamp())


def _iso_from_timestamp(value) -> str:
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).astimezone().isoformat()
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise MoodleError(
            "core_calendar_get_calendar_events",
            "invalid_response",
            "Moodle returned an invalid event timestamp.",
        ) from exc


def _output_event(event: dict) -> dict:
    start = event.get("timestart")
    modified = event.get("timemodified")
    try:
        duration_minutes = int(event.get("duration", event.get("timeduration", 0))) // 60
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
        "courseid": _event_courseid(event),
        "timemodified": _iso_from_timestamp(modified) if modified is not None else None,
    }


def _event_courseid(event: dict) -> int | None:
    courseid = event.get("courseid")
    course = event.get("course")
    if courseid is None and isinstance(course, dict):
        courseid = course.get("id")
    if courseid is None and event.get("eventtype") == "site":
        courseid = 1
    try:
        return int(courseid) if courseid is not None else None
    except (TypeError, ValueError):
        return None


def _calendar_tool_error(tool_name: str, error: Exception) -> dict:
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




def _register_calendar_tools(server) -> None:
    """Register the calendar tools (wstoken / REST only)."""

    @server.tool()
    @_logged_tool("get_calendar_events")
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
            start_ts = _calendar_timestamp(start_value, "start")
            end_ts = (
                start_ts + 30 * 24 * 60 * 60
                if end is None
                else _calendar_timestamp(end, "end")
            )
            if end_ts <= start_ts:
                raise ToolValidationError("end", "Must be later than start.")
            if eventtype not in (None, "user", "course", "site"):
                raise ToolValidationError("eventtype", "Must be user, course, or site.")
            if courseid is not None:
                _positive_integer(courseid, "courseid")
            if eventids is not None:
                for item in eventids:
                    _positive_integer(item, "eventids")

            events = _ws_calendar_events(start_ts, end_ts, courseid, eventids)
            if eventtype is not None:
                events = [event for event in events if event.get("eventtype") == eventtype]
            if courseid is not None:
                events = [event for event in events if _event_courseid(event) == courseid]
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
            selected = events[:_CALENDAR_MAX_EVENTS]
            return {
                "total_matching": total,
                "returned_count": len(selected),
                "truncated": total > _CALENDAR_MAX_EVENTS,
                "events": [_output_event(event) for event in selected],
            }
        except Exception as exc:
            return _calendar_tool_error("get_calendar_events", exc)

    @server.tool()
    @_logged_tool("create_calendar_event")
    def create_calendar_event(
        name: str,
        timestart: str,
        eventtype: Literal["user", "course", "group"],
        description: str = "",
        duration_minutes: int = 0,
        courseid: int | None = None,
        groupid: int | None = None,
        repeat: RepeatSpec | None = None,
    ) -> dict:
        """Create a user, course, or group event. Use list_courses for course ids.
        Course/group events require courseid; group events also require groupid.
        User events forbid both. timestart must be ISO-8601 with an explicit timezone offset
        and minute precision. Weekly repeats only (repeat.period_minutes = 7*24*60)."""
        try:
            if not isinstance(name, str) or not name.strip():
                raise ToolValidationError("name", "Must not be empty.")
            start_ts = _calendar_form_timestamp(timestart, "timestart")
            if eventtype not in ("user", "course", "group"):
                raise ToolValidationError("eventtype", "Must be user, course, or group.")
            if eventtype in ("course", "group") and courseid is None:
                raise ToolValidationError("courseid", "Required for course and group events.")
            if eventtype == "user" and courseid is not None:
                raise ToolValidationError("courseid", "Not allowed for user events.")
            if eventtype == "group" and groupid is None:
                raise ToolValidationError("groupid", "Required for group events.")
            if eventtype != "group" and groupid is not None:
                raise ToolValidationError("groupid", "Only allowed for group events.")
            if courseid is not None:
                _positive_integer(courseid, "courseid")
            if groupid is not None:
                _positive_integer(groupid, "groupid")
            if (
                isinstance(duration_minutes, bool)
                or not isinstance(duration_minutes, int)
                or duration_minutes < 0
            ):
                raise ToolValidationError(
                    "duration_minutes", "Must be a non-negative integer."
                )

            repeats = None
            if repeat is not None:
                if not isinstance(repeat, dict):
                    raise ToolValidationError("repeat", "Must be an object.")
                repeats = repeat.get("repeats")
                period_minutes = repeat.get("period_minutes")
                if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
                    raise ToolValidationError(
                        "repeat.repeats", "Must be an integer of at least 1."
                    )
                if (
                    isinstance(period_minutes, bool)
                    or not isinstance(period_minutes, int)
                    or period_minutes < 1
                ):
                    raise ToolValidationError(
                        "repeat.period_minutes", "Must be an integer of at least 1."
                    )
                if period_minutes != 7 * 24 * 60:
                    raise ToolValidationError(
                        "repeat.period_minutes",
                        "Weekly repeats only (7*24*60 minutes).",
                    )

            params: dict[str, str | int] = {
                "events[0][name]": name.strip(),
                "events[0][description]": description or "",
                "events[0][eventtype]": eventtype,
                "events[0][timestart]": start_ts,
                "events[0][duration]": duration_minutes * 60,
            }
            if eventtype in ("course", "group"):
                params["events[0][courseid]"] = courseid
            if eventtype == "group":
                params["events[0][groupid]"] = groupid
            if repeats is not None:
                params["events[0][repeats]"] = repeats
            result = moodle_ws("core_calendar_create_calendar_events", **params)
            created_list = (
                result.get("events") if isinstance(result, dict) else result
            )
            created = (
                created_list[0]
                if isinstance(created_list, list)
                and created_list
                and isinstance(created_list[0], dict)
                else {}
            )
            if created.get("id") is None:
                raise MoodleError(
                    "core_calendar_create_calendar_events",
                    "invalid_response",
                    "Moodle did not return the id of the created event.",
                )
            return _output_event({
                **created,
                "name": created.get("name", name.strip()),
                "description": created.get("description", description or ""),
                "timestart": created.get("timestart", start_ts),
                "duration": created.get("duration", duration_minutes * 60),
                "eventtype": created.get("eventtype", eventtype),
                "courseid": created.get("courseid", courseid),
            })
        except Exception as exc:
            return _calendar_tool_error("create_calendar_event", exc)

    @server.tool()
    @_logged_tool("update_calendar_event")
    def update_calendar_event(
        eventid: int,
        name: str | None = None,
        description: str | None = None,
        timestart: str | None = None,
        duration_minutes: int | None = None,
    ) -> dict:
        """Update supplied fields on an existing event. Omitted values remain unchanged.
        timestart must include an ISO-8601 timezone offset and minute precision."""
        try:
            _positive_integer(eventid, "eventid")
            supplied = {
                "name": name,
                "description": description,
                "timestart": timestart,
                "duration_minutes": duration_minutes,
            }
            if all(value is None for value in supplied.values()):
                raise ToolValidationError("fields", "Provide at least one field to update.")
            if name is not None and not name.strip():
                raise ToolValidationError("name", "Must not be empty.")
            start_ts = (
                _calendar_form_timestamp(timestart, "timestart")
                if timestart is not None
                else None
            )
            if duration_minutes is not None:
                if (
                    isinstance(duration_minutes, bool)
                    or not isinstance(duration_minutes, int)
                    or duration_minutes < 0
                ):
                    raise ToolValidationError(
                        "duration_minutes", "Must be a non-negative integer."
                    )
            params: dict[str, str | int] = {"events[0][eventid]": eventid}
            if name is not None:
                params["events[0][name]"] = name.strip()
            if description is not None:
                params["events[0][description]"] = description
            if start_ts is not None:
                params["events[0][timestart]"] = start_ts
            if duration_minutes is not None:
                params["events[0][duration]"] = duration_minutes * 60
            moodle_ws("core_calendar_update_calendar_events", **params)
            return {"updated": True, "eventid": eventid}
        except Exception as exc:
            return _calendar_tool_error("update_calendar_event", exc)

    @server.tool()
    @_logged_tool("delete_calendar_event")
    def delete_calendar_event(eventid: int) -> dict:
        """Permanently delete an event. Confirm the deletion with the user before calling.
        Moodle checks your account's calendar permissions before deleting it."""
        try:
            _positive_integer(eventid, "eventid")
            moodle_ws(
                "core_calendar_delete_calendar_events",
                **{"events[0][eventid]": eventid, "events[0][repeat]": 0},
            )
            return {"deleted": True, "eventid": eventid}
        except Exception as exc:
            return _calendar_tool_error("delete_calendar_event", exc)

    @server.tool()
    @_logged_tool("import_calendar_from_url")
    def import_calendar_from_url(
        url: str,
        courseid: int | None = None,
        max_events: int = 500,
    ) -> dict:
        """Import calendar events from a remote iCalendar (.ics) URL into Moodle.

        The URL must be https:// and is fetched WITHOUT any Moodle credentials.
        Events become user events, or course events when courseid is given (use
        list_courses for course ids). Events that already exist (same name and
        start time) are skipped. Times must be ISO-8601 in the .ics file;
        recurring rules (RRULE) are not imported — only the first occurrence.
        Confirm the import with the user before calling."""
        try:
            if not isinstance(url, str) or not url.strip():
                raise ToolValidationError(
                    "url", "Must be an https:// URL of an .ics calendar file.")
            url = url.strip()
            parsed_url = urlparse(url)
            if parsed_url.scheme != "https" or not parsed_url.netloc:
                raise ToolValidationError("url", "Only https:// URLs are allowed.")
            if courseid is not None:
                courseid = _positive_integer(courseid, "courseid")
            if (isinstance(max_events, bool) or not isinstance(max_events, int)
                    or max_events < 1 or max_events > _ICAL_MAX_EVENTS):
                raise ToolValidationError(
                    "max_events", f"Must be an integer between 1 and {_ICAL_MAX_EVENTS}.")
            import requests
            try:
                response = requests.get(url, timeout=30, stream=True)
            except requests.exceptions.RequestException as exc:
                raise RuntimeError("Could not fetch the calendar URL.") from exc
            if response.status_code != 200:
                status = response.status_code
                response.close()
                raise RuntimeError(f"The calendar URL returned HTTP {status}.")
            content = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                content.extend(chunk)
                if len(content) > _ICAL_MAX_IMPORT_BYTES:
                    response.close()
                    raise ValueError(
                        f"The calendar file exceeds the {_ICAL_MAX_IMPORT_BYTES}-byte limit.")
            response.close()
            text = bytes(content).decode("utf-8", errors="replace")
            parsed_events = _parse_ical_events(text)
            total_parsed = len(parsed_events)
            if len(parsed_events) > max_events:
                parsed_events = parsed_events[:max_events]
            summary = _ws_import_calendar_events(parsed_events, courseid)
            return {
                "source": url,
                "parsed_events": total_parsed,
                "imported": summary["imported"],
                "created_event_ids": summary["created_event_ids"],
                "skipped_existing": summary["skipped_existing"],
                "errors": summary["errors"],
                "eventtype": "course" if courseid is not None else "user",
                "courseid": courseid,
            }
        except Exception as exc:
            return _calendar_tool_error("import_calendar_from_url", exc)

    @server.tool()
    @_logged_tool("export_calendar_ics")
    def export_calendar_ics(
        start: str | None = None,
        end: str | None = None,
        courseid: int | None = None,
        save_dir: str = "",
        filename: str = "",
        max_inline_chars: int = 50000,
    ) -> dict:
        """Export calendar events as an iCalendar (.ics) file (RFC 5545).

        Times must be ISO-8601 with an offset; omitted dates default to
        90 days back through 365 days ahead. Returns the .ics text (capped at
        max_inline_chars) and, when save_dir is given, also saves it to disk.
        The saved file can be imported into any calendar app."""
        try:
            today_ts = int(_local_midnight_today().timestamp())
            start_ts = (_calendar_timestamp(start, "start") if start is not None
                        else today_ts - 90 * 86400)
            end_ts = (_calendar_timestamp(end, "end") if end is not None
                      else today_ts + 365 * 86400)
            if end_ts <= start_ts:
                raise ToolValidationError("end", "Must be later than start.")
            if courseid is not None:
                courseid = _positive_integer(courseid, "courseid")
            if (isinstance(max_inline_chars, bool) or not isinstance(max_inline_chars, int)
                    or max_inline_chars < 0):
                raise ToolValidationError(
                    "max_inline_chars", "Must be a non-negative integer.")
            events = _ws_calendar_events(start_ts, end_ts, courseid, None)
            events.sort(key=lambda event: int(event.get("timestart", 0)))
            ics = _build_ical(events)
            _CALENDAR_ICS_CACHE.update(ics=ics, generated_at=time.time(),
                                       events=len(events))
            result: dict = {
                "events_exported": len(events),
                "ics_chars": len(ics),
                "truncated": len(ics) > max_inline_chars,
                "ics": ics[:max_inline_chars],
            }
            if save_dir:
                name = re.sub(r"[^A-Za-z0-9._-]", "_",
                              filename or "moodle-calendar.ics")
                os.makedirs(save_dir, exist_ok=True)
                path = os.path.abspath(os.path.join(save_dir, name))
                with open(path, "w", encoding="utf-8", newline="") as handle:
                    handle.write(ics)
                result["saved_to"] = path
            return result
        except Exception as exc:
            return _calendar_tool_error("export_calendar_ics", exc)

    @server.tool()
    @_logged_tool("get_calendar_export_url")
    def get_calendar_export_url(
        preset_what: Literal["all", "courses"] = "all",
        preset_time: Literal["thisweek", "thismonth", "monthnext", "recentupcoming",
                             "custom"] = "recentupcoming",
        start: str | None = None,
        end: str | None = None,
    ) -> dict:
        """Get Moodle's native iCal export URL for your calendar (subscription link) —
        the same URL the Moodle UI shows under Calendar → Export calendar → Get URL:
        /calendar/export_execute.php?userid=…&authtoken=…&preset_what=…&preset_time=…

        The export token is read via core_calendar_get_calendar_export_token. When the
        site does not expose it, this MCP server hosts the exported calendar itself at
        http://<host>:<port>/calendar.ics and that URL is returned instead
        (served_by="moodle-mcp-server"). Either URL works without a login for anyone
        who has it — share it only with trusted calendar apps.

        preset_what/preset_time select the range of the native URL ('custom' uses
        start/end). Passing start/end (ISO-8601 with offset) implies preset_time=
        'custom'; they also set the range of the server-hosted fallback (default:
        90 days back through 365 days ahead)."""
        try:
            if preset_what not in ("all", "courses"):
                raise ToolValidationError("preset_what", "Must be 'all' or 'courses'.")
            allowed_times = ("thisweek", "thismonth", "monthnext", "recentupcoming", "custom")
            if preset_time not in allowed_times:
                raise ToolValidationError(
                    "preset_time",
                    "Must be one of: " + ", ".join(allowed_times) + ".")
            start_ts = _calendar_timestamp(start, "start") if start is not None else None
            end_ts = _calendar_timestamp(end, "end") if end is not None else None
            if start is not None or end is not None:
                preset_time = "custom"
            if preset_time == "custom":
                today_ts = int(_local_midnight_today().timestamp())
                if start_ts is None:
                    start_ts = today_ts - 90 * 86400
                if end_ts is None:
                    end_ts = today_ts + 365 * 86400
                if end_ts <= start_ts:
                    raise ToolValidationError("end", "Must be later than start.")
            native = _ws_calendar_export_url(preset_what, preset_time,
                                             start_ts=start_ts, end_ts=end_ts)
            if native.get("export_url"):
                return native
            served = _serve_calendar_ics_url(start_ts=start_ts, end_ts=end_ts)
            if served is not None:
                return {
                    **served,
                    "native_export_url": None,
                    "note": "This Moodle does not expose the calendar export token via "
                            "web services, so the URL above is served by this MCP server "
                            "and hosts the current calendar export. " + served["note"],
                }
            return native
        except Exception as exc:
            return _calendar_tool_error("get_calendar_export_url", exc)


