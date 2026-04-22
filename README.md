# RTCE AI — Local RAG-powered RCA & Support Assistant

A local-first agent that answers support questions and produces RCAs for production
failures by retrieving across **source code, Splunk logs (app + server perf),
Control-M logs/definitions, and vendor documentation**, then reasoning over the
retrieved context with a locally-hosted LLM (Phi-3 mini). The RCA can be posted
back to the originating ServiceNow ticket in one click.

> **Name is configurable.** The display name is `RTCE AI` by default but can be
> changed in `config.yaml` under `branding:` — the Streamlit UI, ServiceNow
> work-note header, and the doctor CLI all read from there.

Runs entirely on your WSL Ubuntu box. No data leaves your network.

> **Already have a TradeRisk / enterprise MCP server?** See
> [ANALYSIS.md](ANALYSIS.md) for a tool-by-tool keep/drop list that trims the
> 77-tool enterprise MCP to the 37 needed for the RCA use case, plus
> authentication-hardening notes per backend.

---

## 1. Architecture

```
                ┌──────────────────────────────────────┐
    Browser ───▶│  Streamlit UI (app.py) :8501         │
                └──────────────┬───────────────────────┘
                               │ answer(query)
                               ▼
                ┌──────────────────────────────────────┐
                │  Agent (agent/rca_agent.py)          │
                │  • Router — classify intent          │
                │  • Retriever — per-source search     │
                │  • Reranker (cross-encoder)          │
                │  • Prompt assembly                   │
                │  • ReAct-style multi-step loop       │
                └────────┬──────────────┬──────────────┘
                         │              │
                         ▼              ▼
           ┌──────────────────┐   ┌────────────────────────────┐
           │ ChromaDB         │   │ llama-server (Phi-3 Q4_0)  │
           │ (one collection  │   │ http://127.0.0.1:8080      │
           │  per source)     │   └────────────────────────────┘
           └────────▲─────────┘
                    │ writes embeddings
      ┌─────────────┴─────────────────────────────────────────┐
      │              Ingestion pipelines                      │
      │  source_code.py · splunk_logs.py · controlm_logs.py   │
      │  controlm_defs.py · vendor_docs.py                    │
      │  (run offline / on schedule)                          │
      └───────────────────────────────────────────────────────┘

      ┌───────────────────────────────────────────────────────┐
      │  MCP servers (optional — for Claude Code / Cowork)    │
      │  mcp_servers/bitbucket_server.py                      │
      │  mcp_servers/splunk_server.py                         │
      └───────────────────────────────────────────────────────┘
```

**Two lifecycles:**
- **Ingestion** — batch jobs that read sources, chunk, embed, write to ChromaDB. Run on a schedule or manually.
- **Query** — runs per user question. Embed query → retrieve → rerank → prompt Phi-3 → return answer.

The LLM does not know RAG exists; your agent orchestrates everything.

---

## 2. Prerequisites

### 2.1 System
- **OS:** Ubuntu 22.04+ under WSL2 (or native Linux)
- **RAM:** 8 GB minimum, 16 GB recommended (Phi-3 Q4_0 uses ~2.5 GB, embedder ~500 MB, Chroma + OS ~2 GB, reranker ~300 MB)
- **Disk:** ~10 GB free (models + vector DB + logs cache)
- **CPU:** any x86_64 from the last ~5 years; GPU optional but not required

### 2.2 Already have (per your setup)
- `llama-server` running Phi-3 mini 4k Q4_0 on `http://127.0.0.1:<port>` — verify with
  ```bash
  curl http://127.0.0.1:8080/v1/models
  ```
  Default port assumed below is **8080**. Adjust `config.yaml` if different.

