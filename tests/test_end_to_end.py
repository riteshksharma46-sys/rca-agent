"""End-to-end smoke — query through the agent with mocked LLM + empty store.

Verifies the full path: router → retrieve → (empty) → audit → response.
We inject a fake LlamaClient so there's no network dependency.
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


class _FakeLLM:
    model = "phi3-mini"
    context_window = 4096
    default_max_new_tokens = 600
    default_temperature = 0.0

    def __init__(self):
        self.calls = []

    def chat(self, messages, max_tokens=None, temperature=None, stop=None):
        self.calls.append({"messages": messages})
        return "(mock) root cause: placeholder"

    def chat_stream(self, messages, max_tokens=None, temperature=None):
        self.calls.append({"messages": messages, "stream": True})
        yield "(mock) "
        yield "stream "
        yield "response"


def test_empty_store_returns_clear_message(monkeypatch, tmp_path):
    """With no ingested data, the agent should say so clearly AND still audit."""
    from agent import audit, rca_agent

    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)

    agent = rca_agent.RCAAgent(llm=_FakeLLM())
    result = agent.answer("why did the FIN_DAILY_BATCH incident happen last night")
    assert "don't have enough" in result.answer.lower() or "not enough" in result.answer.lower() \
        or "empty" in result.answer.lower() \
        or "not" in result.answer.lower()
    assert result.intent == "rca"
    assert result.trace_id
    # Audit written
    files = list(tmp_path.glob("*.jsonl"))
    assert files, "audit file must be written"
    contents = files[0].read_text()
    assert result.trace_id in contents
    assert "rca" in contents


def test_router_intents_cover_stated_use_cases():
    """Per requirements: RCA, support/how-to, incidents, app behaviour, code."""
    from agent.router import route

    cases = {
        "Why did the FIN_DAILY_BATCH job fail last night? RCA please": "rca",
        "how do I configure retry behaviour in the orders service": "howto",
        "which batch jobs run after EOD_CLOSE in Control-M": "job_status",
        "where is the retry_with_backoff function implemented": "code_lookup",
    }
    for query, expected in cases.items():
        d = route(query)
        assert d.intent == expected, f"'{query}' got {d.intent}, expected {expected}"


def test_audit_scrubs_secrets(monkeypatch, tmp_path):
    """Audit should redact tokens, passwords, card-shaped numbers."""
    from agent import audit

    # Force reload of scrubbers for this test
    monkeypatch.setattr(audit, "_SCRUBBERS", None)
    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)

    e = audit.start("token: abc123xyz and password=secretpw and 4111111111111111")
    e.set_routing("default", ["vendor_docs"])
    e.set_llm("phi3-mini", 0.1, "Bearer abcde very-secret")
    e.write()
    text = list(tmp_path.glob("*.jsonl"))[0].read_text()
    assert "abc123xyz" not in text
    assert "secretpw" not in text
    assert "4111111111111111" not in text
    assert "abcde very-secret" not in text
    assert "[REDACTED]" in text


def test_view_audit_script_loads():
    """The script must at least import cleanly (covers agent.audit wiring)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "view_audit", PROJECT_ROOT / "scripts" / "view_audit.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "render")
    assert hasattr(mod, "main")
