"""Jenkins MCP — tailored for small local models (Phi-3 class).

4 read-only tools. No build triggering, no config edits.

Register (Claude Code):
    claude mcp add jenkins -- python mcp_servers/jenkins_server.py

Env required:
    JENKINS_BASE_URL
    JENKINS_USERNAME
    JENKINS_API_TOKEN     (not your AD password — create via user → Configure)
Optional:
    JENKINS_VERIFY_SSL=false
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from mcp.server.fastmcp import FastMCP

from mcp_servers._common import (
    env,
    envelope,
    error,
    get_logger,
    truncate_text,
    with_retry,
)

log = get_logger("jenkins-mcp")

BASE_URL = (env("JENKINS_BASE_URL") or "").rstrip("/")
USERNAME = env("JENKINS_USERNAME", "")
TOKEN = env("JENKINS_API_TOKEN", "")
VERIFY_SSL = (env("JENKINS_VERIFY_SSL", "true") or "true").lower() != "false"

MAX_LOG_CHARS = 6000


def _auth():
    return (USERNAME, TOKEN) if USERNAME and TOKEN else None


def _get(path: str, params: Optional[dict] = None) -> dict:
    r = requests.get(
        f"{BASE_URL}{path}", auth=_auth(), params=params or {},
        timeout=30, verify=VERIFY_SSL,
    )
    r.raise_for_status()
    return r.json()


def _get_text(path: str, params: Optional[dict] = None) -> str:
    r = requests.get(
        f"{BASE_URL}{path}", auth=_auth(), params=params or {},
        timeout=30, verify=VERIFY_SSL,
    )
    r.raise_for_status()
    return r.text


mcp = FastMCP("jenkins")


@mcp.tool()
def jenkins_find_job(keyword: str) -> Dict[str, Any]:
    """Find Jenkins jobs whose name contains `keyword`.

    Example: jenkins_find_job(keyword="billing-deploy")
    """
    try:
        data = with_retry(
            _get, "/api/json",
            {"tree": "jobs[name,url,color]"},
            logger=log,
        )
        k = keyword.lower()
        items = [
            {
                "name": j["name"],
                "url": j["url"],
                "color": j.get("color"),  # blue=ok, red=fail, yellow=unstable, disabled=off
            }
            for j in data.get("jobs", [])
            if k in j["name"].lower()
        ]
        return envelope(summary=f"{len(items)} jobs match '{keyword}'", items=items[:50])
    except Exception as exc:  # noqa: BLE001
        return error(f"find_job failed: {exc}")


@mcp.tool()
def jenkins_last_build(job_name: str) -> Dict[str, Any]:
    """Return the most recent build for a job — status, timestamp, duration, URL.

    Example: jenkins_last_build(job_name="billing-deploy")
    """
    try:
        data = with_retry(
            _get,
            f"/job/{quote(job_name)}/lastBuild/api/json",
            logger=log,
        )
        return {
            "job_name": job_name,
            "number": data.get("number"),
            "result": data.get("result"),          # SUCCESS / FAILURE / ABORTED / null=running
            "building": data.get("building"),
            "timestamp": datetime.fromtimestamp(
                (data.get("timestamp") or 0) / 1000, timezone.utc
            ).isoformat() if data.get("timestamp") else None,
            "duration_ms": data.get("duration"),
            "url": data.get("url"),
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"last_build failed: {exc}", hint="Check job name spelling")


@mcp.tool()
def jenkins_build_log(job_name: str, build_num: Optional[int] = None) -> Dict[str, Any]:
    """Return the tail (last 6 KB) of a build's console log.
    If `build_num` is omitted, uses the latest build.

    Example: jenkins_build_log(job_name="billing-deploy", build_num=1234)
    """
    try:
        target = "lastBuild" if build_num is None else str(build_num)
        text = with_retry(
            _get_text,
            f"/job/{quote(job_name)}/{target}/consoleText",
            logger=log,
        )
        tail = text[-MAX_LOG_CHARS:] if len(text) > MAX_LOG_CHARS else text
        return {
            "job_name": job_name,
            "build_num": build_num or "last",
            "log_tail": tail,
            "truncated": len(text) > MAX_LOG_CHARS,
            "full_size_bytes": len(text),
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"build_log failed: {exc}")


@mcp.tool()
def jenkins_recent_failures(hours: int = 24) -> Dict[str, Any]:
    """List jobs whose last build failed and completed in the last N hours (default 24).

    Use this for "what broke overnight?" RCA queries.
    """
    try:
        data = with_retry(
            _get, "/api/json",
            {"tree": "jobs[name,url,color,lastBuild[number,result,timestamp,duration,url]]"},
            logger=log,
        )
        cutoff_ms = (datetime.now(timezone.utc).timestamp() - hours * 3600) * 1000
        items = []
        for j in data.get("jobs", []):
            lb = j.get("lastBuild") or {}
            if lb.get("result") in ("FAILURE", "UNSTABLE", "ABORTED"):
                if (lb.get("timestamp") or 0) >= cutoff_ms:
                    items.append({
                        "job_name": j["name"],
                        "build_num": lb.get("number"),
                        "result": lb.get("result"),
                        "timestamp": datetime.fromtimestamp(
                            (lb["timestamp"]) / 1000, timezone.utc
                        ).isoformat(),
                        "url": lb.get("url"),
                    })
        return envelope(
            summary=f"{len(items)} failed/unstable builds in last {hours}h",
            items=items,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"recent_failures failed: {exc}")


if __name__ == "__main__":
    mcp.run()
