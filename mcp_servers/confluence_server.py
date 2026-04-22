"""Confluence MCP — tailored for small local models (Phi-3 class).

3 read-only tools. CQL hidden behind curated use cases.

Register (Claude Code):
    claude mcp add confluence -- python mcp_servers/confluence_server.py

Env required:
    CONFLUENCE_BASE_URL
    CONFLUENCE_PAT   (preferred)
  OR CONFLUENCE_USERNAME + CONFLUENCE_API_TOKEN
Optional:
    CONFLUENCE_DEFAULT_SPACE   (scope searches to this space unless overridden)
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP

from mcp_servers._common import (
    env,
    envelope,
    error,
    get_logger,
    truncate_text,
    with_retry,
)

log = get_logger("confluence-mcp")

BASE_URL = (env("CONFLUENCE_BASE_URL") or "").rstrip("/")
PAT = env("CONFLUENCE_PAT", "")
USERNAME = env("CONFLUENCE_USERNAME", "")
API_TOKEN = env("CONFLUENCE_API_TOKEN", "")
DEFAULT_SPACE = env("CONFLUENCE_DEFAULT_SPACE", "")

MAX_PAGE_CHARS = 6000


def _headers() -> Dict[str, str]:
    h = {"Accept": "application/json"}
    if PAT:
        h["Authorization"] = f"Bearer {PAT}"
    return h


def _auth():
    return (USERNAME, API_TOKEN) if (not PAT and USERNAME and API_TOKEN) else None


def _get(path: str, params: Optional[dict] = None) -> dict:
    r = requests.get(
        f"{BASE_URL}{path}", headers=_headers(), auth=_auth(),
        params=params or {}, timeout=30,
    )
    r.raise_for_status()
    return r.json()


def _html_to_text(html: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text(separator="\n").strip()


mcp = FastMCP("confluence")


@mcp.tool()
def confluence_list_spaces() -> Dict[str, Any]:
    """List Confluence spaces the service account can see.

    Call this first if you don't know which space holds the runbook you need.
    """
    try:
        data = with_retry(
            _get, "/rest/api/space", {"limit": 100, "type": "global"}, logger=log
        )
        items = [
            {"key": s["key"], "name": s["name"]}
            for s in data.get("results", [])
        ]
        return envelope(summary=f"{len(items)} spaces accessible", items=items)
    except Exception as exc:  # noqa: BLE001
        return error(f"list_spaces failed: {exc}")


@mcp.tool()
def confluence_search(keyword: str, space: Optional[str] = None) -> Dict[str, Any]:
    """Search Confluence page titles and bodies for a keyword.
    If `space` is omitted, uses CONFLUENCE_DEFAULT_SPACE if set, else searches all.

    Example: confluence_search(keyword="FIN_DAILY_BATCH runbook", space="OPS")
    """
    scope = space or DEFAULT_SPACE
    cql_parts = ['type=page', f'(title ~ "{keyword}" OR text ~ "{keyword}")']
    if scope:
        cql_parts.append(f'space = "{scope}"')
    cql = " AND ".join(cql_parts)
    try:
        data = with_retry(
            _get, "/rest/api/content/search",
            {"cql": cql, "limit": 25, "expand": "space"},
            logger=log,
        )
        items = []
        for p in data.get("results", []):
            items.append({
                "id": p["id"],
                "title": p["title"],
                "space": (p.get("space") or {}).get("key"),
                "url": BASE_URL + (p.get("_links", {}) or {}).get("webui", ""),
            })
        return envelope(
            summary=f"{len(items)} pages match '{keyword}'" + (f" in {scope}" if scope else ""),
            items=items,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"search failed: {exc}")


@mcp.tool()
def confluence_get_page(page_id_or_title: str, space: Optional[str] = None) -> Dict[str, Any]:
    """Fetch a Confluence page by ID or by exact title (with optional space).
    Body is returned as plain text, truncated to 6 KB.

    Example:
      confluence_get_page(page_id_or_title="12345678")
      confluence_get_page(page_id_or_title="FIN_DAILY_BATCH Runbook", space="OPS")
    """
    try:
        # numeric → ID lookup
        if page_id_or_title.isdigit():
            p = with_retry(
                _get, f"/rest/api/content/{page_id_or_title}",
                {"expand": "body.storage,space"},
                logger=log,
            )
        else:
            params = {
                "title": page_id_or_title,
                "type": "page",
                "expand": "body.storage,space",
                "limit": 1,
            }
            if space or DEFAULT_SPACE:
                params["spaceKey"] = space or DEFAULT_SPACE
            data = with_retry(_get, "/rest/api/content", params, logger=log)
            items = data.get("results", [])
            if not items:
                return error(f"page '{page_id_or_title}' not found")
            p = items[0]

        body_html = ((p.get("body") or {}).get("storage") or {}).get("value", "")
        body_text = _html_to_text(body_html)
        return {
            "id": p["id"],
            "title": p["title"],
            "space": (p.get("space") or {}).get("key"),
            "url": BASE_URL + (p.get("_links", {}) or {}).get("webui", ""),
            "content": truncate_text(body_text, MAX_PAGE_CHARS),
            "truncated": len(body_text) > MAX_PAGE_CHARS,
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"get_page failed: {exc}")


if __name__ == "__main__":
    mcp.run()