### 2.3 To install
```bash
# System packages
sudo apt-get update
sudo apt-get install -y python3.11 python3.11-venv python3-pip git build-essential

# Project venv
cd ~/rca-agent
python3.11 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### 2.4 Credentials / access you need before running ingestion
| Source | What you need | Where it goes |
|---|---|---|
| Bitbucket | App password / HTTP access token, workspace, repo list | `.env` → `BITBUCKET_*` |
| Splunk | Host URL, username + password *or* token, target indexes | `.env` → `SPLUNK_*` |
| Control-M logs | Path to mounted log dir (WSL can see Windows paths via `/mnt/c/...`) | `config.yaml` → `controlm.log_path` |
| Control-M defs | Path to exported XML/JSON job definitions | `config.yaml` → `controlm.def_path` |
| Vendor docs | Local directory with PDFs / DOCX / MD / HTML | `config.yaml` → `vendor_docs.path` |

Copy `.env.example` → `.env` and fill in secrets.

---

## 3. Install & first run — one command

```bash
cd ~/rca-agent                   # wherever you copied this project
./setup.sh                       # idempotent: creates venv, deps, dirs, .env
```

What `setup.sh` does, in order:
1. Checks Python / git / curl prerequisites
2. Creates `data/`, `logs/audit/`, `data/cookies/`, `data/repos/`
3. Copies `.env.example` → `.env` (only if `.env` doesn't exist)
4. Creates `.venv` and installs `requirements.txt`
5. Pre-caches the embedder (`bge-small-en-v1.5`) and reranker
6. Installs Playwright + chromium (for optional SSO fallback)
7. Runs [`scripts/doctor.py`](scripts/doctor.py) as a pre-flight check

Flags:
- `./setup.sh --quick` — skip the reranker warm-up
- `./setup.sh --skip-playwright` — don't pull the browser
- `./setup.sh --minimal` — just venv + deps, nothing else

After setup completes:

```bash
# 1. Fill in credentials
$EDITOR .env

# 2. Point at your repos / indexes / paths
$EDITOR config.yaml

# 3. Sanity-check at any time
python scripts/doctor.py

# 4. First ingestion — start small
python -m ingestion.run_all --only vendor_docs

# 5. Launch UI
./scripts/start_ui.sh            # http://localhost:8501
```

**Tests** (run any time):

```bash
pytest tests/                             # preferred — real pytest, real deps
python scripts/run_tests_offline.py       # fallback when deps aren't installed
                                          # (stubs loguru/tenacity/mcp/chromadb)
```

The offline runner exists for pre-install debugging and CI scenarios where
the full dependency surface isn't available; it uses the same test files.

---

## 4. Repository layout

```
rtce-ai/
├── README.md                   ← you are here
├── requirements.txt
├── .env.example                ← copy to .env and fill
├── config.yaml                 ← tunable knobs
├── app.py                      ← Streamlit UI entry point
│
├── agent/
│   ├── llm_client.py           ← thin client for llama-server (OpenAI-compatible)
│   ├── prompts.py              ← system prompts, templates
│   ├── router.py               ← intent classifier (which sources to search)
│   ├── retriever.py            ← per-source retrieval + cross-encoder rerank
│   ├── rca_agent.py            ← orchestrator (ReAct-style loop)
│   └── context_packer.py       ← fits chunks into 4K window
│
├── vectorstore/
│   ├── embedder.py             ← sentence-transformers wrapper
│   └── store.py                ← ChromaDB wrapper, one collection per source
│
├── ingestion/
│   ├── base.py                 ← base Ingester class
│   ├── source_code.py          ← clones Bitbucket repos, AST-chunks code
│   ├── splunk_logs.py          ← pulls app + server perf logs via Splunk REST
│   ├── controlm_logs.py        ← parses Control-M sysout/sterr logs
│   ├── controlm_defs.py        ← parses Control-M job definitions (XML/JSON)
│   ├── vendor_docs.py          ← PDFs/DOCX/MD/HTML
│   └── run_all.py              ← entry point to run every ingester
│
├── mcp_servers/
│   ├── bitbucket_server.py     ← MCP: search_code, get_file, get_commits
│   └── splunk_server.py        ← MCP: search, get_saved_searches, incident_logs
│
├── scripts/
│   ├── start_llama_server.sh   ← example llama-server launch (reference)
│   ├── run_ingestion.sh        ← wrapper for cron
│   └── start_ui.sh
│
├── data/                       ← ChromaDB persistent store (gitignore)
├── logs/                       ← app logs
└── tests/
    └── test_smoke.py           ← sanity checks
