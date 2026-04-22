# MCP Servers — Design for Small Local Models

These MCP servers are written for **Phi-3-class models (3–8 B, 4–8 K context)**.
Generic MCPs built for GPT-4 / Claude Opus expose broad tool surfaces
("`search_jira(jql: str)`") that a small model can't navigate. These servers
are opinionated the opposite way.

## Design principles

### 1. Verbs, not nouns; curated, not flexible — No query languages exposed

**Bad (generic):** `search_jira(jql: str)`
**Good (small-model):** `jira_find_recent_tickets(project: str, hours: int = 24)`

Small models cannot reliably synthesise JQL / SPL / `sysparm_query`. They
produce syntactically valid but semantically nonsense queries. We remove
the query language from the tool surface and expose the **use cases** instead.

If you genuinely need ad-hoc queries, add them as named saved queries on the
backend side and expose a `run_saved_search(name)` tool.

### 2. Few parameters, simple types

Max 3 parameters per tool. Primitives only — no nested objects, no lists of
dicts. Every optional parameter has a sensible default so the model doesn't
have to invent one. A tool with zero required parameters is a good tool.

### 3. Docstrings are the prompt

FastMCP feeds the docstring straight into the model's tool spec. We treat
docstrings as prompt engineering:

- One-line purpose on the first line.
- One concrete example on the second line.
- Each parameter on its own short line.
- Mention the default time window explicitly.

### 4. Short outputs with a summary envelope

A raw JSON dump of 25 Jira tickets can be 30 KB. That's half Phi-3's context
gone. Every tool returns:

```json
{
  "summary": "Found 8 open P1/P2 incidents in PROJECT created in last 24h.",
  "items": [
    {"key": "PROJ-123", "title": "…", "status": "Open", "priority": "P1"},
    ...
  ]
}
```

The `summary` line is what the model actually reads first. Individual items
are truncated — full text only included when explicitly requested.

### 5. No hidden state

Each tool is independent. No "session" or "cursor" parameters that the model
would have to track across calls.

### 6. Explicit time windows

Every "find recent" tool takes a `hours` argument. Default = 24. Never "all
history" — that's never what you want and it blows the context.

### 7. Self-describing errors

On failure, return `{"error": "...", "hint": "try X instead"}`. Never raise
an exception out of a tool — the MCP client surfaces that as a generic failure
and the model has no way to recover.

### 8. Read by default, write only where essential

Across the 6 servers there's exactly **one write**: `sn_post_rca` (posting a
work-note to a ServiceNow incident). Every other tool is read-only. The
integration accounts backing each server should have read-only permissions
wherever possible — do not rely on the MCP layer to enforce safety.

## Tool inventory — all six servers

Total: **29 tools** across 6 backends. Compare with the 77-tool generic
TradeRisk MCP.

| Server | Tools | Read | Write |
|---|---:|---:|---:|
| `bitbucket_server.py` | 7 | 7 | 0 |
| `splunk_server.py` | 6 | 6 | 0 |
| `servicenow_server.py` | 6 | 5 | 1 |
| `jira_server.py` | 5 | 5 | 0 |
| `confluence_server.py` | 3 | 3 | 0 |
| `jenkins_server.py` | 4 | 4 | 0 |
| **Total** | **31** | **30** | **1** |

### Bitbucket (7)
- `bb_find_recent_commits(repo, hours=24)`
- `bb_get_commit(repo, sha)` — metadata + diff stat (not full diff)
- `bb_get_commit_diff(repo, sha)` — full diff, truncated to 6 KB
- `bb_find_recent_prs(repo, hours=168)`
- `bb_get_pr(repo, pr_id)` — summary (no diff)
- `bb_get_file(repo, path, branch="main")` — capped at 6 KB
- `bb_list_repos(keyword="")` — discovery helper

### Splunk (6) — no raw SPL exposed
- `splunk_find_errors(service_or_index, hours=4)`
- `splunk_incident_window(timestamp_iso, minutes=15)`
- `splunk_check_perf(host, hours=4)` — CPU / memory / disk anomalies
- `splunk_trace(trace_id)` — one trace across indexes
- `splunk_run_saved_search(name)` — only named saved searches allowed
- `splunk_list_indexes()` — discovery

