"""Application paths for source runs and PyInstaller builds."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

_BUNDLE_DIR = (
    Path(getattr(sys, "_MEIPASS", ""))
    if getattr(sys, "_MEIPASS", None) else None
)

if getattr(sys, "frozen", False):
    APP_ROOT = Path(sys.executable).resolve().parent
    RESOURCE_ROOT = _BUNDLE_DIR or APP_ROOT
else:
    APP_ROOT = Path(__file__).resolve().parent.parent
    RESOURCE_ROOT = APP_ROOT

# Retained for callers that use this name for the writable application root.
PROJECT_ROOT: Path = APP_ROOT

CACHE_DIR: Path = APP_ROOT / "Cache"
CONFIG_DIR: Path = APP_ROOT / "Config"
SETTINGS_FILE: Path = CONFIG_DIR / "settings.json"
TOKEN_STORE: Path = CONFIG_DIR / "wstoken.json"
INDEX_DB: Path = CACHE_DIR / "index.sqlite3"
PLAYWRIGHT_BROWSERS_DIR: Path = CACHE_DIR / "playwright-browsers"
TESSERACT_BIN: Path = CACHE_DIR / "bin" / "tesseract.exe"
ICONS_DIR: Path = RESOURCE_ROOT / "icons"

LEGACY_TOKEN_STORE: Path = Path.home() / ".moodle_mcp_wstoken.json"
LEGACY_INDEX_DB: Path = Path.home() / ".moodle_mcp_index.sqlite3"
LEGACY_TESSERACT_BIN: Path = (
    Path.home() / ".moodle_mcp" / "bin" / "tesseract.exe")

if _BUNDLE_DIR:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(
        RESOURCE_ROOT / "playwright-browsers")
else:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(PLAYWRIGHT_BROWSERS_DIR)


def ensure_app_dirs() -> None:
    """Create writable directories and migrate the old index and Tesseract copy."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_index()
    _migrate_legacy_tesseract()


def _migrate_legacy_index() -> None:
    if INDEX_DB.exists() or not LEGACY_INDEX_DB.exists():
        return
    for suffix in ("-wal", "-shm", ""):
        source = Path(str(LEGACY_INDEX_DB) + suffix)
        if source.exists():
            target = Path(str(INDEX_DB) + suffix)
            if not target.exists():
                shutil.move(str(source), str(target))


def _migrate_legacy_tesseract() -> None:
    if LEGACY_TESSERACT_BIN.is_file() and not TESSERACT_BIN.exists():
        TESSERACT_BIN.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(LEGACY_TESSERACT_BIN, TESSERACT_BIN)
