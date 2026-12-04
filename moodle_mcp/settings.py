"""Persistent, validated application settings."""

from __future__ import annotations

import json
import os
import tempfile

from .paths import CONFIG_DIR, SETTINGS_FILE, ensure_app_dirs
from .state import _LOGGER

_DEFAULTS = {
    "auto_start_server": True,
    "network_enabled": False,
    "port": 8765,
    "auto_update_check": True,
    "theme": "system",  # "system" | "light" | "dark"
}
_VALID_THEMES = ("system", "light", "dark")
_VALID_PORTS = range(8765, 8776)


def load_settings() -> dict:
    """Load settings, reporting malformed individual values and using defaults."""
    ensure_app_dirs()
    try:
        with SETTINGS_FILE.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        save_settings(**_DEFAULTS)
        return dict(_DEFAULTS)
    except (OSError, json.JSONDecodeError) as exc:
        _LOGGER.warning("Could not read settings from %s: %s", SETTINGS_FILE, exc)
        return dict(_DEFAULTS)

    if not isinstance(data, dict):
        _LOGGER.warning("Settings in %s are not a JSON object; using defaults.",
                        SETTINGS_FILE)
        return dict(_DEFAULTS)

    settings = dict(_DEFAULTS)
    for key in ("auto_start_server", "network_enabled", "auto_update_check"):
        if key in data:
            if isinstance(data[key], bool):
                settings[key] = data[key]
            else:
                _LOGGER.warning("Invalid %s in %s; using its default.",
                                key, SETTINGS_FILE)

    port = data.get("port", _DEFAULTS["port"])
    if isinstance(port, int) and not isinstance(port, bool) and port in _VALID_PORTS:
        settings["port"] = port
    elif "port" in data:
        _LOGGER.warning("Invalid port in %s; using %s.",
                        SETTINGS_FILE, _DEFAULTS["port"])

    theme = data.get("theme", _DEFAULTS["theme"])
    if theme in _VALID_THEMES:
        settings["theme"] = theme
    elif "theme" in data:
        _LOGGER.warning("Invalid theme in %s; using %s.",
                        SETTINGS_FILE, _DEFAULTS["theme"])
    return settings


def save_settings(*, auto_start_server: bool, network_enabled: bool, port: int,
                  auto_update_check: bool = True, theme: str = "system") -> None:
    """Atomically save the user's GUI preferences in Config/settings.json."""
    if not isinstance(auto_start_server, bool):
        raise ValueError("auto_start_server must be a boolean.")
    if not isinstance(network_enabled, bool):
        raise ValueError("network_enabled must be a boolean.")
    if isinstance(port, bool) or not isinstance(port, int) or port not in _VALID_PORTS:
        raise ValueError("port must be between 8765 and 8775.")
    if not isinstance(auto_update_check, bool):
        raise ValueError("auto_update_check must be a boolean.")
    if theme not in _VALID_THEMES:
        raise ValueError("theme must be one of 'system', 'light', 'dark'.")

    ensure_app_dirs()
    payload = {
        "version": 1,
        "auto_start_server": auto_start_server,
        "network_enabled": network_enabled,
        "port": port,
        "auto_update_check": auto_update_check,
        "theme": theme,
    }
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=".settings-", suffix=".tmp", dir=str(CONFIG_DIR))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, SETTINGS_FILE)
    except Exception:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
        raise
