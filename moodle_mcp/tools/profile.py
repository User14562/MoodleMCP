"""Moodle profile tools — read visible profiles and update the current user."""

from __future__ import annotations

import json
import os
import re

from ..core import State, _logged_tool, moodle_ws, ws_site_info
from ..state import MoodleError, ToolValidationError, _MY_FILES_MAX_UPLOAD_BYTES

_PROFILE_UPDATE_FIELDS = {
    "firstname",
    "lastname",
    "email",
    "maildisplay",
    "city",
    "country",
    "timezone",
    "description",
    "userpicture",
    "firstnamephonetic",
    "lastnamephonetic",
    "middlename",
    "alternatename",
    "interests",
    "idnumber",
    "institution",
    "department",
    "phone1",
    "phone2",
    "address",
    "lang",
    "calendartype",
    "theme",
    "mailformat",
}


def _current_user_id() -> int:
    if not State.userid:
        ws_site_info()
    if not State.userid:
        raise MoodleError(
            "core_webservice_get_site_info",
            "missing_userid",
            "Moodle did not return the current user's id.",
        )
    return _positive_id(State.userid, "user_id")


def _positive_id(value: int, parameter: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolValidationError(parameter, "Must be a positive Moodle user id.")
    return value


def _profile_by_id(user_id: int) -> dict:
    users = moodle_ws(
        "core_user_get_users_by_field",
        field="id",
        **{"values[0]": user_id},
    )
    if not isinstance(users, list):
        raise MoodleError(
            "core_user_get_users_by_field",
            "invalid_response",
            "Moodle returned an unexpected profile response.",
        )
    for user in users:
        if isinstance(user, dict) and user.get("id") == user_id:
            return user
    raise ToolValidationError(
        "user_id",
        f"Profile {user_id} was not found or is not visible to this Moodle account.",
    )


def _profile_update_payload(user_id: int, fields: dict) -> dict:
    if not isinstance(fields, dict) or not fields:
        raise ToolValidationError("fields", "Must be a non-empty object.")

    unknown = sorted(set(fields) - _PROFILE_UPDATE_FIELDS - {"customfields"})
    if unknown:
        raise ToolValidationError(
            "fields",
            "Unsupported profile fields for Moodle's token API: " + ", ".join(unknown),
        )

    payload = {"users[0][id]": user_id}
    for name in sorted(_PROFILE_UPDATE_FIELDS.intersection(fields)):
        value = fields[name]
        if name == "userpicture":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ToolValidationError(
                    "fields.userpicture",
                    "Must be a non-negative draft item id (0 removes the picture).",
                )
        elif not isinstance(value, str):
            raise ToolValidationError(f"fields.{name}", "Must be a string.")
        payload[f"users[0][{name}]"] = value

    customfields = fields.get("customfields", {})
    if not isinstance(customfields, dict):
        raise ToolValidationError("fields.customfields", "Must map profile-field shortnames to strings.")
    for index, (shortname, value) in enumerate(customfields.items()):
        if not isinstance(shortname, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", shortname):
            raise ToolValidationError("fields.customfields", "Invalid profile-field shortname.")
        if not isinstance(value, str):
            raise ToolValidationError(
                f"fields.customfields.{shortname}",
                "Must be a string.",
            )
        payload[f"users[0][customfields][{index}][type]"] = shortname
        payload[f"users[0][customfields][{index}][value]"] = value

    if len(payload) == 1:
        raise ToolValidationError("fields", "No profile values were supplied.")
    return payload


def _profile_preferences_payload(
    preferences: dict,
    emailstop: bool | None,
) -> dict:
    if not isinstance(preferences, dict):
        raise ToolValidationError("preferences", "Must map preference names to values.")
    if not preferences and emailstop is None:
        raise ToolValidationError(
            "preferences",
            "Supply at least one preference or emailstop value.",
        )
    if emailstop is not None and not isinstance(emailstop, bool):
        raise ToolValidationError("emailstop", "Must be a boolean.")

    payload = {}
    if emailstop is not None:
        payload["emailstop"] = emailstop
    for index, (name, value) in enumerate(preferences.items()):
        if not isinstance(name, str) or not name:
            raise ToolValidationError("preferences", "Preference names must not be empty.")
        if value is None:
            payload[f"preferences[{index}][type]"] = name
            continue
        if isinstance(value, bool):
            value = "1" if value else "0"
        if not isinstance(value, str):
            raise ToolValidationError(f"preferences.{name}", "Must be a string or boolean.")
        payload[f"preferences[{index}][type]"] = name
        payload[f"preferences[{index}][value]"] = value
    return payload


def _upload_profile_picture(file_path: str) -> int:
    import requests

    if not isinstance(file_path, str) or not file_path.strip():
        raise ToolValidationError("picture_file_path", "Must be a local image file path.")
    path = os.path.abspath(os.path.expanduser(file_path))
    if not os.path.isfile(path):
        raise ToolValidationError("picture_file_path", "The image file does not exist.")
    if os.path.getsize(path) <= 0:
        raise ToolValidationError("picture_file_path", "The image file is empty.")
    if os.path.getsize(path) > _MY_FILES_MAX_UPLOAD_BYTES:
        raise ToolValidationError(
            "picture_file_path",
            f"The image file exceeds the {_MY_FILES_MAX_UPLOAD_BYTES}-byte upload limit.",
        )

    try:
        with open(path, "rb") as image_file:
            response = requests.post(
                f"{State.base_url}/webservice/upload.php",
                params={"token": State.wstoken},
                files={"file_1": (os.path.basename(path), image_file)},
                timeout=120,
            )
    except requests.exceptions.RequestException as exc:
        raise MoodleError(
            "webservice/upload.php",
            "connection_error",
            "Could not upload the profile image to Moodle.",
        ) from exc

    if response.status_code >= 400:
        raise MoodleError(
            "webservice/upload.php",
            f"http_{response.status_code}",
            f"Moodle rejected the profile image upload (HTTP {response.status_code}).",
        )
    try:
        uploaded = response.json()
    except ValueError as exc:
        raise MoodleError(
            "webservice/upload.php",
            "invalid_response",
            "Moodle returned an unexpected image upload response.",
        ) from exc
    if isinstance(uploaded, dict) and uploaded.get("error"):
        raise MoodleError(
            "webservice/upload.php",
            "upload_failed",
            str(uploaded["error"]),
        )
    if not isinstance(uploaded, list) or not uploaded or not isinstance(uploaded[0], dict):
        raise MoodleError(
            "webservice/upload.php",
            "invalid_response",
            "Moodle returned an unexpected image upload response.",
        )
    try:
        item_id = int(uploaded[0]["itemid"])
    except (KeyError, TypeError, ValueError) as exc:
        raise MoodleError(
            "webservice/upload.php",
            "invalid_response",
            "Moodle returned an invalid image draft item id.",
        ) from exc
    if item_id <= 0:
        raise MoodleError(
            "webservice/upload.php",
            "invalid_response",
            "Moodle returned an invalid image draft item id.",
        )
    return item_id


def _register_profile_tools(server) -> None:
    """Register token-based Moodle profile tools."""

    @server.tool()
    @_logged_tool("profile_get")
    def profile_get(user_id: int = 0) -> str:
        """Read your own profile or another profile visible to your Moodle account.

        Omit user_id (or pass 0) for your profile. Other user profiles are read-only.
        """
        try:
            if isinstance(user_id, bool):
                raise ToolValidationError("user_id", "Must be 0 or a positive Moodle user id.")
            current_user_id = _current_user_id()
            requested_id = current_user_id if user_id == 0 else _positive_id(user_id, "user_id")
            profile = _profile_by_id(requested_id)
            return json.dumps({
                "profile": profile,
                "is_current_user": requested_id == current_user_id,
                "update_api_fields": sorted(_PROFILE_UPDATE_FIELDS | {"customfields"})
                if requested_id == current_user_id else [],
                "preferences_can_be_updated": requested_id == current_user_id,
            }, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("profile_search")
    def profile_search(query: str, limit: int = 20) -> str:
        """Search Moodle's visible user directory; results are read-only.

        Use profile_get(user_id=...) to read a matched profile.
        """
        try:
            if not isinstance(query, str) or len(query.strip()) < 2:
                raise ToolValidationError("query", "Enter at least two characters.")
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise ToolValidationError("limit", "Must be a positive integer.")
            limit = min(limit, 50)
            result = moodle_ws(
                "core_message_message_search_users",
                userid=_current_user_id(),
                search=query.strip(),
                limitfrom=0,
                limitnum=limit,
            )
            if not isinstance(result, dict):
                raise MoodleError(
                    "core_message_message_search_users",
                    "invalid_response",
                    "Moodle returned an unexpected user-search response.",
                )
            matches = []
            seen = set()
            for key in ("contacts", "noncontacts"):
                users = result.get(key, [])
                if not isinstance(users, list):
                    continue
                for user in users:
                    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
                        continue
                    if user["id"] not in seen:
                        seen.add(user["id"])
                        matches.append(user)
            ids = [user["id"] for user in matches[:limit]]
            if not ids:
                return json.dumps({"count": 0, "profiles": []}, ensure_ascii=False, indent=2)
            fields = {
                f"values[{index}]": user_id
                for index, user_id in enumerate(ids)
            }
            profiles = moodle_ws(
                "core_user_get_users_by_field",
                field="id",
                **fields,
            )
            if not isinstance(profiles, list):
                raise MoodleError(
                    "core_user_get_users_by_field",
                    "invalid_response",
                    "Moodle returned an unexpected profile-search response.",
                )
            return json.dumps({
                "count": len(profiles),
                "profiles": profiles,
            }, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("profile_update")
    def profile_update(
        fields: dict,
        picture_file_path: str = "",
    ) -> str:
        """Update supported fields on your own Moodle profile via the wstoken.

        Moodle may require the token's account to have the system-level
        moodle/user:update capability. Custom profile fields use
        {"customfields": {"shortname": "value"}}. Set picture_file_path to a
        local image path to replace your profile image.
        """
        try:
            user_id = _current_user_id()
            update_fields = dict(fields) if isinstance(fields, dict) else fields
            if picture_file_path:
                if not isinstance(update_fields, dict):
                    raise ToolValidationError("fields", "Must be an object.")
                if "userpicture" in update_fields:
                    raise ToolValidationError(
                        "picture_file_path",
                        "Do not combine a profile image upload with fields.userpicture.",
                    )
                update_fields["userpicture"] = _upload_profile_picture(picture_file_path)
            payload = _profile_update_payload(user_id, update_fields)
            result = moodle_ws("core_user_update_users", **payload)
            if not isinstance(result, dict) or not isinstance(result.get("warnings"), list):
                raise MoodleError(
                    "core_user_update_users",
                    "invalid_response",
                    "Moodle returned an unexpected profile-update response.",
                )
            warnings = result["warnings"]
            if warnings:
                return json.dumps({
                    "error": "Moodle did not update the profile.",
                    "warnings": warnings,
                }, ensure_ascii=False, indent=2)
            return json.dumps({
                "updated": True,
                "user_id": user_id,
                "updated_fields": sorted(update_fields),
            }, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("profile_update_preferences")
    def profile_update_preferences(
        preferences: dict[str, str | bool | None],
        emailstop: bool | None = None,
    ) -> str:
        """Update only your own Moodle user preferences via the wstoken.

        For example, pass {"preference_name": "value"} or set emailstop=true
        to disable message/email notifications. Set a preference to null to remove it.
        """
        try:
            payload = _profile_preferences_payload(preferences, emailstop)
            moodle_ws("core_user_update_user_preferences", **payload)
            return json.dumps({
                "updated": True,
                "preferences": sorted(preferences),
                "emailstop": emailstop,
            }, ensure_ascii=False, indent=2)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
