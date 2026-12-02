"""Project-wide path constants — cross-platform (Windows / macOS / Linux).

Uses pathlib.Path(__file__).resolve() so the paths work no matter where
the project is cloned (git clone on any machine, any directory).
"""

from pathlib import Path

# moodle_mcp/paths.py → parent = moodle_mcp/, parent.parent = project root
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent

ICONS_DIR: Path = PROJECT_ROOT / "icons"
TOKEN_STORE: Path = Path.home() / ".moodle_mcp_wstoken.json"