```

---

## 5. Configuration reference

### `.env` — secrets only
```
BITBUCKET_BASE_URL=https://bitbucket.example.com
BITBUCKET_USERNAME=your.user
BITBUCKET_APP_PASSWORD=xxxxxxxx

SPLUNK_HOST=https://splunk.example.com:8089
SPLUNK_USERNAME=your.user
SPLUNK_PASSWORD=xxxxxxxx
# OR
SPLUNK_TOKEN=Bearer xxxxxxxx

LLAMA_BASE_URL=http://127.0.0.1:8080
```

### `config.yaml` — non-secret config
See the file itself — heavily commented. Key knobs:
- `llm.context_window` — set to 4096 for Phi-3 4k
- `retriever.top_k_per_source` — usually 3
- `retriever.rerank_top_n` — usually 5
- `ingestion.source_code.repos` — list of Bitbucket repos to index
- `ingestion.splunk.indexes` — app + perf indexes
- `ingestion.splunk.lookback_days` — how much history to pull

---

## 6. Universes — Legacy (4.9) and New (5.3)

The agent supports multiple parallel application stacks. Each is a
**universe**; every ingested chunk is tagged with one of:

| Tag | Meaning |
|---|---|
| `legacy` | Legacy 4.9 data — only returned when Legacy is selected |
| `new` | New 5.3 data — only returned when New is selected |
| `shared` | Vendor docs, verified cross-stack runbooks — returned in **both** |

The sidebar has a radio at the top: **Legacy (4.9)** / **New (5.3)**. Every
query, retrieval, feedback verdict, and audit entry is scoped to the selected
universe. A Legacy RCA will never leak into a New conversation, and vice
versa.

Add / rename / remove universes in `config.yaml` under `universes:`. Each
universe block declares its own `source_code.repos`, `splunk.app_indexes`,
`splunk.perf_indexes`, `controlm.log_path`, `controlm.def_path`, and
`hostnames` pattern.

Retrieval filter (applied automatically):
```python
where={"universe": {"$in": [selected, "shared"]}}
```

## 7. Ingestion triggers — scheduled vs event vs on-demand

Not every source should refresh at the same cadence. Recommended policy,
shipped in [`scripts/schedule.cron`](scripts/schedule.cron):

| Source | Trigger | Cadence | Why |
|---|---|---|---|
| Splunk app logs | **Scheduled** | 15 min | Continuous stream; incidents need fresh data |
| Splunk perf | Scheduled | 1 h | Hourly statistical summaries are enough |
| Control-M logs | Scheduled | 15 min | Captures recent job runs |
| Control-M defs | Scheduled | Daily | Schedule edits are rare |
| Source code | **Event (webhook)** — fallback to hourly | On commit / hourly | Ground truth changes on PR merge |
| Vendor docs | Scheduled | Weekly | Change very rarely |
| Feedback runbook | **Event (after each verdict)** + hourly | Sub-second + hourly | Instant learning loop |

Three trigger mechanisms:

**1. Scheduled (cron).** The default for everything. Install:
```bash
# review paths in the file first
crontab scripts/schedule.cron
```

**2. Event-driven.**
- *Feedback runbook:* every time a user clicks a verdict, a fire-and-forget
  subprocess re-runs `python -m ingestion.feedback_runbook`. The new
  precedent is retrievable within a second or two. Disable with
  `FEEDBACK_AUTO_INGEST=false`.
- *Source code:* run [`scripts/webhook_receiver.py`](scripts/webhook_receiver.py)
  on port 9090 and point Bitbucket's post-receive webhook at it. The
  receiver maps the pushed repo to its universe (via `config.yaml`) and
  kicks off an immediate re-ingest.

**3. On-demand (UI button).** The **Refresh now** expander in the sidebar
lets you re-run any ingester for the current universe. Intended for
active-incident scenarios where cron's 15-min window might be too stale
— **not** as a substitute for the cron pipeline.

Cron job logs land in `logs/ingestion/` per universe+source, timestamped.

## 8. How ingestion works per source

### 6.1 Source code (Bitbucket)
- Clones each configured repo into `data/repos/<repo>/`
- Parses with `tree-sitter` for supported languages; falls back to line-based chunking
- One chunk per top-level function / class, carries metadata: `repo, file_path, symbol, language, last_modified`
- Collection: `source_code`

### 6.2 Splunk app logs
- Runs configured SPL queries (default: `index=<app_index> (ERROR OR WARN OR FATAL)`) with `earliest=-<lookback>d`
- Bucketed into 5-minute incident windows, deduped by error signature
- Metadata: `timestamp, host, source, severity, signature_hash`
- Collection: `splunk_app`

### 6.3 Splunk server perf logs
- Queries performance indexes (CPU, memory, disk, JVM) and summarizes each 1-hour window into a stat line
- Keeps raw anomalous windows verbatim
- Collection: `splunk_perf`

### 6.4 Control-M logs
- Walks `controlm.log_path`, one chunk per job run
- Extracts exit code, start/end times, order_id, parent job
- Collection: `controlm_logs`

### 6.5 Control-M definitions
- Parses exported XML (EMAPI format) or JSON
- One chunk per job definition preserving full structure
- Collection: `controlm_defs`

### 6.6 Vendor documentation
- PDFs via `pypdf`, DOCX via `python-docx`, MD/HTML handled natively
- Recursive semantic chunking (~500 tokens, 50 token overlap)
- Preserves heading hierarchy in metadata
- Collection: `vendor_docs`

---

## 9. How the agent handles a query

For a query like **"Why did the FIN_DAILY_BATCH incident happen last night?"**:

1. **Router** sees keywords `incident`, `last night`, `FIN_DAILY_BATCH` → classifies as `RCA`. Selects sources: `controlm_logs`, `controlm_defs`, `splunk_app`, `splunk_perf`, `source_code`.
2. **Retriever** queries each selected collection with top_k=3, applies metadata filters where possible (e.g., `timestamp >= last_24h`, `job_name like FIN_DAILY%`).
3. **Reranker** takes the ~15 candidates, reranks with `bge-reranker-base`, keeps top 5.
4. **Context packer** trims each chunk (strips log noise, keeps signatures over bodies) to fit ~3K tokens.
5. **Phi-3** gets a prompt like:
   ```
   System: You are an SRE assistant. Answer based only on the provided context.
   Cite sources as [tag].

   Context:
   [controlm_logs] Job FIN_DAILY_BATCH run 2026-04-18 02:14 exit=8 ...
   [splunk_app]    2026-04-18 02:13:57 ERROR OrderSvc: DB connection timeout ...
   [splunk_perf]   host fin-db-01 disk /var 98% @ 02:10 ...
   [source_code]   fn retry_with_backoff in orders/retry.py: max_retries=3 ...

   Question: Why did the FIN_DAILY_BATCH incident happen last night?
   ```
6. If the first pass produces a hypothesis that needs verification, the agent loop does a second retrieval pass.
7. Answer returned to Streamlit, rendered in the chat bubble.

---

## 10. MCP servers

Six MCP servers ship in this repo, one per backend, all tailored for small
local models (Phi-3 class). Design philosophy — curated tools, no raw query
languages, tight outputs, example-rich docstrings — is documented in
[`mcp_servers/DESIGN.md`](mcp_servers/DESIGN.md).

**31 tools total** (30 read + 1 write) versus the 77-tool generic mega-MCP.
The one write is `sn_post_rca` — posts the generated RCA to a ServiceNow
incident as a work-note.

**Install all six at once:**
```bash
bash mcp_servers/install_mcp_servers.sh   # registers every server with Claude Code
```

**Or individually:**
```bash
claude mcp add bitbucket  -- python /path/to/rtce-ai/mcp_servers/bitbucket_server.py
claude mcp add splunk     -- python /path/to/rtce-ai/mcp_servers/splunk_server.py
claude mcp add servicenow -- python /path/to/rtce-ai/mcp_servers/servicenow_server.py
claude mcp add jira       -- python /path/to/rtce-ai/mcp_servers/jira_server.py
claude mcp add confluence -- python /path/to/rtce-ai/mcp_servers/confluence_server.py
claude mcp add jenkins    -- python /path/to/rtce-ai/mcp_servers/jenkins_server.py
```

**Small-model tip.** With Phi-3 4K, don't enable all six at once — 31 tool
specs crowd the context window. Enable 2-3 relevant to the session:
- Incident / RCA: `servicenow`, `splunk`, `bitbucket`
- Deploy investigation: `jenkins`, `bitbucket`, `servicenow`
- Knowledge / how-to: `confluence`, `bitbucket`, `jira`
Most users keep only the three they actually reach for day-to-day.

All servers read the same `.env`. Tool inventory:

| Server | Tools |
|---|---|
| **Bitbucket** (7) | `bb_list_repos`, `bb_find_recent_commits`, `bb_get_commit`, `bb_get_commit_diff`, `bb_find_recent_prs`, `bb_get_pr`, `bb_get_file` |
| **Splunk** (6) | `splunk_list_indexes`, `splunk_find_errors`, `splunk_incident_window`, `splunk_check_perf`, `splunk_trace`, `splunk_run_saved_search` |
| **ServiceNow** (6) | `sn_find_recent_incidents`, `sn_get_incident`, `sn_get_incident_comments`, `sn_find_recent_changes`, `sn_get_change`, **`sn_post_rca`** |
| **Jira** (5) | `jira_find_recent_tickets`, `jira_find_tickets_about`, `jira_get_ticket`, `jira_get_ticket_comments`, `jira_get_ticket_changelog` |
| **Confluence** (3) | `confluence_list_spaces`, `confluence_search`, `confluence_get_page` |
| **Jenkins** (4) | `jenkins_find_job`, `jenkins_last_build`, `jenkins_build_log`, `jenkins_recent_failures` |

## 11. Posting the RCA back to a ServiceNow incident

Workflow:

1. User asks a question that mentions an incident, e.g.
   *"Why did FIN_DAILY_BATCH fail on INC0012345 last night?"*
2. The agent extracts `INC0012345` automatically from the query and produces
   the RCA.
3. Below the answer, a collapsible *"Post this RCA to ServiceNow"* panel opens
   pre-filled with the incident number.
4. User chooses posting mode:
   - **Work notes** (default) — internal, visible to the fulfiller group only.
   - **Comments** — customer-visible.
5. User previews the formatted payload, optionally runs **Dry-run**, then
   clicks **Post to ServiceNow**.
6. The agent calls `snow_add_comment` via `agent/rca_publisher.py` and
   confirms success.

The posted work-note format:

```
=== Automated RCA (generated by RTCE AI) ===

