"""Message tools — core_message (conversations, notifications, send, read).

Tools: messages_list_conversations, messages_get, messages_send,
messages_mark_read, messages_delete, notifications_list,
notifications_mark_read.

messages_delete requires confirm=true (destructive).
"""

from __future__ import annotations

import json

from ..core import (
    State,
    _logged_tool,
    _positive_integer,
    moodle_ws,
)
from ..state import MoodleError, ToolValidationError


def _register_message_tools(server) -> None:
    """Register Moodle messaging (core_message) tools."""

    @server.tool()
    @_logged_tool("notifications_list")
    def notifications_list(
        query: str = "", read: str = "all", limit: int = 20, offset: int = 0,
    ) -> str:
        """List and filter the current user's Moodle system notifications.

        Arguments:
            query:  optional case-insensitive search in the subject and body.
            read:   one of "all", "read", or "unread".
            limit:  max notifications from Moodle to inspect (default 20, max 50).
            offset: pagination offset.
        """
        try:
            if not isinstance(query, str):
                raise ToolValidationError("query", "Must be text.")
            if not isinstance(read, str) or read not in {"all", "read", "unread"}:
                raise ToolValidationError(
                    "read", "Must be 'all', 'read', or 'unread'.")
            limit = min(_positive_integer(limit, "limit"), 50)
            if isinstance(offset, str) and offset.strip().isdigit():
                offset = int(offset.strip())
            if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                raise ToolValidationError(
                    "offset", "Must be a non-negative integer.")

            result = moodle_ws(
                "core_message_get_messages",
                useridto=State.userid,
                type="notifications",
                read={"all": 2, "read": 1, "unread": 0}[read],
                newestfirst=True,
                limitfrom=offset,
                limitnum=limit,
            )
            notifications = result.get("messages") if isinstance(result, dict) else None
            if isinstance(notifications, dict):
                notifications = list(notifications.values())
            if (not isinstance(notifications, list)
                    or any(not isinstance(item, dict) for item in notifications)):
                raise MoodleError(
                    "core_message_get_messages", "invalid_response",
                    "Moodle returned unexpected notification data.",
                )

            needle = query.strip().casefold()
            if needle:
                notifications = [
                    item for item in notifications
                    if isinstance(item, dict) and needle in " ".join(
                        str(item.get(field) or "")
                        for field in ("subject", "text", "smallmessage", "fullmessage")
                    ).casefold()
                ]
            return json.dumps({
                "notifications": notifications,
                "count": len(notifications),
                "offset": offset,
                "limit": limit,
                "read": read,
                "query": query,
                "warnings": result.get("warnings", []),
            }, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("notifications_mark_read")
    def notifications_mark_read(notificationid: int) -> str:
        """Mark one of your Moodle system notifications as read.

        Arguments:
            notificationid: the notification id returned by notifications_list.
        """
        try:
            notificationid = _positive_integer(notificationid, "notificationid")
            result = moodle_ws(
                "core_message_mark_notification_read",
                notificationid=notificationid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("messages_list_conversations")
    def messages_list_conversations(limit: int = 20, offset: int = 0) -> str:
        """List the current user's message conversations.

        Arguments:
            limit:  max conversations to return (default 20, max 50).
            offset: pagination offset.
        """
        try:
            result = moodle_ws(
                "core_message_get_conversations",
                userid=0,  # 0 = current user
                limitfrom=offset, limitnum=min(limit, 50),
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("messages_get")
    def messages_get(conversationid: int, limit: int = 20) -> str:
        """Get messages in a conversation.

        Arguments:
            conversationid: the conversation id from messages_list_conversations.
            limit:          max messages (default 20, max 50).
        """
        try:
            result = moodle_ws(
                "core_message_get_messages",
                userid=0, conversationid=conversationid,
                limitfrom=0, limitnum=min(limit, 50),
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("messages_send")
    def messages_send(userid: int, message: str) -> str:
        """Send a message to another user.

        Arguments:
            userid:   recipient user id (from course participant lists).
            message:  message text.
        """
        try:
            userid = _positive_integer(userid, "userid")
            if not isinstance(message, str) or not message.strip():
                raise ToolValidationError("message", "Must be non-empty text.")
            payload = {
                "messages[0][touserid]": userid,
                "messages[0][text]": message,
                "messages[0][textformat]": 1,  # FORMAT_HTML
            }
            try:
                result = moodle_ws("core_message_send_messages_to_users", **payload)
            except MoodleError as exc:
                if exc.code != "invalidrecord":
                    raise
                # Some Moodle instances do not register
                # core_message_send_messages_to_users in external_functions;
                # fall back to the legacy instant-message function.
                result = moodle_ws("core_message_send_instant_messages", **payload)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("messages_mark_read")
    def messages_mark_read(messageid: int) -> str:
        """Mark a message as read.

        Arguments:
            messageid: the message id.
        """
        try:
            result = moodle_ws(
                "core_message_mark_message_read", messageid=messageid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("messages_delete")
    def messages_delete(conversationid: int, confirm: bool = False) -> str:
        """Delete a conversation for the current user. Requires confirm=true.

        Arguments:
            conversationid: the conversation id.
            confirm:        must be true (destructive).
        """
        if not confirm:
            return json.dumps({
                "error": "Deleting a conversation is destructive. "
                         "Pass confirm=true to proceed."
            }, ensure_ascii=False)
        try:
            result = moodle_ws(
                "core_message_delete_conversation",
                userid=0, conversationid=conversationid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
