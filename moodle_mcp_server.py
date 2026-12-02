#!/usr/bin/env python3
"""Moodle MCP Server — entry point (project root).

The server lives in the :mod:`moodle_mcp` package. All project paths
(icons, config) are resolved relative to the project root via
``moodle_mcp/paths.py`` using ``Path(__file__).resolve()``, so this works
after ``git clone`` on any machine (Windows / macOS / Linux).

Run with:  python moodle_mcp_server.py
or:        python -m moodle_mcp
"""

from moodle_mcp.server import main

if __name__ == "__main__":
    main()
