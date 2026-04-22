"""ServiceNow MCP — tailored for small local models (Phi-3 class).

6 tools — 5 reads + 1 write. The one write is `sn_post_rca`: posts the
agent's RCA as a work-note on an incident. All other writes (create/update
incident) are intentionally NOT exposed.

Register (Claude Code):
    claude mcp add servicenow -- python mcp_servers/servicenow_server.py

Env required:
    SERVICENOW_INSTANCE_URL
    SERVICENOW_USERNAME + SERVICENOW_PASSWORD
  OR SERVICENOW_TOKEN  (OAuth bearer)

Recommended SN role setup for the service account:
    - Read on incident, change_request, problem
    - Write only on `incident.work_notes` journal field via ACL
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import requests
from mcp.server.fastmcp import FastMCP

from mcp_servers._auth import build_servicenow_auth
from mcp_servers._common import (
    compact_record,
    env,
    env_int,
    envelope,
    error,
    get_logger,
    truncate_text,
    with_retry,
)

log = get_logger("servicenow-mcp")

BASE_URL = (env("SERVICENOW_INSTANCE_URL") or "").rstrip("/")
TIMEOUT = env_int("SERVICENOW_TIMEOUT_SEC", 30)

if not BASE_URL:
    raise RuntimeError("SERVICENOW_INSTANCE_URL env var required")


# Auth is lazy: we don't trigger a Playwright flow at module import time,
# only on first real tool call. This keeps `python servicenow_server.py` fast
# and keeps unit tests able to import.
_AUTH = None


def _auth_session():
    global _AUTH
    if _AUTH is None:
        _AUTH = build_servicenow_auth()
    return _AUTH


def _headers() -> Dict[str, str]:
    h = {"Accept": "application/json", "Content-Type": "application/json"}
    # If we authenticated via cookie-SSO, SNow writes need the g_ck CSRF token
    g_ck = _auth_session().extra("g_ck")
    if g_ck:
        h["X-UserToken"] = g_ck
    return h


def _get(path: str, params: Optional[dict] = None) -> dict:
    s = _auth_session().session
    r = s.get(
        f"{BASE_URL}{path}", params=params or {}, headers=_headers(), timeout=TIMEOUT,
    )
    if r.status_code in (401, 403):
        log.warning("auth expired; invalidating and retrying once")
        _auth_session().invalidate()
        r = _auth_session().session.get(
            f"{BASE_URL}{path}", params=params or {}, headers=_headers(), timeout=TIMEOUT,
        )
    r.raise_for_status()
    return r.json()


def _patch(path: str, body: dict) -> dict:
    s = _auth_session().session
    r = s.patch(
        f"{BASE_URL}{path}", json=body, headers=_headers(), timeout=TIMEOUT,
    )
    if r.status_code in (401, 403):
        log.warning("auth expired; invalidating and retrying once")
        _auth_session().invalidate()
        r = _auth_session().session.patch(
            f"{BASE_URL}{path}", json=body, headers=_headers(), timeout=TIMEOUT,
        )
    r.raise_for_status()
    return r.json()


INCIDENT_FIELDS = "number,short_description,state,priority,sys_created_on,sys_updated_on,assignment_group,assigned_to,caller_id,sys_id"
CHANGE_FIELDS = "number,short_description,state,type,risk,start_date,end_date,sys_created_on"


def _compact_incident(r: Dict[str, Any]) -> Dict[str, Any]:
    return compact_record(
        r,
        keep_fields=["number", "short_description", "state", "priority",
                     "sys_created_on", "sys_updated_on", "assignment_group",
                     "assigned_to", "caller_id"],
        text_fields={"short_description": 200},
    )


def _compact_change(r: Dict[str, Any]) -> Dict[str, Any]:
    return compact_record(
        r,
        keep_fields=["number", "short_description", "state", "type",
                     "risk", "start_date", "end_date", "sys_created_on"],
        text_fields={"short_description": 200},
    )


mcp = FastMCP("servicenow")


@mcp.tool()
def sn_find_recent_incidents(hours: int = 24, priority: Optional[str] = None) -> Dict[str, Any]:
    """Find incidents created in the last N hours. Optional priority filter.

    `priority` is ServiceNow's numeric code as a string: "1" (critical) through "5".
    Example: sn_find_recent_incidents(hours=4, priority="1")
    """
    clauses = [f"sys_created_on>=javascript:gs.hoursAgoStart({hours})"]
    if priority:
        clauses.append(f"priority={priority}")
    try:
        data = with_retry(
            _get, "/api/now/table/incident",
            {"sysparm_query": "^".join(clauses),
             "sysparm_limit": 50,
             "sysparm_fields": INCIDENT_FIELDS,
             "sysparm_display_value": "true"},
            logger=log,
        )
        items = [_compact_incident(r) for r in data.get("result", [])]
        summary = f"{len(items)} incidents in last {hours}h"
        if priority:
            summary += f" at priority {priority}"
        return envelope(summary=summary, items=items)
    except Exception as exc:  # noqa: BLE001
        return error(f"find_recent_incidents failed: {exc}")


@mcp.tool()
def sn_get_incident(number: str) -> Dict[str, Any]:
    """Fetch a single incident by its number (e.g. 'INC0012345').

    Returns full metadata + truncated description.
    """
    try:
        data = with_retry(
            _get, "/api/now/table/incident",
            {"sysparm_query": f"number={number}",
             "sysparm_limit": 1,
             "sysparm_display_value": "true"},
            logger=log,
        )
        items = data.get("result", [])
        if not items:
            return error(f"incident {number} not found")
        r = items[0]
        return {
            **_compact_incident(r),
            "description": truncate_text(r.get("description") or "", 2000),
            "work_notes": truncate_text(r.get("work_notes") or "", 1500),
            "close_code": r.get("close_code"),
            "close_notes": truncate_text(r.get("close_notes") or "", 800),
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"get_incident failed: {exc}")


@mcp.tool()
def sn_get_incident_comments(number: str, limit: int = 10) -> Dict[str, Any]:
    """Get comments + work_notes on an incident (most recent first).
    Default 10 entries.

    Example: sn_get_incident_comments(number="INC0012345", limit=5)
    """
    try:
        # sys_journal_field holds both comments and work_notes
        incident = with_retry(
            _get, "/api/now/table/incident",
            {"sysparm_query": f"number={number}",
             "sysparm_limit": 1,
             "sysparm_fields": "sys_id"},
            logger=log,
        )
        items = incident.get("result", [])
        if not items:
            return error(f"incident {number} not found")
        sys_id = items[0]["sys_id"]

        data = with_retry(
            _get, "/api/now/table/sys_journal_field",
            {"sysparm_query": f"element_id={sys_id}^ORDERBYDESCsys_created_on",
             "sysparm_limit": limit,
             "sysparm_display_value": "true",
             "sysparm_fields": "sys_created_on,sys_created_by,element,value"},
            logger=log,
        )
        entries = [
            {
                "when": e.get("sys_created_on"),
                "who": e.get("sys_created_by"),
                "field": e.get("element"),  # "comments" or "work_notes"
                "text": truncate_text(e.get("value") or "", 800),
            }
            for e in data.get("result", [])
        ]
        return envelope(summary=f"{len(entries)} comments on {number}", items=entries)
    except Exception as exc:  # noqa: BLE001
        return error(f"get_incident_comments failed: {exc}")


@mcp.tool()
def sn_find_recent_changes(hours: int = 24) -> Dict[str, Any]:
    """Find change records created in the last N hours.
    Useful for "was there a deploy?" style RCA queries.

    Example: sn_find_recent_changes(hours=12)
    """
    try:
        data = with_retry(
            _get, "/api/now/table/change_request",
            {"sysparm_query": f"sys_created_on>=javascript:gs.hoursAgoStart({hours})",
             "sysparm_limit": 30,
             "sysparm_fields": CHANGE_FIELDS,
             "sysparm_display_value": "true"},
            logger=log,
        )
        items = [_compact_change(r) for r in data.get("result", [])]
        return envelope(summary=f"{len(items)} change requests in last {hours}h", items=items)
    except Exception as exc:  # noqa: BLE001
        return error(f"find_recent_changes failed: {exc}")


@mcp.tool()
def sn_get_change(number: str) -> Dict[str, Any]:
    """Fetch a single change record by number (e.g. 'CHG0001234')."""
    try:
        data = with_retry(
            _get, "/api/now/table/change_request",
            {"sysparm_query": f"number={number}",
             "sysparm_limit": 1,
             "sysparm_display_value": "true"},
            logger=log,
        )
        items = data.get("result", [])
        if not items:
            return error(f"change {number} not found")
        r = items[0]
        return {
            **_compact_change(r),
            "description": truncate_text(r.get("description") or "", 2000),
            "implementation_plan": truncate_text(r.get("implementation_plan") or "", 1500),
            "backout_plan": truncate_text(r.get("backout_plan") or "", 1000),
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"get_change failed: {exc}")


# ---------------------------- the one write ----------------------------

@mcp.tool()
def sn_post_rca(number: str, text: str, work_notes: bool = True) -> Dict[str, Any]:
    """Post an RCA or note back to a ServiceNow incident.

    By default posts as `work_notes` (internal, visible to fulfiller group).
    Set `work_notes=False` for a customer-visible `comments` entry.

    **This is the only write this server exposes.** Always preview before
    calling — the text posts immediately.

    Example: sn_post_rca(number="INC0012345", text="RCA: …", work_notes=True)
    """
    try:
        incident = with_retry(
            _get, "/api/now/table/incident",
            {"sysparm_query": f"number={number}",
             "sysparm_limit": 1,
             "sysparm_fields": "sys_id"},
            logger=log,
        )
        items = incident.get("result", [])
        if not items:
            return error(f"incident {number} not found")
        sys_id = items[0]["sys_id"]
        field = "work_notes" if work_notes else "comments"
        with_retry(_patch, f"/api/now/table/incident/{sys_id}", {field: text}, logger=log)
        return envelope(
            summary=f"Posted {len(text)} chars to {number} ({field})",
            items=[],
            number=number,
            field=field,
            chars=len(text),
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"post_rca failed: {exc}")


if __name__ == "__main__":
    mcp.run()
