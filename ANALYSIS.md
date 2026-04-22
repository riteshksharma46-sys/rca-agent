# TradeRisk MCP Server — Analysis for RTCE AI Integration

A read of the seven screenshots you shared: the existing `TradeRisk_MCPServer.py`
(2400-line monolith, FastMCP, 77 tools across 6 backends) is a substantial
asset. It already solves the hardest problems (Westpac SSO, cookie persistence,
Edge/Playwright MFA flow). It just needs trimming and hardening for the
specific use case — **reasoning over Prod, explaining app behaviour, supporting
incidents, posting RCAs back to ServiceNow**.

This document covers:
1. Inventory of what exists
2. Authentication problems, per backend, and what to do about them
3. Tool-by-tool keep/drop list for the RCA use case (77 → ~38 tools)
4. How to integrate TradeRisk MCP with the RCA agent in this repo

---

## 1. Existing capabilities (the assets)

| Backend | Tools | Auth mechanism | Notes |
|---|---|---|---|
| Jira | 15 | Personal Access Token (PAT); fallback user+API token | Atlassian on-prem; read/write |
| Confluence | 7 | Personal Access Token (PAT); fallback user+API token | Atlassian on-prem; read/write |
| Splunk | 16 | Saved cookies in `.splunk_mcp.local.yaml` → Edge+Playwright SSO with MFA | Heaviest auth flow |
| ServiceNow | 8 | Saved cookies in `.snow_session.json` → Edge+Playwright SSO, extracts `g_ck` CSRF token | Second-heaviest auth flow |
| Jenkins | 12 | Basic auth + CSRF crumb | Simplest; Windows NTLM/Kerberos via `requests-negotiate-sspi` |
| Bitbucket | 19 | PAT | Simplest; read/write |

**What you already have that matters:**
- A working MCP server exposing 77 typed tools to any MCP client (Copilot Chat, Claude Code, Cowork, your RCA agent).
- SSO-with-MFA solved for Splunk and ServiceNow — this is a two-week problem on its own.
- Cookie persistence across restarts — no MFA prompt on every launch.
- Lazy client init — missing config for one backend doesn't crash the others.
- Consistent `requests`-based HTTP patterns.

**Don't rebuild any of that.** The RCA agent in this repo should consume the
TradeRisk MCP as a client, not duplicate it.

---

## 2. Authentication — problems per backend

Observations from the screenshots plus standard failure modes for each auth type.

### 2.1 Jira (PAT)

**Problems**
- PAT expiry is silent — calls start returning 401, no warning in advance.
- No retry on transient 5xx; one network blip = tool failure reported to Copilot.
- PAT scopes are typically broad; a leaked PAT can read every issue the owner can read.
- If Atlassian moves to OAuth-only (on-prem Data Center keeps PATs for now, Cloud is moving toward OAuth), this breaks.

**What to do**
- Add retry-with-backoff wrapper on all Jira HTTP calls (`tenacity` works; 3 tries, exponential 1→8s).
- Log the token's expiry date at startup (Jira's `/rest/api/2/myself` doesn't return it; keep expiry in `.env` as `JIRA_PAT_EXPIRES=YYYY-MM-DD` and warn at 14 days out).
- Long-term: source PATs from CyberArk / Azure Key Vault instead of `.env.secrets`.

### 2.2 Confluence (PAT)

Same three issues as Jira; same fixes. Both use `atlassian-python-api`, which
already handles session keep-alive reasonably, but not retry.

### 2.3 Splunk (Cookies + Edge/Playwright SSO)

**The fragile one.** Problems:

- **Silent SSO breakage.** Edge browser profile updates — Microsoft ships a
  change and the saved profile path or the DOM selectors in
  `splunk_auth_flow.py` stop matching. Next cookie refresh fails without any
  code change on your side.
- **MFA approval blocks indefinitely.** If the user isn't near their phone,
  the Playwright script waits forever. No timeout in the code today.
- **Browser context leak.** If SSO fails halfway, the Playwright browser and
  Edge profile lock may not be released — next run fails with "profile in use".
- **Interactive refresh.** You cannot refresh Splunk cookies fully headless
  from a cron job; someone has to tap their phone.

**What to do**
- Wrap Playwright in `try/finally` with an explicit `browser.close()` and `context.close()`.
- Add a hard timeout on the MFA wait (default 60 s) with a clear message.
- Schedule cookie refresh during a known-attended window (e.g., 9 AM weekdays) rather than on-demand in the middle of an incident.
- Add a health-check tool (`splunk_health_check`) that is called at agent startup so the user sees "Splunk session expired — please `splunk_sso_login`" *before* the first real query fails.
- Longer-term: ask your platform team for a Splunk auth token (not SSO) for service-account use. Tokens bypass SSO/MFA entirely and are what Splunk recommends for automation.

