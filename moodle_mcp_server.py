#!/usr/bin/env python3
"""Backwards-compatible entry point.

The server now lives in the :mod:`moodle_mcp` package — each tool domain
(forum, chat, quiz, calendar, …) has its own module under
``moodle_mcp/tools/`` so the MCP server stays readable and the LLM sees
clearly grouped tool names (forum_*, chat_*, quiz_*, …).

Run with:  python moodle_mcp_server.py   (unchanged)
or:        python -m moodle_mcp
"""

from moodle_mcp.server import main

if __name__ == "__main__":
    main()
