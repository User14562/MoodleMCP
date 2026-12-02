"""Chat tools — mod_chat (Moodle chat activity).

Tools: chat_login, chat_send, chat_logout, chat_get_sessions, chat_get_messages.

Session-based: chat_login must be called first; the returned chat session id
(sid) is required by chat_send and chat_get_messages.
"""

from __future__ import annotations

import json

from ..core import (
    State,
    _logged_tool,
    moodle_ws,
)
from ..state import MoodleError


def _register_chat_tools(server) -> None:
    """Register Moodle chat (mod_chat) tools."""

    @server.tool()
    @_logged_tool("chat_login")
    def chat_login(chatid: int) -> str:
        """Log into a Moodle chat activity and get a session id (sid).

        Arguments:
            chatid: the chat instance id (from list_section_files, the 'instance'
                    field of a module with type='chat').

        Returns JSON with 'sid' — pass it to chat_send / chat_get_messages.
        The sid is valid for the current chat session only."""
        try:
            result = moodle_ws("mod_chat_login_user", chatid=chatid, groupid=0)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("chat_send")
    def chat_send(chatid: int, sid: str, message: str) -> str:
        """Send a message to a Moodle chat session.

        Arguments:
            chatid:  the chat instance id.
            sid:     session id from chat_login.
            message: the text to send.

        Returns JSON confirming the message was delivered."""
        try:
            result = moodle_ws(
                "mod_chat_send_chat_message",
                chatid=chatid, sid=sid, message=message,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("chat_get_messages")
    def chat_get_messages(chatid: int, sid: str) -> str:
        """Fetch the latest messages from a chat session.

        Arguments:
            chatid: the chat instance id.
            sid:    session id from chat_login.

        Returns JSON with the chat messages (user, time, text)."""
        try:
            result = moodle_ws(
                "mod_chat_get_chat_latest_messages",
                chatid=chatid, sid=sid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("chat_logout")
    def chat_logout(chatid: int, sid: str) -> str:
        """Log out of a chat session.

        Arguments:
            chatid: the chat instance id.
            sid:    session id from chat_login.
        """
        try:
            result = moodle_ws("mod_chat_logout_user", chatid=chatid, sid=sid)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("chat_get_sessions")
    def chat_get_sessions(chatid: int) -> str:
        """List the active sessions/users in a Moodle chat activity.

        Arguments:
            chatid: the chat instance id.

        Returns JSON with the list of active chat sessions."""
        try:
            result = moodle_ws("mod_chat_get_sessions", chatid=chatid)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
