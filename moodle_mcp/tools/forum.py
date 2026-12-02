"""Forum tools — mod_forum (discussions and posts).

Tools: forum_list_discussions, forum_get_posts, forum_get_post, forum_info,
forum_add_discussion, forum_reply, forum_update_post, forum_delete_own_post.

Write operations (add/reply/update/delete) target only the user's own posts;
Moodle enforces capabilities server-side.
"""

from __future__ import annotations

import json

from ..core import (
    _logged_tool,
    moodle_ws,
)


def _register_forum_tools(server) -> None:
    """Register Moodle forum (mod_forum) tools."""

    @server.tool()
    @_logged_tool("forum_list_discussions")
    def forum_list_discussions(forumid: int, page: int = 0, perpage: int = 20) -> str:
        """List discussions in a forum.

        Arguments:
            forumid: the forum instance id (module type='forum').
            page:    zero-based page number.
            perpage: discussions per page (max 50).
        """
        try:
            result = moodle_ws(
                "mod_forum_get_forum_discussions_paginated",
                forumid=forumid, page=page, perpage=min(perpage, 50),
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("forum_get_posts")
    def forum_get_posts(discussionid: int, sortby: str = "created", sortdirection: str = "DESC") -> str:
        """Get all posts in a discussion thread.

        Arguments:
            discussionid: the discussion id from forum_list_discussions.
            sortby:       'created', 'modified' or 'mailed'.
            sortdirection: 'ASC' or 'DESC'.
        """
        try:
            result = moodle_ws(
                "mod_forum_get_discussion_posts",
                discussionid=discussionid, sortby=sortby, sortdirection=sortdirection,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("forum_get_post")
    def forum_get_post(postid: int) -> str:
        """Get a single forum post by id (with attachments info)."""
        try:
            result = moodle_ws("mod_forum_get_discussion_post", postid=postid)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("forum_info")
    def forum_info(forumid: int) -> str:
        """Get forum access information and whether the user can add discussions."""
        try:
            result = moodle_ws(
                "mod_forum_get_forum_access_information", forumid=forumid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("forum_add_discussion")
    def forum_add_discussion(
        forumid: int, subject: str, message: str,
        options: dict | None = None,
    ) -> str:
        """Start a new discussion in a forum.

        Arguments:
            forumid:  the forum instance id.
            subject:  discussion subject.
            message:  post text (HTML allowed).
            options:  optional dict, e.g. {"pinned": true, "lockdiscussion": true}.
        """
        try:
            kwargs = {"forumid": forumid, "subject": subject, "message": message}
            if options:
                kwargs["options"] = options
            result = moodle_ws("mod_forum_add_discussion", **kwargs)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("forum_reply")
    def forum_reply(postid: int, subject: str, message: str) -> str:
        """Reply to an existing forum post.

        Arguments:
            postid:   the parent post id.
            subject:  reply subject (can be 'Re: …').
            message:  reply text.
        """
        try:
            result = moodle_ws(
                "mod_forum_add_discussion_post",
                postid=postid, subject=subject, message=message,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("forum_update_post")
    def forum_update_post(postid: int, subject: str, message: str) -> str:
        """Edit your own forum post.

        Arguments:
            postid:   the post id to update (must be your own).
            subject:  new subject.
            message:  new text.
        """
        try:
            result = moodle_ws(
                "mod_forum_update_discussion_post",
                postid=postid, subject=subject, message=message,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("forum_delete_own_post")
    def forum_delete_own_post(postid: int, confirm: bool = False) -> str:
        """Delete your own forum post. Requires confirm=true.

        Arguments:
            postid:  the post id to delete (must be your own).
            confirm: must be true to proceed (destructive operation).
        """
        if not confirm:
            return json.dumps({
                "error": "Deleting a post is destructive. Pass confirm=true to proceed."
            }, ensure_ascii=False)
        try:
            result = moodle_ws("mod_forum_delete_post", postid=postid)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