Query: why did FIN_DAILY_BATCH fail on INC0012345 last night?
Routing intent: rca

<the agent's answer>

--- Sources ---
  1. [controlm_logs] job_name=FIN_DAILY_BATCH timestamp=2026-04-18T02:14:00
  2. [splunk_app]    timestamp=2026-04-18T02:13:57 host=fin-db-01
  3. [source_code]   repo=PROJECT/billing-service file_path=retry.py

Note: this RCA is an automated draft based on retrieved context.
Please review before acting.
```

**From the CLI** (useful for scripting or a Slack/Teams bot):

```bash
python -m agent.rca_publisher \
    --incident INC0012345 \
    --query "Why did FIN_DAILY_BATCH fail last night?" \
    --dry-run
```

**Safety defaults:**
- Work notes (internal) by default, not customer-visible comments.
- Every post includes the "automated draft" disclaimer footer.
- The UI always shows a preview before posting.
- Dry-run does no HTTP write.
- The integration SN account should have write access **only** to
  `incident.work_notes` via an ACL — not full incident write. See
  [ANALYSIS.md § 2.7](ANALYSIS.md#27-cross-cutting-auth-improvements).

---

## 12. Feedback loop — how the agent gets better over time

Every answer is a **draft** until a human confirms it. The UI shows three
buttons under each RCA:

- **✓ Spot-on** — the agent nailed it. The response is captured as a verified
  precedent.
- **≈ Close but not complete** — the agent was directionally right but missed
  something. Reviewer types the canonical RCA; that text (not the agent's
  original) becomes the verified precedent.
- **✗ Incorrect** — no runbook entry is created. The note is kept for
  analytics, but the pattern is not reinforced.

Feedback flows:

```
  user rates  ─▶  logs/feedback/YYYY-MM-DD.jsonl
                        │
                        ▼
          python -m ingestion.feedback_runbook
                        │
                        ▼
              ChromaDB: feedback_runbook
                        │
                        ▼
          Retriever ALWAYS queries it + applies
          an additive rerank boost (config: 0.25)
                        │
                        ▼
          Prompt includes [feedback_runbook] chunks;
          system prompt tells the model to treat them
          as authoritative precedent
                        │
                        ▼
          Audit records "precedent used: spot_on by
          <reviewer> (origin trace <id>)" so you can
          trace which prior reviews are guiding the agent