### 2.4 ServiceNow (Cookies + Playwright + `g_ck` extraction)

Same fragility as Splunk, plus two specifics:

- **`g_ck` CSRF token extraction** is a DOM scrape. If ServiceNow updates the Now Platform UI (it updates frequently on cloud instances), the scrape breaks.
- **Session cookies expire more aggressively** than Splunk — typically 30 min of inactivity.

**What to do**
- All Playwright hardening from Splunk applies.
- Prefer ServiceNow's REST API with basic auth or OAuth against a dedicated integration user rather than reusing a human's SSO session. Most orgs set up a `svc_copilot` account with an app-reg'd OAuth client — ask your ServiceNow admin. This eliminates the entire Playwright layer for SNow.
- Until then: before any write (`snow_add_comment`, etc.) call `snow_current_user` or the equivalent to validate the session; if 401, trigger re-auth, then retry.

### 2.5 Jenkins (Basic + crumb)

**Problems**
- Basic auth with a password (not an API token) is weaker and rotates on every AD password change.
- Crumb can expire mid-session; current code fetches it once per tool invocation, which is fine but wastes a request per call.
- Windows NTLM/Kerberos via `requests-negotiate-sspi` only works from a domain-joined machine — so the MCP cannot run on a non-Windows host without rework.

**What to do**
- Switch to Jenkins API tokens (Jenkins → user → Configure → API Token → Add new). Use Basic with `username:api_token` instead of password. Tokens don't expire on AD password change.
- Cache the crumb for the session (5-10 min TTL); fall back to refetch on 403.
- If the agent needs to run on Linux/WSL, keep NTLM-via-SSPI for Windows and add a password/token path for Linux.

### 2.6 Bitbucket (PAT)

**Problems**
- PAT expiry is silent (same as Jira).
- No retry.
- If any code path uses write scopes (`bb_create_pull_request`, `bb_merge_pull_request`), a leaked token can push bad code. For the RCA use case we don't need those scopes — see the trim list below.

**What to do**
- Mint a separate, **read-only** PAT for the RCA agent. That removes all write-scope risk even if the token leaks.
- Same retry/expiry advice as Jira.

### 2.7 Cross-cutting auth improvements

From improvement-list image #7 — these apply to all backends:

1. **Secrets in a vault, not flat files.** `.env.secrets` and
   `.splunk_mcp.local.yaml` beside the code are a leak risk on shared dev
   machines. Move tokens to CyberArk / Azure Key Vault; the MCP reads on
   startup. This is also what lets you rotate without touching 50 team laptops.
