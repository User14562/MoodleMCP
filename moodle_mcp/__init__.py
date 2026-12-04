"""Moodle MCP Server — modular package.

Each tool domain lives in its own module under moodle_mcp.tools.* so the
server stays readable and the LLM sees clearly grouped tool names
(forum_*, chat_*, quiz_*, calendar_*, …).
"""

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.pycache_prefix = str(
        Path(__file__).resolve().parent.parent / "Cache" / "pycache")
