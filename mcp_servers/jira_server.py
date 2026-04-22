"""Jira MCP — tailored for small local models (Phi-3 class).

5 read-only tools. No JQL exposed — small models synthesise bad JQL and
silently return empty results. Use cases are canned.

Register (Claude Code):
    claude mcp add jira -- python mcp_servers/jira_server.py

Env required:
    JIRA_BASE_URL     (e.g. https://jira.example.com)
    JIRA_PAT          (personal access token, preferred)
  OR JIRA_USERNAME + JIRA_API_TOKEN
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from mcp.server.fastmcp import FastMCP

from mcp_servers._common import (
    compact_record,
    env,
    envelope,
    error,
    get_logger,
    truncate_text,
    with_retry,
)

log = get_logger("jira-mcp")

BASE_URL = (env("JIRA_BASE_URL") or "").rstrip("/")
PAT = env("JIRA_PAT", "")
USERNAME = env("JIRA_USERNAME", "")
API_TOKEN = env("JIRA_API_TOKEN", "")


def _headers() -> Dict[str, str]:
    h = {"Accept": "application/json", "Content-Type": "application/json"}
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


ISSUE_FIELDS = "summary,status,priority,assignee,reporter,created,updated,issuetype,labels,components"


def _compact_issue(issue: Dict[str, Any]) -> Dict[str, Any]:
    f = issue.get("fields", {})
    return {
        "key": issue.get("key"),
        "title": truncate_text(f.get("summary", ""), 200),
        "status": (f.get("status") or {}).get("name"),
        "priority": (f.get("priority") or {}).get("name"),
        "assignee": (f.get("assignee") or {}).get("displayName"),
        "reporter": (f.get("reporter") or {}).get("displayName"),
        "created": f.get("created"),
        "updated": f.get("updated"),
        "type": (f.get("issuetype") or {}).get("name"),
        "labels": f.get("labels") or [],
    }


mcp = FastMCP("jira")


@mcp.tool()
def jira_find_recent_tickets(project: str, hours: int = 24) -> Dict[str, Any]:
    """Find recently-updated tickets in a Jira project (default last 24h).

    Example: jira_find_recent_tickets(project="SUPPORT", hours=12)
    """
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")
    jql = f'project = "{project}" AND updated >= "{since}" ORDER BY updated DESC'
    try:
        data = with_retry(
            _get, "/rest/api/2/search",
            {"jql": jql, "maxResults": 50, "fields": ISSUE_FIELDS},
            logger=log,
        )
        items = [_compact_issue(i) for i in data.get("issues", [])]
        return envelope(
            summary=f"{len(items)} tickets in {project} updated in last {hours}h",
            items=items,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"find_recent_tickets failed: {exc}")


@mcp.tool()
def jira_find_tickets_about(keyword: str, project: Optional[str] = None) -> Dict[str, Any]:
    """Search tickets whose summary or description contains `keyword`.
    Optionally restrict to a project.

    Example: jira_find_tickets_about(keyword="FIN_DAILY_BATCH", project="OPS")
    """
    parts = [f'(summary ~ "{keyword}" OR description ~ "{keyword}")']
    if project:
        parts.append(f'project = "{project}"')
    jql = " AND ".join(parts) + " ORDER BY updated DESC"
    try:
        data = with_retry(
            _get, "/rest/api/2/search",
            {"jql": jql, "maxResults": 30, "fields": ISSUE_FIELDS},
            logger=log,
        )
        items = [_compact_issue(i) for i in data.get("issues", [])]
        return envelope(
            summary=f"{len(items)} tickets mention '{keyword}'" + (f" in {project}" if project else ""),
            items=items,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"find_tickets_about failed: {exc}")


@mcp.tool()
def jira_get_ticket(key: str) -> Dict[str, Any]:
    """Fetch a single Jira ticket by key (e.g. 'OPS-1234').

    Returns metadata + a truncated description.
    """
    try:
        data = with_retry(_get, f"/rest/api/2/issue/{quote(key)}", logger=log)
        f = data.get("fields", {})
        return {
            **_compact_issue(data),
            "description": truncate_text(f.get("description") or "", 2000),
            "resolution": (f.get("resolution") or {}).get("name"),
            "components": [c["name"] for c in f.get("components") or []],
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"get_ticket failed: {exc}")


@mcp.tool()
def jira_get_ticket_comments(key: str, limit: int = 10) -> Dict[str, Any]:
    """Get comments on a Jira ticket (most recent first). Default 10 comments.

    Example: jira_get_ticket_comments(key="OPS-1234", limit=5)
    """
    try:
        data = with_retry(_get, f"/rest/api/2/issue/{quote(key)}/comment", logger=log)
        comments = data.get("comments", []) or []
        comments = list(reversed(comments))[:limit]
        items = [
            {
                "author": (c.get("author") or {}).get("displayName"),
                "created": c.get("created"),
                "body": truncate_text(c.get("body") or "", 800),
            }
            for c in comments
        ]
        return envelope(
            summary=f"{len(items)} comments on {key}",
            items=items,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"get_ticket_comments failed: {exc}")


@mcp.tool()
def jira_get_ticket_changelog(key: str, limit: int = 20) -> Dict[str, Any]:
    """Get state/assignment changes on a ticket (most recent first).

    Useful for RCA: "when did this move to In Progress? who was assigned?"
    """
    try:
        data = with_retry(
            _get, f"/rest/api/2/issue/{quote(key)}",
            {"expand": "changelog"},
            logger=log,
        )
        histories = (data.get("changelog") or {}).get("histories", []) or []
        histories = list(reversed(histories))[:limit]
        items: List[Dict[str, Any]] = []
        for h in histories:
            for item in h.get("items", []):
                items.append({
                    "when": h.get("created"),
                    "who": (h.get("author") or {}).get("displayName"),
                    "field": item.get("field"),
                    "from": item.get("fromString"),
                    "to": item.get("toString"),
                })
        return envelope(
            summary=f"{len(items)} change events on {key}",
            items=items[:limit],
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"get_ticket_changelog failed: {exc}")


if __name__ == "__main__":
    mcp.run()