2. **One `.env.example`** in the repo (you don't have one today) with every
   variable name, no values. New hires copy and fill.
3. **`.env.secrets`, `.snow_session.json`, `.splunk_mcp.local.yaml` must be
   in `.gitignore`.** Screenshot #7 flags this as unverified — check it.
4. **Startup health check:** call one lightweight read per backend
   (`jira_get_current_user`, `snow_get_table_schema`, `splunk_ping`,
   `jenkins_whoami`, `bb_get_current_user`). Report green/degraded/red *before*
   any tool call arrives. You will save enormous debugging time.
5. **Retry-with-backoff** (`tenacity`) on every outbound HTTP call. 3 attempts,
   1→8 s. Log at warning on retry, error only on final failure.
6. **Central timeout config.** Today some calls use 30 s, others 60 s, others
   120 s. Put a `TIMEOUT_SEC_DEFAULT`, `TIMEOUT_SEC_LONG_SEARCH`, `TIMEOUT_SEC_SSO`
   in `config.yaml`; every HTTP call reads from there.

---

## 3. Tool trim for the RCA / support use case

Small local models (Phi-3 4K) tool-select poorly when handed 77 options.
Every extra tool adds noise to the system prompt, dilutes the model's routing
accuracy, and widens the blast radius of a mis-classification.

The table below lists every tool from screenshots #3–#4, and whether to keep
it for the agent's RCA + general-support use case. A tool being "dropped"
doesn't mean deleting it from `TradeRisk_MCPServer.py` — just don't expose
it to the RCA agent (see section 4 for the mechanism).

Legend: **KEEP** = agent can call it. **DROP** = not useful for RCA; keep in
server for other consumers (Copilot Chat, Cowork, etc.).

### Jira (15 → 4)

| Tool | Keep/Drop | Why |
|---|---|---|
| `jira_search` | **KEEP** | Finding related tickets / prior incidents |
| `jira_get_issue` | **KEEP** | Reading a ticket referenced in the query |
| `jira_get_issue_comments` | **KEEP** | Prior discussion = RCA gold |
| `jira_get_changelogs` | **KEEP** | State transitions, assignment changes |
| `jira_create_issue` | DROP | Write; not needed for answering |
| `jira_update_issue` | DROP | Write |
| `jira_add_comment` | DROP* | *Optional; enable if you want to cross-post the RCA to the linked Jira ticket as well as SN. Default off for safety. |
| `jira_transition_issue` | DROP | Write |
| `jira_find_users` | DROP | Not useful for RCA |
| `jira_get_boards` / `get_sprints` / `get_sprint_issues` / `link_issues` / `move_to_sprint` / `get_issue_types` | DROP | Sprint/backlog mechanics |

### Confluence (7 → 3)

| Tool | Keep/Drop | Why |
|---|---|---|
| `confluence_search` | **KEEP** | Runbook / vendor doc discovery |
| `confluence_get_page` | **KEEP** | Fetch the matched page |
| `confluence_get_page_by_title` | **KEEP** | Direct lookup when user cites a title |
| `confluence_create_page` | DROP | Write |
| `confluence_update_page` | DROP | Write |
| `confluence_add_comment` | DROP | Write |
| `confluence_get_page_comments` | DROP | Low signal for RCA |

### Splunk (16 → 9)

| Tool | Keep/Drop | Why |
|---|---|---|
| `search_splunk` | **KEEP** | Core investigation tool |
| `search_splunk_export` | **KEEP** | For large result windows |
| `list_indexes` | **KEEP** | Discovery for the router |
| `get_indexes_and_sourcetypes` | **KEEP** | Scoping queries |
| `get_event_count` | **KEEP** | Triage — "how big is this?" |
| `find_errors` | **KEEP** | Saved convenience |
| `find_exceptions` | **KEEP** | Saved convenience |
| `trace_transaction` | **KEEP** | Multi-service trace |
| `health_check` | **KEEP** | Startup validation |
| `get_index_info` | DROP | Admin detail |
| `list_saved_searches` | DROP | Low signal |
| `list_sourcetypes` | DROP | Subsumed by `get_indexes_and_sourcetypes` |
| `current_user` / `ping` | DROP | Admin |
| `splunk_sso_login` | **KEEP** (admin-only) | Do not expose to the model; keep for ops scripts |
| `update_splunk_tokens` | DROP from agent | Ops command |

### ServiceNow (8 → 6)

| Tool | Keep/Drop | Why |
|---|---|---|
| `snow_search_incidents` | **KEEP** | Find related past incidents |
| `snow_get_incident` | **KEEP** | Read the incident behind the question |
| `snow_search_changes` | **KEEP** | "Was there a CR in the last 24 h?" |
| `snow_get_change` | **KEEP** | Details of a suspected change |
| `snow_search_table` | **KEEP** | Arbitrary table reads |
| **`snow_add_comment`** | **KEEP** | **This is the one write you need — posts the RCA back to the ticket.** |
| `snow_create_incident` | DROP | Too dangerous for a small model to own |
| `snow_update_incident` | DROP | Same |

### Jenkins (12 → 5)

| Tool | Keep/Drop | Why |
|---|---|---|
| `jenkins_get_jobs` | **KEEP** | "What runs near this service?" |
| `jenkins_get_job` | **KEEP** | Job metadata |
| `jenkins_get_build` | **KEEP** | A specific build |
| `jenkins_get_build_log` | **KEEP** | Error context in a failed deploy |
| `jenkins_get_last_build` | **KEEP** | "What was the most recent deploy?" |
| `jenkins_trigger_build` / `jenkins_stop_build` | DROP | Write / execute |
| `jenkins_get_job_config` | DROP | Rarely helpful, often huge XML |
| `jenkins_get_queue_item` / `get_views` / `get_view` / `get_plugins` | DROP | Admin |

### Bitbucket (19 → 10)

| Tool | Keep/Drop | Why |
|---|---|---|
| `bb_get_repos` | **KEEP** | Discovery |
| `bb_get_repo` | **KEEP** | Repo metadata |
| `bb_get_branches` | **KEEP** | Branch listing |
| `bb_get_commits` | **KEEP** | Recent change history |
| `bb_get_commit` | **KEEP** | Single commit detail |
| `bb_get_file_content` | **KEEP** | Pull code the vector store doesn't have |
| `bb_search_pull_requests` | **KEEP** | "Any PRs touching X service recently?" |
| `bb_get_pull_request` | **KEEP** | PR metadata |
| `bb_get_pull_request_diff` | **KEEP** | The actual change — gold for RCA |
| `bb_get_build_status` | **KEEP** | Build status for a commit |
| `bb_get_projects` | DROP | One-off discovery, not per-query |
| `bb_get_tags` | DROP | Rarely needed for RCA |
| `bb_get_default_branch` | DROP | Low signal |
| `bb_get_pull_request_comments` / `bb_get_pull_request_activities` | DROP | Noise |
| `bb_create_pull_request` / `bb_add_pull_request_comment` / `bb_approve_pull_request` / `bb_merge_pull_request` / `bb_decline_pull_request` | DROP | Writes — definitely not for the agent |

### Totals

|  | Before | After |
|---|---:|---:|
| Jira | 15 | 4 |
| Confluence | 7 | 3 |
| Splunk | 16 | 9 |
| ServiceNow | 8 | 6 |
| Jenkins | 12 | 5 |
| Bitbucket | 19 | 10 |
| **Total exposed to the RCA agent** | **77** | **37** |

Half the surface area, sharper model routing, and all the destructive
operations are gone except the one write you actually need
(`snow_add_comment`).

---

## 4. How to integrate TradeRisk MCP with the RCA agent

Your TradeRisk MCP is already the **live** data plane. The RCA agent in this
repo is the **reasoning + snapshot** plane. They complement each other cleanly.

```
              ┌─────────────────────────────────────────────────┐
              │                 RTCE AI                       │
              │                                                 │
              │   ┌───────────────────────────────────────┐     │
              │   │ ChromaDB (snapshots: fast retrieval)  │     │
              │   │   source_code, splunk_app, splunk_perf,│    │
              │   │   controlm_logs, controlm_defs,        │    │
              │   │   vendor_docs, sn_incidents (new)      │    │
              │   └───────────────────────────────────────┘     │
              │                  │                              │
              │                  │ vector search                │
              │                  ▼                              │
              │   ┌───────────────────────────────────────┐     │
              │   │ Retriever + Reranker + Phi-3          │     │
              │   └───────────┬───────────────────┬───────┘     │
              │               │                   │             │
              │          if needs                 │             │
              │          live data                │             │
              │               ▼                   ▼             │
              │   ┌───────────────────┐    ┌────────────────┐   │
              │   │ TradeRisk MCP     │    │ snow_add_comment│  │
              │   │ client (37 tools) │    │ (post RCA back)│   │
              │   └───────────────────┘    └────────────────┘   │
              └─────────────────────────────────────────────────┘
                          │                         │
                          ▼                         ▼
                Live Splunk/Jira/...       Live ServiceNow ticket
```

**Two integration modes:**

### Mode A: TradeRisk as an ingestion source for the vector store

For each of the 6 backends, write a thin ingester in `ingestion/` that calls
the relevant **read** tool in TradeRisk MCP, chunks the output, and writes to
a new ChromaDB collection. Advantages: fast retrieval, works offline, natural
fit for "last 7 days of incidents" style queries.

Already in this repo: `splunk_logs.py`, `source_code.py`, etc. Add:

- `ingestion/servicenow_tickets.py` — calls `snow_search_incidents` nightly,
  chunks each incident into a ChromaDB `sn_incidents` collection.
- `ingestion/jira_tickets.py` — calls `jira_search` for recent / linked tickets.
- `ingestion/confluence_runbooks.py` — replaces `vendor_docs` for
  Confluence-hosted runbooks.

### Mode B: TradeRisk as an agent tool (live lookup)

For queries where the vector store is stale or the answer requires fresh
data — e.g., "is INC0012345 still open?" — the agent should call the MCP tool
live.

Add `agent/mcp_tools.py` that opens a stdio connection to
`TradeRisk_MCPServer.py` and exposes the 37 trimmed tools as Python functions
the agent can call in a ReAct loop.

**Recommended: use Mode A for everything except the very latest state.** A 6-h
refresh cycle is a good default. Mode B for any query that contains a ticket
ID newer than the last refresh.

### The one write: post RCA back to ServiceNow

The agent in this repo now includes `agent/rca_publisher.py` and a
"Post RCA to SN ticket" button in the Streamlit UI. See
[SN_POSTING.md](SN_POSTING.md) or the README section "Posting the RCA back".

The posting flow:
1. User asks: "Why did X fail? SN ticket: INC0012345"
2. Agent retrieves + produces the RCA answer.
3. User clicks **Post RCA to INC0012345** in the UI.
4. Agent formats the answer + top citations as a work-notes comment.
5. Agent calls `snow_add_comment(incident_id, text)` via the TradeRisk MCP.
6. ServiceNow ticket now has the RCA attached; the team sees it in SN without
   leaving their workflow.

### Priority order if you only do three things this week

1. **Add `snow_add_comment` + UI button** — highest user-visible value.
2. **Trim the exposed tool list to 37** — biggest quality win for the Phi-3 router.
3. **Add a startup health check across all 6 backends** — save hours of debugging later.
