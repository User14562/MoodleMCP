"""Project-wide path constants — cross-platform (Windows / macOS / Linux).

Uses pathlib.Path(__file__).resolve() so the paths work no matter where
the project is cloned (git clone on any machine, any directory).
"""

import os
import sys
from pathlib import Path

_BUNDLE_DIR = getattr(sys, "_MEIPASS", None)
if _BUNDLE_DIR:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(
        Path(_BUNDLE_DIR) / "playwright-browsers"
    )

# moodle_mcp/paths.py → parent = moodle_mcp/, parent.parent = project root
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent

ICONS_DIR: Path = PROJECT_ROOT / "icons"
TOKEN_STORE: Path = Path.home() / ".moodle_mcp_wstoken.json"

# Local semantic index over the extracted text of Moodle course files.
INDEX_DB: Path = Path.home() / ".moodle_mcp_index.sqlite3"
