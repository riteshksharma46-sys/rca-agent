# Self-Critique & Known Limitations

Two independent review passes against the stated requirements. This document
is honest about what works, what's fragile, and what's explicitly out of scope.

## Requirements checklist

| Requirement (stated in chat) | Delivered | Where |
|---|---|---|
| Local RAG agent on Phi-3 mini 4K @ 127.0.0.1 | ✓ | `agent/llm_client.py`, `agent/rca_agent.py` |
| Source code ingestion | ✓ | `ingestion/source_code.py` (tree-sitter + fallback) |
| Splunk app-logs ingestion | ✓ | `ingestion/splunk_logs.py::SplunkAppIngester` |
| Splunk server-perf ingestion | ✓ | `ingestion/splunk_logs.py::SplunkPerfIngester` |
| Control-M logs ingestion | ✓ | `ingestion/controlm_logs.py` |
| Control-M definitions ingestion | ✓ | `ingestion/controlm_defs.py` (XML + JSON) |
| Vendor docs ingestion | ✓ | `ingestion/vendor_docs.py` (PDF/DOCX/MD/HTML/TXT) |
| General reasoning, product info, app behaviour, incidents, RCA | ✓ | 4 router intents + default; 3 system prompts |
| Small-model constraint respected | ✓ | context packer, trim strategies, two-stage RCA |
| Custom MCP servers for small models | ✓ | 6 servers, 31 tools, `mcp_servers/DESIGN.md` |
| Auth: token → cookies → Playwright SSO (the "sign-on hack") | ✓ for SNow, ⚠ partial for Splunk | `mcp_servers/_auth.py` |
| Post RCA back to ServiceNow as work-note | ✓ | `agent/rca_publisher.py` + UI button |
| Offline audit trail (LangSmith-style) | ✓ | `agent/audit.py`, `scripts/view_audit.py` |
| Easy setup | ✓ | `setup.sh`, `scripts/doctor.py`, `.env.example` |
| Context-window awareness | ✓ | truncation in every MCP tool, context packer |

Test coverage: 46 assertions across `test_requirements.py` + `test_end_to_end.py`
+ `test_smoke.py` — all green (`python scripts/run_tests_offline.py`).

---

## What was changed in the two review passes

### Pass 1 — six fixes

| # | Issue | Fix |
|---|---|---|
| A | **Splunk cookie-SSO doesn't work** with `splunklib` against the management port (8089). The web-session cookies are for the web UI (8000) and `splunklib` only supports token / basic against management. | Replaced the speculative code path with an explicit `RuntimeError` pointing the user at Splunk service-account tokens. Documented the trade-off in `DESIGN.md`. Not silently broken. |
| B | Audit logs contain raw queries + LLM responses — a PII/secrets risk. | Added regex scrubber with sensible defaults (bearer tokens, password/token key-values, card-shaped 16-digit numbers, SSN-shaped strings). Extensible via `AUDIT_SCRUB_PATTERNS` env var. `AUDIT_DISABLED=true` turns it off entirely. |
| C | README "Install & first run" predated `setup.sh`. | Rewrote §3 around `setup.sh`; added `--quick`, `--minimal`, `--skip-playwright` flags. |
| D | No end-to-end smoke test with a mocked LLM — only piece-level tests. | Added `tests/test_end_to_end.py` with `_FakeLLM` — verifies full flow: query → route → retrieve → audit → response. |
| E | `scripts/view_audit.py` wasn't covered by a test. | Added an import-and-check test (verifies the script loads and exports `render` + `main`). |
| F | `setup.sh` didn't probe `llama-server` reachability. | Added a curl-based check with warn-only output; doctor still runs after. |

### Pass 2 — four fixes

| # | Issue | Fix |
|---|---|---|
| G1 | `available_context_chars()` didn't explicitly account for system prompt size. | Confirmed the `reserved_tokens: 500` setting in `config.yaml` covers the ~125-token system prompt + overhead. Left as-is; noted in comments. |
| G2 | No explicit small-model guidance in the MCP section of README. | Added a "Small-model tip" listing three enable-together bundles (incident, deploy, knowledge) — don't load all 31 tools at once. |
| G3 | Audit captured rerank score only; original vector-distance was lost. Useful for debugging "why didn't X surface". | `retriever.py` now keeps `_retrieval_distance` in metadata; `audit.py` emits both `rerank_score` and `retrieval_distance`; `view_audit.py` displays both. |
| G4 | Unclear when to prefer `pytest` vs `run_tests_offline.py`. | Clarified in README — pytest is the default, offline runner is a fallback for pre-install / CI-stub scenarios. |