```

**The runbook is the agent's memory of what "good" looks like**, expressed
as retrieval. No fine-tuning, no RLHF — just verified text that the model
sees first because of the boost.

**Commands:**

```bash
# Review unreviewed RCAs from the CLI (interactive)
python scripts/review_queue.py --days 7 --limit 10

# Just counts — how much review is backed up
python scripts/review_queue.py --stats

# Export the entire verified runbook as markdown for a knowledge base
python scripts/review_queue.py --export verified_runbook.md

# Refresh the retrieval runbook after adding feedback
python -m ingestion.feedback_runbook
```

**Operational pattern.** Add to cron after ingestion refresh:

```
0 */6 * * *  cd ~/rca-agent && .venv/bin/python -m ingestion.run_all
```

`run_all` includes `feedback_runbook`, so every refresh re-builds the
authoritative precedents collection from that day's new reviews.

**Safety default.** A "close" verdict's canonical text **replaces** the
agent's original answer in the runbook. If a reviewer walks away without
typing a correction the rating is not saved — preventing accidental
reinforcement of an incomplete answer.

## 13. Audit trail — why the agent said what it said

Every `answer()` writes a JSONL entry to `logs/audit/YYYY-MM-DD.jsonl` capturing:

- timestamp + `trace_id`
- the query
- routing decision (intent + sources)
- each retrieved chunk with score, source tag, metadata, and a preview
- packed-context size and prompt token estimate
- LLM model, duration, full response
- any tools called
- anything the agent flagged along the way (e.g., "two-stage summarisation")

View entries:

```bash
python scripts/view_audit.py --tail 10
python scripts/view_audit.py --trace abc123def456
python scripts/view_audit.py --days 3 --grep FIN_DAILY
python scripts/view_audit.py --json                      # machine-readable
```

The Streamlit UI shows the trace-id under each response; copy and paste it
into the CLI to see the full reasoning path.

**PII / secrets.** Audit logs contain user queries and LLM responses — treat
them as sensitive. Built-in regex scrubbing redacts bearer tokens, obvious
`password:`/`token:` patterns, 16-digit card numbers, and SSN-shaped strings.
Add more via env: `AUDIT_SCRUB_PATTERNS=one_regex,another_regex`. Disable
auditing entirely with `AUDIT_DISABLED=true`.

## 14. Where you fine-tune for your specifics

Everywhere marked `# TODO:` in the code. The hotspots:

