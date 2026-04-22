"""Universe scoping — the 'two universes' requirement.

Verifies:
  * config declares ≥2 universes with required sub-keys
  * retrieval filter includes selected + 'shared'
  * ingesters accept a universe arg and tag emitted chunks
  * feedback records carry universe, runbook chunks carry universe
  * agent.answer(universe=…) propagates into audit + result
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def test_config_declares_two_universes():
    from agent.config import list_universes

    u = list_universes()
    assert len(u) >= 2, f"need ≥2 universes, got {u}"
    assert "legacy" in u and "new" in u


def test_each_universe_has_required_keys():
    from agent.config import get_universe_config, list_universes

    for u in list_universes():
        cfg = get_universe_config(u)
        assert "label" in cfg, f"{u} missing label"
        assert "source_code" in cfg and "repos" in cfg["source_code"]
        assert "splunk" in cfg and "app_indexes" in cfg["splunk"]
        assert "controlm" in cfg and "log_path" in cfg["controlm"]


def test_default_universe_is_declared():
    from agent.config import default_universe, list_universes

    assert default_universe() in list_universes()


# ---------------------------------------------------------------------------
# Retrieval filter — selected + shared
# ---------------------------------------------------------------------------
def test_retrieval_filter_includes_shared():
    from agent.config import retrieval_universe_filter

    f = retrieval_universe_filter("legacy")
    assert f == {"universe": {"$in": ["legacy", "shared"]}}

    f2 = retrieval_universe_filter("new")
    assert f2 == {"universe": {"$in": ["new", "shared"]}}


def test_retriever_applies_universe_filter_to_every_source(monkeypatch):
    """When universe='legacy', every Chroma call is asked for legacy+shared."""
    from agent import retriever

    calls = []

    class _FakeStore:
        def __init__(self, name): self.name = name
        def search(self, query, top_k=5, where=None):
            calls.append({"collection": self.name, "where": where})
            return []

    monkeypatch.setattr(retriever, "get_store", lambda n: _FakeStore(n))
    monkeypatch.setattr(retriever, "rerank", lambda q, c, top_n: [])

    retriever.retrieve(
        "why did job fail",
        sources=["source_code", "splunk_app"],
        universe="legacy",
    )
    # Each store call must carry the universe filter
    assert calls, "expected at least one store.search() call"
    for c in calls:
        assert c["where"]["universe"] == {"$in": ["legacy", "shared"]}


# ---------------------------------------------------------------------------
# Ingesters tag chunks with universe
# ---------------------------------------------------------------------------
def test_ingester_base_tags_untagged_chunks():
    from ingestion.base import Ingester
    from vectorstore.store import Chunk

    class Dummy(Ingester):
        collection_name = "feedback_runbook"  # any declared collection
        def yield_chunks(self):
            yield Chunk(id="x", text="t", metadata={})  # no universe!

    ing = Dummy(universe="legacy")
    # We don't call run() (requires chroma). Just exercise _ensure_universe_tag.
    c = Chunk(id="x", text="t", metadata={})
    tagged = ing._ensure_universe_tag(c)
    assert tagged.metadata["universe"] == "legacy"


def test_ingester_preserves_explicit_universe():
    from ingestion.base import Ingester
    from vectorstore.store import Chunk

    class Dummy(Ingester):
        collection_name = "feedback_runbook"
        def yield_chunks(self): return iter(())

    ing = Dummy(universe="legacy")
    pre_tagged = Chunk(id="x", text="t", metadata={"universe": "new"})
    tagged = ing._ensure_universe_tag(pre_tagged)
    assert tagged.metadata["universe"] == "new"  # explicit wins


def test_source_code_ingester_accepts_universe():
    from ingestion.source_code import SourceCodeIngester

    ing = SourceCodeIngester(universe="legacy")
    assert ing.universe == "legacy"
    # Per-universe repo list must be loaded
    assert ing.cfg["repos"], "source_code.repos empty for legacy universe"


# ---------------------------------------------------------------------------
# Feedback + runbook carry universe
# ---------------------------------------------------------------------------
def test_feedback_record_stores_universe(monkeypatch, tmp_path):
    from agent import feedback

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    monkeypatch.setenv("FEEDBACK_AUTO_INGEST", "false")

    feedback.record("T1", feedback.SPOT_ON, "q1", "a1", universe="legacy")
    feedback.record("T2", feedback.SPOT_ON, "q2", "a2", universe="new")

    entries = {fb.trace_id: fb for fb in feedback.iter_all()}
    assert entries["T1"].universe == "legacy"
    assert entries["T2"].universe == "new"


def test_runbook_ingester_emits_per_entry_universe(monkeypatch, tmp_path):
    from agent import feedback
    from ingestion.feedback_runbook import FeedbackRunbookIngester

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    monkeypatch.setenv("FEEDBACK_AUTO_INGEST", "false")

    feedback.record("L1", feedback.SPOT_ON, "legacy q", "legacy a", universe="legacy")
    feedback.record("N1", feedback.SPOT_ON, "new q",    "new a",    universe="new")

    chunks = list(FeedbackRunbookIngester().yield_chunks())
    by_trace = {c.metadata["trace_id"]: c for c in chunks}
    assert by_trace["L1"].metadata["universe"] == "legacy"
    assert by_trace["N1"].metadata["universe"] == "new"


# ---------------------------------------------------------------------------
# Agent propagates universe into audit + result
# ---------------------------------------------------------------------------
def test_agent_answer_tags_audit_and_result(monkeypatch, tmp_path):
    from agent import audit, rca_agent
    from agent.retriever import RetrievedChunk

    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)
    captured = {}

    def _fake_retrieve(query, sources, universe=None, **kw):
        captured["universe"] = universe
        return []

    monkeypatch.setattr(rca_agent, "retrieve", _fake_retrieve)

    class _FakeLLM:
        model = "phi3-mini"
        def chat(self, m, **kw): return "answer"
        def chat_stream(self, m, **kw): yield "x"

    result = rca_agent.RCAAgent(llm=_FakeLLM()).answer("why fail", universe="legacy")
    assert captured["universe"] == "legacy"
    assert result.universe == "legacy"

    # Audit JSONL includes the universe field
    content = list(tmp_path.glob("*.jsonl"))[0].read_text()
    import json as _json
    data = _json.loads(content.strip().splitlines()[-1])
    assert data["universe"] == "legacy"


def test_agent_default_universe_when_not_given(monkeypatch, tmp_path):
    from agent import audit, rca_agent
    from agent.config import default_universe

    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(rca_agent, "retrieve", lambda *a, **kw: [])

    class _FakeLLM:
        model = "phi3-mini"
        def chat(self, m, **kw): return "answer"
        def chat_stream(self, m, **kw): yield "x"

    result = rca_agent.RCAAgent(llm=_FakeLLM()).answer("x")
    assert result.universe == default_universe()


# ---------------------------------------------------------------------------
# run_all.py exposes per-universe vs shared correctly
# ---------------------------------------------------------------------------
def test_run_all_splits_per_universe_vs_shared():
    from ingestion.run_all import PER_UNIVERSE, SHARED

    assert "source_code" in PER_UNIVERSE
    assert "splunk_app" in PER_UNIVERSE
    assert "splunk_perf" in PER_UNIVERSE
    assert "controlm_logs" in PER_UNIVERSE
    assert "controlm_defs" in PER_UNIVERSE
    assert "vendor_docs" in SHARED
    assert "feedback_runbook" in SHARED


# ---------------------------------------------------------------------------
# Scripts
# ---------------------------------------------------------------------------
def test_refresh_sh_exists_and_executable():
    p = PROJECT_ROOT / "scripts" / "refresh.sh"
    assert p.exists()
    assert p.stat().st_mode & 0o111


def test_cron_file_has_universe_entries():
    text = (PROJECT_ROOT / "scripts" / "schedule.cron").read_text()
    for u in ("legacy", "new"):
        assert f" {u} " in text, f"cron missing '{u}' entries"
    assert "shared" in text


def test_webhook_receiver_imports():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "webhook_receiver", PROJECT_ROOT / "scripts" / "webhook_receiver.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "repo_to_universe")
    # a repo that exists in legacy config maps to "legacy"
    u = mod.repo_to_universe("orders-legacy")
    assert u == "legacy"
    assert mod.repo_to_universe("does-not-exist") is None


# ---------------------------------------------------------------------------
# Feedback auto-ingest flag honored
# ---------------------------------------------------------------------------
def test_feedback_auto_ingest_disable(monkeypatch, tmp_path):
    """With FEEDBACK_AUTO_INGEST=false, recording a verdict must NOT spawn
    a subprocess."""
    from agent import feedback

    monkeypatch.setattr(feedback, "FEEDBACK_DIR", tmp_path)
    monkeypatch.setenv("FEEDBACK_AUTO_INGEST", "false")

    import subprocess
    called = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: called.append(a) or None)

    feedback.record("t1", feedback.SPOT_ON, "q", "a", universe="legacy")
    assert not called, "Popen must not be called when FEEDBACK_AUTO_INGEST=false"
