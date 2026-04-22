"""Bitbucket MCP — tailored for small local models (Phi-3 class).

7 tools, all read-only. Curated use cases; no raw query languages.

Register (Claude Code):
    claude mcp add bitbucket -- python mcp_servers/bitbucket_server.py

Env required (see .env.example):
    BITBUCKET_BASE_URL, BITBUCKET_USERNAME, BITBUCKET_APP_PASSWORD
    BITBUCKET_PROJECT  (Bitbucket Server/Data Center only)
    BITBUCKET_WORKSPACE (Bitbucket Cloud only)
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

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

log = get_logger("bitbucket-mcp")

BASE_URL = (env("BITBUCKET_BASE_URL") or "").rstrip("/")
USERNAME = env("BITBUCKET_USERNAME", "")
PASSWORD = env("BITBUCKET_APP_PASSWORD", "")
PROJECT = env("BITBUCKET_PROJECT", "")
WORKSPACE = env("BITBUCKET_WORKSPACE", "")
IS_CLOUD = "bitbucket.org" in BASE_URL

MAX_DIFF_CHARS = 6000
MAX_FILE_CHARS = 6000


def _auth():
    return (USERNAME, PASSWORD) if USERNAME and PASSWORD else None


def _get(path: str, params: Optional[dict] = None) -> dict:
    r = requests.get(
        f"{BASE_URL}{path}", auth=_auth(), params=params or {}, timeout=30
    )
    r.raise_for_status()
    return r.json()


def _get_text(path: str, params: Optional[dict] = None) -> str:
    r = requests.get(
        f"{BASE_URL}{path}", auth=_auth(), params=params or {}, timeout=30
    )
    r.raise_for_status()
    return r.text


mcp = FastMCP("bitbucket")


@mcp.tool()
def bb_list_repos(keyword: str = "") -> Dict[str, Any]:
    """List Bitbucket repositories, optionally filtered by a keyword in the slug.

    Example: bb_list_repos(keyword="billing") returns all repos with "billing" in the name.
    """
    try:
        if IS_CLOUD:
            data = with_retry(_get, f"/2.0/repositories/{WORKSPACE}", {"pagelen": 100}, logger=log)
            repos = [
                {"slug": r["slug"], "name": r["name"], "description": r.get("description", "")[:120]}
                for r in data.get("values", [])
            ]
        else:
            data = with_retry(
                _get, f"/rest/api/1.0/projects/{PROJECT}/repos", {"limit": 200}, logger=log
            )
            repos = [
                {"slug": r["slug"], "name": r["name"], "description": r.get("description", "")[:120]}
                for r in data.get("values", [])
            ]

        if keyword:
            k = keyword.lower()
            repos = [r for r in repos if k in r["slug"].lower() or k in r["name"].lower()]

        return envelope(
            summary=f"Found {len(repos)} repos" + (f" matching '{keyword}'" if keyword else ""),
            items=repos[:50],
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"list_repos failed: {exc}", hint="Check BITBUCKET_* env vars")


@mcp.tool()
def bb_find_recent_commits(repo: str, hours: int = 24, branch: str = "main") -> Dict[str, Any]:
    """Find commits on a branch from the last N hours (default 24).

    Example: bb_find_recent_commits(repo="billing-service", hours=48)
    """
    cutoff = datetime.now(timezone.utc).timestamp() - hours * 3600
    try:
        if IS_CLOUD:
            data = with_retry(
                _get,
                f"/2.0/repositories/{WORKSPACE}/{repo}/commits/{branch}",
                {"pagelen": 50},
                logger=log,
            )
            all_commits = data.get("values", [])
            kept = []
            for c in all_commits:
                # date: "2026-04-18T02:14:00+00:00"
                ts = datetime.fromisoformat(c["date"].replace("Z", "+00:00")).timestamp()
                if ts < cutoff:
                    break
                kept.append({
                    "sha": c["hash"][:12],
                    "author": c["author"]["raw"],
                    "date": c["date"],
                    "message": c["message"].splitlines()[0][:200],
                })
        else:
            data = with_retry(
                _get,
                f"/rest/api/1.0/projects/{PROJECT}/repos/{repo}/commits",
                {"until": branch, "limit": 50},
                logger=log,
            )
            kept = []
            for c in data.get("values", []):
                ts = c["authorTimestamp"] / 1000
                if ts < cutoff:
                    break
                kept.append({
                    "sha": c["id"][:12],
                    "author": c["author"]["name"],
                    "date": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                    "message": c["message"].splitlines()[0][:200],
                })
        return envelope(
            summary=f"{len(kept)} commits on {repo}/{branch} in last {hours}h",
            items=kept,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"find_recent_commits failed: {exc}")


@mcp.tool()
def bb_get_commit(repo: str, sha: str) -> Dict[str, Any]:
    """Get a single commit's metadata. Does NOT include the full diff — use
    bb_get_commit_diff for that.

    Example: bb_get_commit(repo="billing-service", sha="abc1234")
    """
    try:
        if IS_CLOUD:
            c = with_retry(_get, f"/2.0/repositories/{WORKSPACE}/{repo}/commit/{sha}", logger=log)
            return {
                "sha": c["hash"][:12],
                "author": c["author"]["raw"],
                "date": c["date"],
                "message": c["message"][:1000],
                "parents": [p["hash"][:12] for p in c.get("parents", [])],
            }
        c = with_retry(
            _get, f"/rest/api/1.0/projects/{PROJECT}/repos/{repo}/commits/{sha}", logger=log
        )
        return {
            "sha": c["id"][:12],
            "author": c["author"]["name"],
            "date": datetime.fromtimestamp(c["authorTimestamp"] / 1000, timezone.utc).isoformat(),
            "message": c["message"][:1000],
            "parents": [p["id"][:12] for p in c.get("parents", [])],
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"get_commit failed: {exc}")


@mcp.tool()
def bb_get_commit_diff(repo: str, sha: str) -> Dict[str, Any]:
    """Get the unified diff for a single commit. Truncated to 6 KB.

    Example: bb_get_commit_diff(repo="billing-service", sha="abc1234")
    """
    try:
        if IS_CLOUD:
            diff = with_retry(
                _get_text, f"/2.0/repositories/{WORKSPACE}/{repo}/diff/{sha}", logger=log
            )
        else:
            diff = with_retry(
                _get_text,
                f"/rest/api/1.0/projects/{PROJECT}/repos/{repo}/commits/{sha}/diff",
                {"contextLines": 3},
                logger=log,
            )
        return {
            "sha": sha[:12],
            "diff": truncate_text(diff, MAX_DIFF_CHARS),
            "truncated": len(diff) > MAX_DIFF_CHARS,
            "full_size_bytes": len(diff),
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"get_commit_diff failed: {exc}")


@mcp.tool()
def bb_find_recent_prs(repo: str, hours: int = 168) -> Dict[str, Any]:
    """Find PRs updated on a repo in the last N hours (default 7 days).

    Example: bb_find_recent_prs(repo="billing-service", hours=72)
    """
    cutoff = datetime.now(timezone.utc).timestamp() - hours * 3600
    try:
        if IS_CLOUD:
            data = with_retry(
                _get,
                f"/2.0/repositories/{WORKSPACE}/{repo}/pullrequests",
                {"pagelen": 50, "state": "OPEN,MERGED,DECLINED"},
                logger=log,
            )
            items = []
            for pr in data.get("values", []):
                ts = datetime.fromisoformat(pr["updated_on"].replace("Z", "+00:00")).timestamp()
                if ts < cutoff:
                    continue
                items.append({
                    "id": pr["id"],
                    "title": pr["title"][:160],
                    "state": pr["state"],
                    "author": pr["author"]["display_name"],
                    "updated": pr["updated_on"],
                })
        else:
            data = with_retry(
                _get,
                f"/rest/api/1.0/projects/{PROJECT}/repos/{repo}/pull-requests",
                {"limit": 50, "state": "ALL"},
                logger=log,
            )
            items = []
            for pr in data.get("values", []):
                ts = pr["updatedDate"] / 1000
                if ts < cutoff:
                    continue
                items.append({
                    "id": pr["id"],
                    "title": pr["title"][:160],
                    "state": pr["state"],
                    "author": pr["author"]["user"]["displayName"],
                    "updated": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                })
        return envelope(
            summary=f"{len(items)} PRs on {repo} updated in last {hours}h",
            items=items,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"find_recent_prs failed: {exc}")


@mcp.tool()
def bb_get_pr(repo: str, pr_id: int) -> Dict[str, Any]:
    """Get a PR's summary (metadata + first N chars of description). No diff.

    Example: bb_get_pr(repo="billing-service", pr_id=1234)
    """
    try:
        if IS_CLOUD:
            pr = with_retry(
                _get, f"/2.0/repositories/{WORKSPACE}/{repo}/pullrequests/{pr_id}", logger=log
            )
            return {
                "id": pr["id"],
                "title": pr["title"],
                "state": pr["state"],
                "author": pr["author"]["display_name"],
                "source": pr["source"]["branch"]["name"],
                "target": pr["destination"]["branch"]["name"],
                "description": truncate_text(pr.get("description", ""), 1500),
            }
        pr = with_retry(
            _get,
            f"/rest/api/1.0/projects/{PROJECT}/repos/{repo}/pull-requests/{pr_id}",
            logger=log,
        )
        return {
            "id": pr["id"],
            "title": pr["title"],
            "state": pr["state"],
            "author": pr["author"]["user"]["displayName"],
            "source": pr["fromRef"]["displayId"],
            "target": pr["toRef"]["displayId"],
            "description": truncate_text(pr.get("description", ""), 1500),
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"get_pr failed: {exc}")


@mcp.tool()
def bb_get_file(repo: str, path: str, branch: str = "main") -> Dict[str, Any]:
    """Fetch a file's text, truncated to 6 KB.

    Example: bb_get_file(repo="billing-service", path="src/retry.py")
    """
    try:
        if IS_CLOUD:
            text = with_retry(
                _get_text,
                f"/2.0/repositories/{WORKSPACE}/{repo}/src/{branch}/{path}",
                logger=log,
            )
        else:
            text = with_retry(
                _get_text,
                f"/rest/api/1.0/projects/{PROJECT}/repos/{repo}/raw/{path}",
                {"at": branch},
                logger=log,
            )
        return {
            "repo": repo,
            "path": path,
            "branch": branch,
            "content": truncate_text(text, MAX_FILE_CHARS),
            "truncated": len(text) > MAX_FILE_CHARS,
            "full_size_bytes": len(text),
        }
    except Exception as exc:  # noqa: BLE001
        return error(f"get_file failed: {exc}", hint="Check repo/path/branch")


if __name__ == "__main__":
    mcp.run()