1. **`config.yaml`** — Bitbucket repo names, Splunk index names, Control-M paths, vendor doc directory.
2. **`ingestion/splunk_logs.py`** — the `build_query()` function. Your SPL will vary (you might filter by app, sourcetype, environment).
3. **`ingestion/controlm_logs.py`** — the `parse_log_entry()` function. Control-M log formats differ by site.
4. **`agent/router.py`** — intent heuristics. Add rules that match your ticketing/ops vocabulary.
5. **`agent/prompts.py`** — the RCA system prompt. Inject your runbook conventions, severity taxonomy.
6. **Scheduling** — add `scripts/run_ingestion.sh` to cron:
   ```
   0 */6 * * *  /home/you/rtce-ai/scripts/run_ingestion.sh >> /home/you/rtce-ai/logs/ingest.log 2>&1
   ```

---

## 15. Phi-3 4K context — the hard constraint

The 4K window is the tightest design pressure in this system. The budget:

| Slice | Tokens |
|---|---|
| System prompt + instructions | ~500 |
| Retrieved context (your RAG payload) | ~2800 |
| Answer (max_new_tokens) | ~600 |
| Headroom | ~196 |
| **Total** | 4096 |

Mechanisms that keep you inside this budget:
- **Per-source top_k is small** (default 3).
- **Reranking** picks the best 5 overall; the rest are dropped.
- **Context packer** (`agent/context_packer.py`) trims each chunk — strips stack-trace noise, keeps function signatures over full bodies, truncates long log lines to first+last 200 chars.
- **Two-stage summarization** for RCA: each retrieved chunk is first condensed to one sentence in a cheap preliminary pass, then the final pass synthesizes across the one-liners. Enabled when `rca.two_stage: true` in config.

