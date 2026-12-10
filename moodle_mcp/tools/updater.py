"""Updater MCP tools — check GitHub for updates and install them."""

from __future__ import annotations

import json
import threading

from ..state import _logged_tool
from .. import updater


def _register_updater_tools(server) -> None:
    """Register the updater tools on the MCP server object."""

    @server.tool()
    @_logged_tool("check_update")
    def check_update() -> str:
        """Check GitHub for a newer release of MoodleMCP.

        Returns the current version, the latest release tag on GitHub,
        whether an update is available, the release page URL, the release
        notes and the direct download URL of the release asset.  Works both
        for source checkouts and the frozen Windows EXE.
        """
        try:
            info = updater.check_for_update()
            return json.dumps(info, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("install_update")
    def install_update(confirm: bool = False) -> str:
        """Download and install the latest update from GitHub.

        State-changing: requires confirm=true.  In source mode the project
        is updated via git (or a GitHub zip download) and the process then
        restarts itself.  In the frozen Windows executable the new
        MoodleMCP.exe is downloaded and swapped in by a helper script after
        this process exits; the app restarts automatically.  Frozen macOS
        and Linux builds cannot self-update — the tool returns the release
        page URL so the user can install the new version manually.  The MCP
        connection will drop during the restart — reconnect afterwards.
        """
        if confirm is not True:
            return json.dumps({
                "error": "This tool is state-changing. Pass confirm=true to "
                         "download and install the update.",
            }, ensure_ascii=False)
        try:
            info = updater.check_for_update()
            if info.get("error"):
                return json.dumps({"error": info["error"]}, ensure_ascii=False)
            if not info.get("update_available"):
                return json.dumps({
                    "status": "up_to_date",
                    "current_version": info.get("current_version", ""),
                }, ensure_ascii=False, indent=2)

            result = updater.apply_update(info)
            if result.get("error"):
                return json.dumps({"error": result["error"]}, ensure_ascii=False)

            if result.get("restart_required") or result.get("status") == "update_started":
                # Give the MCP layer a moment to flush the response, then
                # restart (source) or exit (frozen — helper script restarts).
                def _restart():
                    if getattr(__import__("sys"), "frozen", False):
                        # Frozen mode already exits inside apply_update; this
                        # is only a safety net.
                        import os
                        os._exit(0)
                    else:
                        updater.restart_application()
                threading.Timer(1.5, _restart).start()
                result["message"] = (
                    "Update installed. The application restarts now — "
                    "reconnect your MCP client afterwards."
                )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
