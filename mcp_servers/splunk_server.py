"""Splunk MCP — tailored for small local models (Phi-3 class).

6 tools. **No raw SPL is exposed** — small models can't construct good SPL.
Instead, the tools are canned use cases:
  - errors for a service in the last N hours
  - everything around an incident timestamp
  - host perf anomalies
  - a single trace
  - a named saved search
  - index listing

Register (Claude Code):
    claude mcp add splunk -- python mcp_servers/splunk_server.py

Env required:
    SPLUNK_HOST (https://…:8089)
    SPLUNK_USERNAME + SPLUNK_PASSWORD, OR SPLUNK_TOKEN
Optional:
    SPLUNK_APP_INDEXES      (comma-separated; default "*")
    SPLUNK_PERF_INDEXES     (comma-separated; default "os,linux_perf")
    SPLUNK_ALLOWED_SAVED    (comma-separated list of saved search names this
                             server is allowed to run — empty = all)
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from mcp.server.fastmcp import FastMCP

from mcp_servers._auth import build_splunk_auth
from mcp_servers._common import (
    env,
    envelope,
    error,
    get_logger,
    truncate_text,
    with_retry,
)

log = get_logger("splunk-mcp")

# Lazy singleton — connect to Splunk only on first tool call
_SVC_SINGLETON = None

APP_INDEXES = [s.strip() for s in (env("SPLUNK_APP_INDEXES") or "*").split(",") if s.strip()]
PERF_INDEXES = [
    s.strip() for s in (env("SPLUNK_PERF_INDEXES") or "os,linux_perf").split(",") if s.strip()
]
ALLOWED_SAVED = set(
    s.strip() for s in (env("SPLUNK_ALLOWED_SAVED") or "").split(",") if s.strip()
)

MAX_EVENTS_RETURNED = 50
MAX_RAW_CHARS_PER_EVENT = 500


def _svc():
    """Return a cached splunklib Service.

    Auth resolution:
      1) SPLUNK_TOKEN (service-account bearer token) — preferred, no SSO.
      2) SPLUNK_USERNAME + SPLUNK_PASSWORD — basic against the management port.
      3) Saved session cookies + optional Playwright MFA flow (stages 2+3 in
         mcp_servers/_auth.py). Used when SPLUNK_USE_SSO_FALLBACK=true.
    """
    global _SVC_SINGLETON
    if _SVC_SINGLETON is not None:
        return _SVC_SINGLETON

    import splunklib.client as client  # type: ignore

    host = env("SPLUNK_HOST", required=True)
    parsed = urlparse(host)
    kwargs: Dict[str, Any] = {
        "host": parsed.hostname,
        "port": parsed.port or 8089,
        "scheme": parsed.scheme or "https",
    }

    token = env("SPLUNK_TOKEN")
    if token:
        kwargs["token"] = token.replace("Bearer ", "")
    elif env("SPLUNK_USERNAME") and env("SPLUNK_PASSWORD"):
        kwargs["username"] = env("SPLUNK_USERNAME")
        kwargs["password"] = env("SPLUNK_PASSWORD")
    else:
        # Stage 2/3: cookies + optional Playwright SSO.
        #
        # KNOWN LIMITATION: splunklib only supports token or basic auth against
        # the management port (8089). Web SSO session cookies are for the web
        # UI (8000) and do NOT work against the management API we need here.
        # If you rely on SSO, get a Splunk service-account auth token from your
        # admin — it's the only reliable path. The TradeRisk server works
        # around this by implementing its own REST client; we deliberately
        # don't, because that doubles the maintenance surface.
        raise RuntimeError(
            "Splunk auth not configured. Set SPLUNK_TOKEN (preferred) or "
            "SPLUNK_USERNAME+SPLUNK_PASSWORD. Cookie-based SSO is not "
            "supported against the management port; see mcp_servers/DESIGN.md."
        )

    _SVC_SINGLETON = client.connect(**kwargs)
    return _SVC_SINGLETON


def _run_spl(spl: str, earliest: str, latest: str, max_results: int) -> List[Dict[str, Any]]:
    import splunklib.results as results  # type: ignore

    svc = _svc()
    job = svc.jobs.create(
        spl, earliest_time=earliest, latest_time=latest, exec_mode="blocking"
    )
    out: List[Dict[str, Any]] = []
    stream = job.results(count=max_results, output_mode="json")
    for rec in results.JSONResultsReader(stream):
        if isinstance(rec, dict):
            # Flatten common noise, truncate raw
            if "_raw" in rec:
                rec["_raw"] = truncate_text(rec["_raw"], MAX_RAW_CHARS_PER_EVENT)
            out.append(rec)
    return out


def _idx_clause(indexes: List[str]) -> str:
    if not indexes or indexes == ["*"]:
        return "index=*"
    return "(" + " OR ".join(f"index={i}" for i in indexes) + ")"


mcp = FastMCP("splunk")


@mcp.tool()
def splunk_list_indexes() -> Dict[str, Any]:
    """List Splunk indexes accessible to this service account.

    Call this first if you don't know which index to search.
    """
    try:
        names = [idx.name for idx in _svc().indexes]
        return envelope(summary=f"{len(names)} indexes accessible", items=names[:100])
    except Exception as exc:  # noqa: BLE001
        return error(f"list_indexes failed: {exc}")


@mcp.tool()
def splunk_find_errors(service_or_index: str, hours: int = 4) -> Dict[str, Any]:
    """Find recent ERROR/FATAL events for a service or index in the last N hours (default 4).

    `service_or_index` can be an index name, a sourcetype, or an app keyword —
    we match it against both. Example: splunk_find_errors(service_or_index="orders", hours=2)
    """
    # If it looks like one of our configured app indexes, use it directly
    if service_or_index in APP_INDEXES:
        idx_clause = f"index={service_or_index}"
    else:
        idx_clause = _idx_clause(APP_INDEXES)
    token = re.escape(service_or_index)
    spl = (
        f"search {idx_clause} ({token} OR sourcetype=*{service_or_index}*) "
        f"(ERROR OR FATAL OR CRITICAL OR Exception) "
        f"| table _time host sourcetype _raw | sort -_time"
    )
    try:
        events = _run_spl(spl, f"-{hours}h", "now", MAX_EVENTS_RETURNED)
        return envelope(
            summary=f"{len(events)} error events for '{service_or_index}' in last {hours}h",
            items=events,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"find_errors failed: {exc}")


@mcp.tool()
def splunk_incident_window(timestamp_iso: str, minutes: int = 15) -> Dict[str, Any]:
    """Pull all ERROR/WARN/FATAL events in a window around an incident timestamp.

    `timestamp_iso` is ISO-8601 (e.g. "2026-04-18T02:14:00Z"). Window is
    ±minutes (default 15).  Example:
    splunk_incident_window(timestamp_iso="2026-04-18T02:14:00Z", minutes=10)
    """
    try:
        dt = datetime.fromisoformat(timestamp_iso.replace("Z", "+00:00"))
    except Exception:
        return error(
            f"could not parse timestamp '{timestamp_iso}'",
            hint="Use ISO-8601 like 2026-04-18T02:14:00Z",
        )
    earliest = (dt - timedelta(minutes=minutes)).strftime("%m/%d/%Y:%H:%M:%S")
    latest = (dt + timedelta(minutes=minutes)).strftime("%m/%d/%Y:%H:%M:%S")
    spl = (
        f"search {_idx_clause(APP_INDEXES)} (ERROR OR FATAL OR WARN OR CRITICAL) "
        f"| table _time host sourcetype source _raw | sort -_time"
    )
    try:
        events = _run_spl(spl, earliest, latest, MAX_EVENTS_RETURNED)
        return envelope(
            summary=f"{len(events)} events within ±{minutes}min of {timestamp_iso}",
            items=events,
            window_earliest=earliest,
            window_latest=latest,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"incident_window failed: {exc}")


@mcp.tool()
def splunk_check_perf(host: str, hours: int = 4) -> Dict[str, Any]:
    """Summarize CPU/memory/disk anomalies for a host in the last N hours.

    Returns hourly buckets with avg/max CPU, avg/max memory, max disk %.
    Example: splunk_check_perf(host="fin-db-01", hours=6)
    """
    spl = (
        f"search {_idx_clause(PERF_INDEXES)} host={host} "
        f"| bucket _time span=1h "
        f"| stats avg(pctCPU) as avg_cpu max(pctCPU) as max_cpu "
        f"avg(pctMem) as avg_mem max(pctMem) as max_mem max(UsePct) as max_disk_pct "
        f"by _time host "
        f"| sort -_time"
    )
    try:
        rows = _run_spl(spl, f"-{hours}h", "now", 24)
        return envelope(
            summary=f"{len(rows)} hourly perf buckets for {host} in last {hours}h",
            items=rows,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"check_perf failed: {exc}")


@mcp.tool()
def splunk_trace(trace_id: str) -> Dict[str, Any]:
    """Pull all events matching a trace/correlation ID across app indexes.
    Looks for trace_id, correlationId, request_id field patterns or the literal string.

    Example: splunk_trace(trace_id="abc123def456")
    """
    token = re.escape(trace_id)
    spl = (
        f"search {_idx_clause(APP_INDEXES)} "
        f"({token} OR trace_id={token} OR correlationId={token} OR request_id={token}) "
        f"| table _time host sourcetype source _raw | sort _time"
    )
    try:
        events = _run_spl(spl, "-24h", "now", MAX_EVENTS_RETURNED)
        return envelope(
            summary=f"{len(events)} events for trace {trace_id} in last 24h",
            items=events,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"trace failed: {exc}")


@mcp.tool()
def splunk_run_saved_search(name: str) -> Dict[str, Any]:
    """Run a pre-approved named saved search.

    Allowed names are configured via SPLUNK_ALLOWED_SAVED env var. This tool
    exists instead of raw SPL because small models build bad SPL. Ask your ops
    team to create canonical saved searches for recurring checks.

    Example: splunk_run_saved_search(name="P1_incidents_last_24h")
    """
    if ALLOWED_SAVED and name not in ALLOWED_SAVED:
        return error(
            f"saved search '{name}' is not in the allowed list",
            hint=f"Allowed: {sorted(ALLOWED_SAVED) or '(none configured)'}",
        )
    try:
        svc = _svc()
        saved = svc.saved_searches[name]
        job = saved.dispatch()
        while not job.is_done():
            pass
        import splunklib.results as results  # type: ignore

        rows: List[Dict[str, Any]] = []
        stream = job.results(count=MAX_EVENTS_RETURNED, output_mode="json")
        for rec in results.JSONResultsReader(stream):
            if isinstance(rec, dict):
                if "_raw" in rec:
                    rec["_raw"] = truncate_text(rec["_raw"], MAX_RAW_CHARS_PER_EVENT)
                rows.append(rec)
        return envelope(
            summary=f"Saved search '{name}' returned {len(rows)} rows",
            items=rows,
        )
    except Exception as exc:  # noqa: BLE001
        return error(f"run_saved_search failed: {exc}")


if __name__ == "__main__":
    mcp.run()
