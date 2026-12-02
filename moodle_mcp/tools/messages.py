"""Message tools — core_message (conversations, send, read).

Tools: messages_list_conversations, messages_get, messages_send,
messages_mark_read, messages_delete.

messages_delete requires confirm=true (destructive).
"""

from __future__ import annotations

import json

from ..core import (
    _logged_tool,
    moodle_ws,
)


def _register_message_tools(server) -> None:
    """Register Moodle messaging (core_message) tools."""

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
            result = moodle_ws(
                "core_message_send_messages_to_users",
                messages=[{
                    "touserid": userid,
                    "text": message,
                    "textformat": 1,  # FORMAT_HTML
                }],
            )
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
