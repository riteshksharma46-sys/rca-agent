"""Interactive UI demo — same Streamlit app, no real backend needed.

Stubs out:
  - the LLM (returns a canned RCA after a short delay)
  - retrieval (returns hand-crafted chunks including a feedback_runbook precedent)
  - ChromaDB stats (returns fake numbers)
  - ServiceNow posting (logs the call, no network)

Run:
    pip install streamlit
    streamlit run demo/demo_ui.py

Everything else (buttons, feedback flow, SN preview, runbook stats panel) is
the real app code, so you get a faithful click-through.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

# Put project root on PYTHONPATH so the real modules import
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Route audit + feedback to demo-scoped directories so you don't pollute real logs
os.environ["AUDIT_DISABLED"] = "false"
DEMO_LOGS = PROJECT_ROOT / "demo" / "_demo_logs"
(DEMO_LOGS / "audit").mkdir(parents=True, exist_ok=True)
(DEMO_LOGS / "feedback").mkdir(parents=True, exist_ok=True)

from agent import audit, feedback
audit.AUDIT_DIR = DEMO_LOGS / "audit"
feedback.FEEDBACK_DIR = DEMO_LOGS / "feedback"


# -----------------------------------------------------------------
# Fakes
# -----------------------------------------------------------------
class _FakeLLM:
    model = "phi3-mini (demo)"
    context_window = 4096
    default_max_new_tokens = 600
    default_temperature = 0.1

    def chat(self, messages, max_tokens=None, temperature=None, stop=None):
        time.sleep(1.0)  # feels real-ish

        # Infer the universe from the context bundled into the user message —
        # the fake retriever stamps `host=fin-legacy-...` vs `host=fin-new-...`.
        ctx = " ".join(m.get("content", "") for m in messages)
        host = "fin-legacy-db-01" if "fin-legacy" in ctx else "fin-new-db-01"

        return (
            f"**Most likely root cause:** the job failed at 02:14 when the "
            f"`/var` filesystem on `{host}` reached 98% utilisation, "
            f"triggering DB connection timeouts that exceeded `max_retries=3` "
            f"in the orders service.\n\n"
            f"**Evidence:**\n"
            f"- [feedback_runbook] Verified precedent from 2026-03-22 by alice — "
            f"identical pattern on the same service.\n"
            f"- [controlm_logs] `FIN_DAILY_BATCH` exit=8 at 2026-04-18T02:14:00\n"
            f"- [splunk_app] 02:13:57 `OrderSvc: DB connection timeout` × 47 events\n"
            f"- [splunk_perf] host `{host}` `/var` at 98% @ 02:10–02:20\n\n"
            f"**Blast radius:** overnight batch; no customer impact until 06:00 reporting.\n\n"
            f"**Immediate mitigation:** free `/var` on `{host}`, rerun the job, "
            f"monitor disk for 2h.\n"
        )

    def chat_stream(self, messages, max_tokens=None, temperature=None):
        for chunk in self.chat(messages).split(" "):
            yield chunk + " "
            time.sleep(0.02)


def _fake_retrieve(query, sources, universe=None, where_per_source=None):
    """Return plausible fake chunks for the demo.

    Accepts the same signature as the real retriever (universe kwarg added
    after the universe-scoping feature). Different fake chunks per universe
    so the Legacy / New toggle visibly changes the answer.
    """
    from agent.retriever import RetrievedChunk

    if universe == "legacy":
        host, repo, branch_id = "fin-legacy-db-01", "PROJECT/orders-legacy", "L-4A2B"
    else:
        host, repo, branch_id = "fin-new-db-01", "PROJECT/orders-v2", "N-7C9D"

    return [
        RetrievedChunk(
            text=(f"# Precedent: VERIFIED SPOT-ON\nalice reviewed 2026-03-22 "
                  f"(universe={universe or 'new'})\n\n"
                  f"Query: FIN_DAILY_BATCH fail overnight\n"
                  f"Canonical RCA: /var fills on {host} overnight when archive "
                  f"log rotation skipped. Free /var, rerun, no customer impact."),
            source="feedback_runbook",
            metadata={"source": "feedback_runbook", "trace_id": "prev-abc123",
                      "verdict": "spot_on", "reviewer": "alice",
                      "universe": universe or "new",
                      "title": "Verified RCA (spot_on)"},
            score=0.91,
        ),
        RetrievedChunk(
            text=f"FIN_DAILY_BATCH exit=8 at 2026-04-18T02:14:00 order_id={branch_id}",
            source="controlm_logs",
            metadata={"source": "controlm_logs", "job_name": "FIN_DAILY_BATCH",
                      "universe": universe or "new",
                      "timestamp": "2026-04-18T02:14:00"},
            score=0.82,
        ),
        RetrievedChunk(
            text=f"2026-04-18T02:13:57 OrderSvc ERROR DB connection timeout after 3 retries (repo={repo})",
            source="splunk_app",
            metadata={"source": "splunk_app", "host": host,
                      "universe": universe or "new",
                      "timestamp": "2026-04-18T02:13:57", "severity": "ERROR"},
            score=0.78,
        ),
        RetrievedChunk(
            text=f"host={host} ts=02:10 cpu=31 mem=64 disk_max_pct=98",
            source="splunk_perf",
            metadata={"source": "splunk_perf", "host": host,
                      "universe": universe or "new",
                      "timestamp": "2026-04-18T02:10:00"},
            score=0.74,
        ),
    ]


def _fake_collection_stats():
    return {
        "source_code": 12_841,
        "splunk_app": 3_207,
        "splunk_perf": 2_896,
        "controlm_logs": 482,
        "controlm_defs": 301,
        "vendor_docs": 1_104,
        "feedback_runbook": 27,
    }


def _fake_publish(number, query, result, work_notes=True, dry_run=False):
    from agent.rca_publisher import PublishResult, format_rca_as_work_note
    body = format_rca_as_work_note(query, result)
    if dry_run:
        return PublishResult(True, number, f"DRY RUN — {len(body)} chars prepared:\n\n{body}")
    return PublishResult(True, number, f"(demo) would post {len(body)} chars to {number} as "
                                       f"{'work_notes' if work_notes else 'comments'}")


# -----------------------------------------------------------------
# Patch the real app
# -----------------------------------------------------------------
import agent.rca_agent as _rca_agent
import agent.retriever as _retriever
import agent.rca_publisher as _publisher
import vectorstore.store as _store

_retriever.retrieve = _fake_retrieve
_rca_agent.retrieve = _fake_retrieve
_store.all_collection_stats = _fake_collection_stats
_publisher.publish_rca_to_incident = _fake_publish


# Replace RCAAgent.__init__ with one that never tries to reach the real
# llama-server. Must be a proper function (not a lambda) — __init__ must
# return None, and lambdas return their expression.
from agent.config import load_config as _load_config


def _patched_rcaagent_init(self, llm=None):
    self.llm = _FakeLLM()
    self.cfg = _load_config()


_rca_agent.RCAAgent.__init__ = _patched_rcaagent_init


# -----------------------------------------------------------------
# Hand over to the real app.py
# -----------------------------------------------------------------
import runpy
runpy.run_path(str(PROJECT_ROOT / "app.py"), run_name="__main__")
