"""Wiki tools — mod_wiki (pages, subwikis).

Tools: wiki_list_pages, wiki_get_page, wiki_new_page, wiki_edit_page.
"""

from __future__ import annotations

import json

from ..core import (
    _logged_tool,
    moodle_ws,
)


def _register_wiki_tools(server) -> None:
    """Register Moodle wiki (mod_wiki) tools."""

    @server.tool()
    @_logged_tool("wiki_list_pages")
    def wiki_list_pages(wikiid: int) -> str:
        """List all pages in a wiki (across subwikis).

        Arguments:
            wikiid: the wiki instance id (module type='wiki').
        """
        try:
            subwikis = moodle_ws("mod_wiki_get_subwikis", wikiid=wikiid)
            pages = []
            for sw in subwikis.get("subwikis", []):
                result = moodle_ws(
                    "mod_wiki_get_subwiki_pages", wikiid=wikiid,
                    subwikiid=sw.get("id", 0),
                )
                pages.extend(result.get("pages", []))
            return json.dumps({"pages": pages}, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("wiki_get_page")
    def wiki_get_page(pageid: int) -> str:
        """Get the contents of a wiki page by id.

        Arguments:
            pageid: the page id from wiki_list_pages.
        """
        try:
            result = moodle_ws("mod_wiki_get_page_contents", pageid=pageid)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("wiki_new_page")
    def wiki_new_page(wikiid: int, title: str, content: str, subwikiid: int = 0) -> str:
        """Create a new page in a wiki.

        Arguments:
            wikiid:    the wiki instance id.
            title:     page title.
            content:   page content (HTML allowed).
            subwikiid: optional subwiki id (0 = main).
        """
        try:
            result = moodle_ws(
                "mod_wiki_new_page", wikiid=wikiid, title=title,
                content=content, subwikiid=subwikiid,
            )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @server.tool()
    @_logged_tool("wiki_edit_page")
    def wiki_edit_page(pageid: int, content: str, section: str = "") -> str:
        """Edit an existing wiki page.

        Arguments:
            pageid:  the page id to edit.
            content: new page content.
            section: optional section name to edit.
        """
        try:
            kwargs = {"pageid": pageid, "content": content}
            if section:
                kwargs["section"] = section
            result = moodle_ws("mod_wiki_edit_page", **kwargs)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": str(e)}, ensure_ascii=False)