If you later move to an 8K or 32K variant (e.g., Phi-3 medium 128K, Mistral-7B, Llama-3.1-8B), just bump `llm.context_window` in config — nothing else changes.

---

## 16. Running it day-to-day

- **Ask a question:** open Streamlit UI → type in the chat box.
- **Refresh knowledge:** `python -m ingestion.run_all` (or cron).
- **Refresh just one source:** `python -m ingestion.splunk_logs`, `python -m ingestion.source_code`, etc.
- **Wipe & rebuild a collection:** `python -m ingestion.source_code --wipe`.
- **Smoke test:** `pytest tests/`

---

## 17. Known limitations (with a 4K small model)

Be honest with your users about these:

- **Multi-hop reasoning** (A → B → C chains) degrades past 2 hops. Keep RCAs focused on a single failure.
- **Cross-document synthesis** of 5+ sources: quality depends heavily on retrieval; when context is noisy the answer will be too.
- **No long-term conversational memory** beyond one session. (Easy to add a Chroma "conversations" collection later.)
- **No code execution / test running** — the agent answers from retrieval, it does not run your code.

Upgrade paths when you can run a bigger model:
- Swap Phi-3 → Llama-3.1-8B-Instruct Q4 (still fits 16 GB) — much better synthesis.
- Bump context to 8K / 32K — drop two-stage summarization, retrieve more chunks.
- Add GPU — 10× faster inference, enables larger models.

---

## 18. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `Connection refused` on llama-server | llama-server not running or wrong port | `curl http://127.0.0.1:8080/v1/models`; update `.env` |
| Answers ignore the context | Prompt too long, context got truncated by server | Lower `retriever.rerank_top_n`, check `agent/context_packer.py` truncation |
| "I don't know" for things you've ingested | Poor retrieval | Check the collection count: `python -m vectorstore.store --stats`; improve chunking for that source |
| Splunk ingestion timing out | Query too broad | Narrow SPL in `config.yaml` or reduce `lookback_days` |
| Embedder slow on first run | Model download | First run pulls `bge-small-en-v1.5` (~130 MB); subsequent runs are fast |

---

## 19. Security posture

- All secrets in `.env`, never committed (see `.gitignore`).
- MCP servers bind to stdio by default; when run as sidecars they never open a port.
- ChromaDB is local-only (persistent directory `./data/chroma`).
- No data leaves your WSL host; llama-server, embedder, and reranker all run locally.
- If you later expose the Streamlit UI beyond localhost, put it behind an auth proxy.
