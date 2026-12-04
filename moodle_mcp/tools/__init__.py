"""Tool registration dispatcher.

Each domain module exposes ``_register_<domain>_tools(server)``.
Call :func:`register_all_tools` once from the server bootstrap to attach
every curated Moodle tool to the MCP server object.
"""

from __future__ import annotations

from .calendar import _register_calendar_tools
from .courses import _register_course_tools
from .files import _register_file_tools
from .myfiles import _register_myfiles_tools
from .assignments import _register_assignment_tools
from .forum import _register_forum_tools
from .chat import _register_chat_tools
from .quiz import _register_quiz_tools
from .wiki import _register_wiki_tools
from .messages import _register_message_tools
from .book import _register_book_tools
from .publication import _register_publication_tools
from .search_index import _register_index_tools
from .profile import _register_profile_tools
from .updater import _register_updater_tools


def register_all_tools(server) -> None:
    """Register every tool domain on the MCP server object."""
    _register_course_tools(server)
    _register_file_tools(server)
    _register_assignment_tools(server)
    _register_calendar_tools(server)
    _register_myfiles_tools(server)
    _register_forum_tools(server)
    _register_chat_tools(server)
    _register_quiz_tools(server)
    _register_wiki_tools(server)
    _register_message_tools(server)
    _register_book_tools(server)
    _register_publication_tools(server)
    _register_index_tools(server)
    _register_profile_tools(server)
    _register_updater_tools(server)