### ServiceNow (6) — the one server with a write
- `sn_find_recent_incidents(hours=24, priority=None)`
- `sn_get_incident(number)`
- `sn_get_incident_comments(number)`
- `sn_find_recent_changes(hours=24)`
- `sn_get_change(number)`
- **`sn_post_rca(number, text, work_notes=True)`** — the one write

### Jira (5)
- `jira_find_recent_tickets(project, hours=24)`
- `jira_get_ticket(key)`
- `jira_get_ticket_comments(key)`
- `jira_find_tickets_about(keyword, project=None)`
- `jira_get_ticket_changelog(key)`

### Confluence (3)
- `confluence_search(keyword, space=None)`
- `confluence_get_page(page_id_or_title)`
- `confluence_list_spaces()`

### Jenkins (4)
- `jenkins_last_build(job_name)`
- `jenkins_build_log(job_name, build_num=None)` — tail only
- `jenkins_recent_failures(hours=24)`
- `jenkins_find_job(keyword)`

## Running the servers

### Standalone (for Claude Code / Cowork / custom MCP clients)

```bash
claude mcp add bitbucket  -- python mcp_servers/bitbucket_server.py
claude mcp add splunk     -- python mcp_servers/splunk_server.py
claude mcp add servicenow -- python mcp_servers/servicenow_server.py
claude mcp add jira       -- python mcp_servers/jira_server.py
claude mcp add confluence -- python mcp_servers/confluence_server.py
claude mcp add jenkins    -- python mcp_servers/jenkins_server.py
```

Or enable them all at once with [`install_mcp_servers.sh`](install_mcp_servers.sh).

### As tools for the Phi-3 agent in this repo

The RCA agent in `agent/rca_agent.py` consumes the vector store by default
(retrieval-based). To let it also call these MCP tools live inside a ReAct
loop, point it at this directory — see `agent/mcp_tools.py` (optional, not
required for the basic RAG flow).

## Auth posture per server

All six read from the same `.env`. Recommended auth:

| Server | Auth | Scope |
|---|---|---|
| Bitbucket | PAT (HTTP access token) | `repo read` only — no write, no admin |
| Splunk | **Auth token** (required — see note below) | Specific indexes only |
| ServiceNow | OAuth service user | Read on incident/change/problem; write **only on `incident.work_notes` via ACL** |
| Jira | PAT | Read-only user |
| Confluence | PAT | Read-only user |
| Jenkins | API token (not password) | Overall/Read + Job/Read |

If you can't get SSO off the critical path for Splunk or ServiceNow, see the
Playwright cleanup / MFA timeout guidance in [../ANALYSIS.md § 2.3-2.4](../ANALYSIS.md).

### Splunk auth — important caveat

Splunk's management port (8089) used by `splunklib` accepts **only** token
or HTTP basic auth. Web-SSO session cookies are for the web UI (port 8000)
and will **not** authenticate against the management API.

We therefore support Splunk with token or basic auth only. The three-stage
fallback (`token → cookies → Playwright`) applies fully to ServiceNow, but
for Splunk the cookie/Playwright path is **not available**. Get a service-
account token from your Splunk admin (Settings → Tokens) — this is what
Splunk itself recommends for automation.

If your org forbids tokens, the workaround used by the TradeRisk server is a
custom `requests`-based REST client that calls Splunk's app-search endpoints
with web-session cookies. That's a separate, bigger implementation effort
we deliberately did not copy here — the maintenance surface doubles.

## Why not one mega-server?

Six small servers > one 2400-line monolith:

- **Independently versionable.** Bump `atlassian-python-api` for Jira without
  touching Jenkins.
- **Fail-isolated.** Splunk SSO breaks → Jira/Bitbucket keep working.
- **Scoped credentials.** Each server uses only the creds it needs.
- **Smaller context cost.** When you enable only the 3 servers relevant to a
  conversation, the model sees 15 tool specs instead of 31.

If you want aggregation, use an MCP router (e.g., Claude Code handles this
natively — registering six servers just exposes the union of their tools).