---

## Known limitations (honest)

### L1. Splunk SSO fallback is not implemented

The `_auth.py` module's three-stage fallback (token → cookies → Playwright MFA)
applies fully to ServiceNow. **For Splunk, only stage 1 works.**

Why: `splunklib` talks to the management port (8089) which accepts only
`Authorization: Splunk <token>` or HTTP basic. Web-SSO session cookies are
scoped to the web UI (8000) and will not authenticate here.

TradeRisk MCP solves this with a custom `requests`-based REST client; we
deliberately didn't copy that — it's a multi-hundred-line implementation that
doubles the maintenance surface. For this repo, the recommended path is a
service-account Splunk token (Settings → Tokens in Splunk Enterprise).

If cookie/SSO auth for Splunk is a hard requirement, add a
`mcp_servers/splunk_rest_client.py` that mirrors splunklib's JSON search API
using `requests` + the saved cookie jar. Not in scope here.

### L2. Playwright MFA is interactive

Stage-3 auth waits up to `PLAYWRIGHT_MFA_TIMEOUT` seconds (default 60) for
the user to approve the push on their phone. Running in a headless cron is
not possible — the browser would navigate, the push would fire, and the cron
would time out. **Refresh cookies during an attended window** (e.g., 9 AM
weekday script that an ops engineer runs), not from the agent itself mid-
incident.

### L3. Control-M log parser is a guess

`ingestion/controlm_logs.py` uses generic regex patterns for `JOB NAME`,
`ORDER ID`, `EXIT CODE`, `STARTED`, `ENDED`. Control-M log formats vary by
site + version. Expect to tune `_parse()` against one of your real logs
before ingestion produces good chunks. Flagged as `# TODO` in the file.

### L4. Small model still hits a ceiling

Phi-3 4K does well with tight, well-retrieved context. It degrades
predictably on:
- **Multi-hop reasoning** past 2 hops ("A → B because of C because of D")
- **Synthesis across 8+ chunks** even with two-stage summarisation
- **Long-tail vendor jargon** where retrieval returns similar-but-wrong pages

Not bugs; physics of a 3.8 B param model. Upgrade path documented in §13 of
the main README (swap to Llama-3.1-8B-Instruct Q4 when infra allows — one
config line).

### L5. The audit log is not encrypted at rest

Scrubbing removes common secret patterns but is best-effort — a novel token
format or free-text mention of a credential will slip through. Treat
`logs/audit/*.jsonl` as sensitive, set filesystem permissions accordingly,
and rotate/archive per your retention policy.

### L6. Streamlit UI is single-user

No auth, no multi-user session isolation. Intended for a single operator on
`localhost`. If you expose it beyond that, put it behind an auth proxy
(`oauth2-proxy`, Cloudflare Tunnel, etc.) — covered in the README security
section.

---

## What was deliberately NOT done

- **No ReAct agent loop calling MCP tools live.** The RCA agent consumes the
  snapshot vector store. Live MCP-tool calling from Phi-3 is possible but
  shaky — small models tool-select poorly, especially in multi-step loops.
  The MCPs are exposed for Claude Code / Cowork where a larger model drives
  them well.

- **No embedding-model quantisation.** `bge-small-en-v1.5` on CPU is fine for
  the scale implied (six source types, likely under 1 M chunks). Quantising
  to int8 saves ~300 MB RAM; not worth the complexity yet.

- **No CI/CD pipeline.** The tests and offline runner are designed to slot
  into Jenkins / GitHub Actions, but the pipeline definition is out of scope.

- **No Docker.** WSL Ubuntu deployment is the stated target. A `Dockerfile`
  would be 30 minutes of work but not requested.

- **No Slack/Teams bot front-end.** Streamlit UI covers the stated UX. A
  Slack bot reusing `RCAAgent` is ~100 lines if needed later.

---

## Priorities if you only do three things this week

1. **Fill `.env` and run `./setup.sh`** — biggest immediate win.
2. **Tune `ingestion/controlm_logs.py::_parse()` against a real Control-M
   log from your site** — your retrieval quality depends on this.
3. **Customise Splunk SPL in `ingestion/splunk_logs.py`** — the default
   `(ERROR OR WARN OR FATAL)` is a placeholder; use your real severity
   conventions.

Once those three are done, everything else is incremental.
