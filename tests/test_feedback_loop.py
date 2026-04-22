"""Tests for the human-in-the-loop feedback → runbook → retrieval cycle.

Covers the full closed loop:
  1. Agent answers, trace_id is issued.
  2. Human records a verdict (spot_on / close / incorrect).
  3. Ingester turns verified verdicts into feedback_runbook chunks.
  4. Retriever prioritises runbook chunks for similar queries.
  5. Agent emits an audit note when precedent was used.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# Verdict vocabulary + validation
# ---------------------------------------------------------------------------
def test_verdicts_exposed():
    from agent import feedback

    assert feedback.SPOT_ON == "spot_on"
    assert feedback.CLOSE == "close"
    assert feedback.INCORRECT == "incorrect"
    assert set(feedback.VALID_VERDICTS) == {"spot_on", "close", "incorrect"}


def test_feedback_rejects_unknown_verdict():
    from agent import feedback

    with pytest.raises(ValueError, match="verdict"):
        feedback.Feedback(
            trace_id="t1",
            verdict="bogus",
            query="q",
            original_answer="a",
        ).validate()


def test_close_requires_canonical_answer():
    from agent import feedback

    with pytest.raises(ValueError, match="canonical_answer"):
        feedback.Feedback(
            trace_id="t1",
            verdict=feedback.CLOSE,
            query="q",
            original_answer="a",
            canonical_answer="",
        ).validate()


# ---------------------------------------------------------------------------
# Record + roundtrip
# ---------------------------------------------------------------------------
def test_record_spot_on_auto_populates_canonical(monkeypatch, tmp_path):
    from agent import feedback

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    fb = feedback.record(
        trace_id="trace-abc",
        verdict=feedback.SPOT_ON,
        query="why did FIN_DAILY_BATCH fail",
        original_answer="disk on fin-db-01 hit 98%",
        reviewer="ritesh",
    )
    # spot-on: canonical must default to original answer
    assert fb.canonical_answer == "disk on fin-db-01 hit 98%"
    entries = list(feedback.iter_all())
    assert len(entries) == 1
    assert entries[0].reviewer == "ritesh"


def test_record_close_uses_reviewer_text(monkeypatch, tmp_path):
    from agent import feedback

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    fb = feedback.record(
        trace_id="trace-xyz",
        verdict=feedback.CLOSE,
        query="why job failed",
        original_answer="agent said X",
        canonical_answer="real RCA: disk AND a stuck cursor in upstream service",
        reviewer="alice",
    )
    assert "stuck cursor" in fb.canonical_answer
    # The original_answer is preserved for audit, but canonical is what
    # enters the runbook.
    assert fb.original_answer == "agent said X"


def test_incorrect_verdict_kept_for_analytics(monkeypatch, tmp_path):
    from agent import feedback

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    feedback.record(
        trace_id="t-wrong",
        verdict=feedback.INCORRECT,
        query="q",
        original_answer="bad answer",
        notes="hallucinated a job that doesn't exist",
    )
    counts = feedback.summary_counts(days_back=1)
    assert counts[feedback.INCORRECT] == 1
    # But it's the ingester's job to skip incorrect entries — see below.


def test_get_for_trace_returns_match(monkeypatch, tmp_path):
    from agent import feedback

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    feedback.record("T1", feedback.SPOT_ON, "q1", "a1")
    feedback.record("T2", feedback.SPOT_ON, "q2", "a2")
    got = feedback.get_for_trace("T2")
    assert got is not None
    assert got.query == "q2"
    assert feedback.get_for_trace("missing") is None


# ---------------------------------------------------------------------------
# Ingester — skips incorrect, builds chunks for spot_on + close
# ---------------------------------------------------------------------------
def test_ingester_skips_incorrect_emits_others(monkeypatch, tmp_path):
    from agent import feedback
    from ingestion.feedback_runbook import FeedbackRunbookIngester

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)

    feedback.record("t-spot", feedback.SPOT_ON, "why did X fail", "disk full", reviewer="r1")
    feedback.record("t-close", feedback.CLOSE, "why did Y fail", "agent: Z",
                    canonical_answer="real: memory pressure", reviewer="r2")
    feedback.record("t-bad",  feedback.INCORRECT, "why did W fail", "wrong answer", notes="hallucinated")

    chunks = list(FeedbackRunbookIngester().yield_chunks())
    trace_ids = {c.metadata["trace_id"] for c in chunks}
    assert "t-spot" in trace_ids
    assert "t-close" in trace_ids
    assert "t-bad" not in trace_ids, "incorrect entries must not enter the runbook"


def test_ingester_chunk_format_has_precedent_framing(monkeypatch, tmp_path):
    from agent import feedback
    from ingestion.feedback_runbook import FeedbackRunbookIngester

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    feedback.record("t1", feedback.SPOT_ON, "why fail", "RCA text", reviewer="alice")

    chunks = list(FeedbackRunbookIngester().yield_chunks())
    assert len(chunks) == 1
    text = chunks[0].text
    assert "Precedent" in text
    assert "VERIFIED SPOT-ON" in text
    assert "alice" in text
    assert "RCA text" in text
    assert chunks[0].metadata["verdict"] == feedback.SPOT_ON


# ---------------------------------------------------------------------------
# Retriever — runbook boost + cap
# ---------------------------------------------------------------------------
def test_config_declares_feedback_runbook_collection():
    from agent.config import load_config

    cfg = load_config()
    collections = cfg["vector_store"]["collections"]
    assert "feedback_runbook" in collections, \
        "config.yaml must declare the feedback_runbook collection"
    assert cfg["retriever"].get("always_include") == ["feedback_runbook"] \
        or "feedback_runbook" in cfg["retriever"].get("always_include", []), \
        "retriever.always_include must contain feedback_runbook"
    assert cfg["retriever"].get("runbook_rerank_boost", 0) > 0, \
        "runbook_rerank_boost must be positive"


def test_run_all_registers_feedback_ingester():
    from ingestion.run_all import INGESTERS

    assert "feedback_runbook" in INGESTERS


# ---------------------------------------------------------------------------
# Agent — audit note when precedent is used
# ---------------------------------------------------------------------------
def test_agent_notes_precedent_use(monkeypatch, tmp_path):
    """When retrieval returns a feedback_runbook chunk, the audit records it."""
    from agent import audit, rca_agent
    from agent.retriever import RetrievedChunk

    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)

    # Stub the retriever to return a pre-canned runbook chunk
    fake_chunk = RetrievedChunk(
        text="Precedent: verified",
        source="feedback_runbook",
        metadata={
            "source": "feedback_runbook",
            "trace_id": "prev-trace-999",
            "verdict": "spot_on",
            "reviewer": "ritesh",
        },
        score=0.85,
    )
    monkeypatch.setattr(rca_agent, "retrieve", lambda q, s, universe=None, **kw: [fake_chunk])

    class _FakeLLM:
        model = "phi3-mini"
        default_temperature = 0.0
        def chat(self, messages, **kw): return "root cause based on precedent"
        def chat_stream(self, messages, **kw): yield "x"

    agent = rca_agent.RCAAgent(llm=_FakeLLM())
    result = agent.answer("why did incident X happen")
    assert result.trace_id
    # Audit must contain a note mentioning the precedent
    content = list(tmp_path.glob("*.jsonl"))[0].read_text()
    data = json.loads(content.strip().splitlines()[-1])
    assert any("precedent used" in n for n in data.get("notes", []))
    assert any("prev-trace-999" in n for n in data.get("notes", []))


# ---------------------------------------------------------------------------
# UI prompts acknowledge the runbook tag
# ---------------------------------------------------------------------------
def test_system_prompts_reference_feedback_runbook():
    from agent import prompts

    for p in (prompts.SYSTEM_RCA, prompts.SYSTEM_HOWTO, prompts.SYSTEM_GENERAL):
        assert "feedback_runbook" in p, \
            "system prompt must instruct the model about the [feedback_runbook] tag"


# ---------------------------------------------------------------------------
# Review queue basic sanity
# ---------------------------------------------------------------------------
def test_review_queue_script_loads():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "review_queue", PROJECT_ROOT / "scripts" / "review_queue.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "interactive_review")
    assert hasattr(mod, "print_stats")
    assert hasattr(mod, "export_runbook")


def test_unreviewed_traces_excludes_already_reviewed(monkeypatch, tmp_path):
    from agent import audit, feedback

    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path / "audit")
    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path / "feedback")

    # Emit two audit traces
    e1 = audit.start("q1"); e1.set_routing("rca", ["vendor_docs"]); e1.set_llm("m", 0.1, "a1"); e1.write()
    e2 = audit.start("q2"); e2.set_routing("rca", ["vendor_docs"]); e2.set_llm("m", 0.1, "a2"); e2.write()

    # Only rate one
    feedback.record(e1.trace_id, feedback.SPOT_ON, "q1", "a1", reviewer="r")

    queue = feedback.unreviewed_traces_from_audit(days_back=1)
    queue_ids = {t["trace_id"] for t in queue}
    assert e1.trace_id not in queue_ids
    assert e2.trace_id in queue_ids
