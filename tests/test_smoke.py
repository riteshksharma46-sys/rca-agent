"""Smoke tests — no network, no LLM, just make sure modules import and the
core plumbing works with a fake store."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def test_config_loads():
    from agent.config import load_config

    cfg = load_config()
    assert cfg["llm"]["context_window"] > 0
    assert "source_code" in cfg["vector_store"]["collections"]


def test_router_rca_intent():
    from agent.router import route

    d = route("Why did the FIN_DAILY_BATCH job fail last night? RCA needed")
    assert d.intent == "rca"
    assert "splunk_app" in d.sources


def test_router_howto_intent():
    from agent.router import route

    d = route("how do I configure retries in the orders service?")
    assert d.intent in {"howto", "code_lookup", "default"}


def test_context_packer_budget_positive():
    from agent.context_packer import available_context_chars

    assert available_context_chars() > 1000


def test_llm_client_ping_skipped_if_no_server():
    """This test just confirms the module imports. It doesn't hit the server."""
    from agent.llm_client import LlamaClient  # noqa: F401
