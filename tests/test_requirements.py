"""Requirement-coverage tests — verify the project delivers what was asked.

Requirements stated in chat:
 R1. Local RAG agent over Phi-3 mini 4K, accessible on 127.0.0.1.
 R2. Ingests five source types:
       - source code
       - Splunk logs (application)
       - Splunk logs (server performance)
       - Control-M logs
       - Control-M definitions
       - Vendor documentation
 R3. User interface where queries go in and answers come out.
 R4. Custom MCP servers tailored for small models (not a mega-MCP).
 R5. MCP auth handles cookie persistence + optional Playwright SSO fallback
     (the "sign-on hacks").
 R6. Agent can post RCA back to a ServiceNow ticket as a work note.
 R7. Audit trail exists for every response (offline, LangSmith-style).
 R8. Setup is easy (one-command bootstrap).

These tests use no network and no LLM. They verify that the *structure*
asked for is in place.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# R1. LLM client exists and targets a local HTTP endpoint
# ---------------------------------------------------------------------------
def test_r1_llm_client_points_to_localhost():
    from agent.llm_client import LlamaClient

    c = LlamaClient()
    assert c.base_url.startswith("http://127.0.0.1") or c.base_url.startswith("http://localhost"), \
        f"LLM client must target localhost, got {c.base_url}"
    assert c.context_window > 0


# ---------------------------------------------------------------------------
# R2. All five ingesters exist and are registered
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "module_name,expected_collection",
    [
        ("ingestion.source_code", "source_code"),
        ("ingestion.splunk_logs", "splunk_app"),       # SplunkAppIngester
        ("ingestion.controlm_logs", "controlm_logs"),
        ("ingestion.controlm_defs", "controlm_defs"),
        ("ingestion.vendor_docs", "vendor_docs"),
    ],
)
def test_r2_ingesters_declare_expected_collection(module_name, expected_collection):
    mod = importlib.import_module(module_name)
    # Find a class on the module whose collection_name matches
    found = [
        cls for name, cls in mod.__dict__.items()
        if hasattr(cls, "collection_name") and getattr(cls, "collection_name", None) == expected_collection
    ]
    assert found, f"{module_name} should define an ingester for collection '{expected_collection}'"


def test_r2_run_all_lists_all_ingesters():
    from ingestion.run_all import INGESTERS

    required = {"source_code", "splunk_app", "splunk_perf", "controlm_logs",
                "controlm_defs", "vendor_docs"}
    assert required.issubset(INGESTERS.keys()), \
        f"run_all.INGESTERS missing: {required - set(INGESTERS.keys())}"


def test_r2_splunk_perf_ingester_also_exists():
    from ingestion.splunk_logs import SplunkPerfIngester

    assert SplunkPerfIngester.collection_name == "splunk_perf"


# ---------------------------------------------------------------------------
# R3. UI entry point exists and uses the agent
# ---------------------------------------------------------------------------
def test_r3_streamlit_app_exists():
    app = PROJECT_ROOT / "app.py"
    assert app.exists(), "app.py (Streamlit UI) must exist at project root"
    text = app.read_text()
    assert "streamlit" in text.lower()
    assert "RCAAgent" in text, "UI must use the RCAAgent"
    assert "chat_input" in text, "UI must have a chat input"


# ---------------------------------------------------------------------------
# R4. Custom MCP servers — small-model-tailored
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "server_file",
    [
        "mcp_servers/bitbucket_server.py",
        "mcp_servers/splunk_server.py",
        "mcp_servers/servicenow_server.py",
        "mcp_servers/jira_server.py",
        "mcp_servers/confluence_server.py",
        "mcp_servers/jenkins_server.py",
    ],
)
def test_r4_all_six_mcp_servers_present(server_file):
    assert (PROJECT_ROOT / server_file).exists(), f"Missing MCP server: {server_file}"


def test_r4_design_doc_exists():
    d = PROJECT_ROOT / "mcp_servers" / "DESIGN.md"
    assert d.exists()
    text = d.read_text()
    # Confirm the small-model principles are documented
    for marker in ("curated", "No query languages exposed", "small models", "envelope"):
        assert marker.lower() in text.lower(), f"DESIGN.md missing marker: {marker}"


def test_r4_no_raw_query_languages_exposed():
    """Small-model principle: the servers should not expose raw SPL / JQL / sysparm_query."""
    forbidden = {
        "mcp_servers/splunk_server.py": ["def splunk_search("],
        "mcp_servers/jira_server.py": ["def jira_search("],
        "mcp_servers/servicenow_server.py": ["def snow_search_table("],
    }
    for path, needles in forbidden.items():
        src = (PROJECT_ROOT / path).read_text()
        for needle in needles:
            assert needle not in src, (
                f"{path} still exposes raw query escape hatch '{needle.strip()}' — "
                f"small models can't construct these reliably"
            )


def test_r4_servers_import_cleanly():
    """All six server modules must import without network."""
    for name in ("bitbucket_server", "splunk_server", "servicenow_server",
                 "jira_server", "confluence_server", "jenkins_server"):
        # ServiceNow raises at import if SERVICENOW_INSTANCE_URL not set.
        # We monkey-patch the env to avoid that in CI.
        import os
        os.environ.setdefault("SERVICENOW_INSTANCE_URL", "https://test.example.com")
        importlib.import_module(f"mcp_servers.{name}")


# ---------------------------------------------------------------------------
# R5. Auth handling — token → cookies → Playwright
# ---------------------------------------------------------------------------
def test_r5_auth_module_exists():
    from mcp_servers import _auth

    # 3-stage hierarchy must be present
    assert hasattr(_auth, "AuthSession")
    assert hasattr(_auth, "CookieBundle")
    assert hasattr(_auth, "playwright_microsoft_sso")
    assert hasattr(_auth, "build_splunk_auth")
    assert hasattr(_auth, "build_servicenow_auth")


def test_r5_cookie_bundle_roundtrip(tmp_path, monkeypatch):
    import importlib as _imp
    from mcp_servers import _auth as auth_mod

    monkeypatch.setattr(auth_mod, "COOKIE_DIR", tmp_path)

    auth_mod.save_cookies("test-backend", {"session": "abc"}, extras={"csrf": "xyz"})
    loaded = auth_mod.load_cookies("test-backend")
    assert loaded is not None
    assert loaded.cookies == {"session": "abc"}
    assert loaded.extras == {"csrf": "xyz"}
    assert loaded.age_seconds < 5


def test_r5_auth_session_picks_token_first(monkeypatch):
    from mcp_servers._auth import AuthSession

    a = AuthSession(backend="test", token="abc123")
    assert a.session.headers["Authorization"] == "Bearer abc123"


def test_r5_auth_session_basic_auth_when_no_token():
    from mcp_servers._auth import AuthSession

    a = AuthSession(backend="test", basic_auth=("u", "p"))
    assert a.session.auth == ("u", "p")
    assert "Authorization" not in a.session.headers


def test_r5_auth_fallback_is_opt_in(monkeypatch, tmp_path):
    """Stage-3 Playwright must NOT activate unless the env flag is true."""
    from mcp_servers import _auth
    monkeypatch.setattr(_auth, "COOKIE_DIR", tmp_path)

    called = []
    def fake_login():
        called.append(True)
        return ({"session": "x"}, {})

    monkeypatch.delenv("FOO_USE_SSO_FALLBACK", raising=False)
    # No token, no basic auth, no cookies, fallback flag OFF ⇒ must raise
    with pytest.raises(RuntimeError, match="No viable auth path"):
        _auth.AuthSession(
            backend="foo",
            playwright_login_fn=fake_login,
            playwright_enabled_env="FOO_USE_SSO_FALLBACK",
        )
    assert not called


def test_r5_auth_fallback_used_when_enabled(monkeypatch, tmp_path):
    from mcp_servers import _auth
    monkeypatch.setattr(_auth, "COOKIE_DIR", tmp_path)
    monkeypatch.setenv("FOO_USE_SSO_FALLBACK", "true")

    def fake_login():
        return ({"session": "pw-cookie"}, {"g_ck": "csrftoken"})

    a = _auth.AuthSession(
        backend="foo",
        playwright_login_fn=fake_login,
        playwright_enabled_env="FOO_USE_SSO_FALLBACK",
    )
    assert a.extra("g_ck") == "csrftoken"
    # Must have been persisted
    assert _auth.load_cookies("foo") is not None


# ---------------------------------------------------------------------------
# R6. RCA posting to ServiceNow
# ---------------------------------------------------------------------------
def test_r6_rca_publisher_exists():
    from agent.rca_publisher import (
        extract_incident_number,
        format_rca_as_work_note,
        publish_rca_to_incident,
    )
    assert callable(publish_rca_to_incident)


def test_r6_extracts_inc_number_from_query():
    from agent.rca_publisher import extract_incident_number

    assert extract_incident_number("why did INC0012345 fail") == "INC0012345"
    assert extract_incident_number("no ticket here") is None
    assert extract_incident_number("check inc0099999 please") == "INC0099999"


def test_r6_servicenow_mcp_has_post_rca_tool():
    src = (PROJECT_ROOT / "mcp_servers" / "servicenow_server.py").read_text()
    assert "def sn_post_rca(" in src
    # And no other write ops
    assert "def sn_create_incident(" not in src
    assert "def sn_update_incident(" not in src


def test_r6_work_note_payload_contains_sources():
    from agent.rca_agent import AgentResult
    from agent.rca_publisher import format_rca_as_work_note
    from agent.retriever import RetrievedChunk

    result = AgentResult(
        answer="The root cause was disk fill on fin-db-01.",
        intent="rca",
        sources_used=["controlm_logs", "splunk_app"],
        chunks=[
            RetrievedChunk(
                text="job=FIN_DAILY_BATCH exit=8",
                source="controlm_logs",
                metadata={"job_name": "FIN_DAILY_BATCH", "timestamp": "2026-04-18T02:14:00"},
                score=0.9,
            ),
        ],
    )
    body = format_rca_as_work_note("why failed INC0012345", result)
    assert "Automated RCA" in body
    assert "FIN_DAILY_BATCH" in body
    assert "controlm_logs" in body
    assert "automated draft" in body.lower()


# ---------------------------------------------------------------------------
# R7. Audit trail
# ---------------------------------------------------------------------------
def test_r7_audit_module_exists():
    from agent import audit

    assert hasattr(audit, "start")
    assert hasattr(audit, "AuditEntry")
    assert hasattr(audit, "iter_entries")


def test_r7_audit_entry_roundtrip(tmp_path, monkeypatch):
    from agent import audit

    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)
    e = audit.start("why did it fail")
    e.set_routing("rca", ["controlm_logs", "splunk_app"])
    e.add_chunk("controlm_logs", 0.85, "exit=8 ...", {"job_name": "X"})
    e.set_context(1200, 3)
    e.set_prompt(400, 1800)
    e.set_llm("phi3-mini", 2.1, "root cause = disk full")
    e.note("two-stage summarisation")
    path = e.write()
    assert path.exists()
    entries = list(audit.iter_entries(days_back=1))
    assert any(x.get("query") == "why did it fail" for x in entries)
    sample = next(iter(entries))
    assert sample["routing"]["intent"] == "rca"
    assert sample["llm"]["model"] == "phi3-mini"
    assert sample["retrieval"][0]["source"] == "controlm_logs"


def test_r7_audit_can_be_disabled(monkeypatch, tmp_path):
    from agent import audit

    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)
    monkeypatch.setenv("AUDIT_DISABLED", "true")
    e = audit.start("x")
    e.write()  # must not create a file
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# R8. Ease of setup
# ---------------------------------------------------------------------------
def test_r8_bootstrap_script_exists_and_is_executable():
    p = PROJECT_ROOT / "setup.sh"
    assert p.exists()
    assert (p.stat().st_mode & 0o111), "setup.sh must be executable"


def test_r8_doctor_script_exists():
    p = PROJECT_ROOT / "scripts" / "doctor.py"
    assert p.exists()


def test_r8_env_example_covers_all_backends():
    text = (PROJECT_ROOT / ".env.example").read_text()
    for v in (
        "LLAMA_BASE_URL",
        "BITBUCKET_BASE_URL",
        "SPLUNK_HOST",
        "SERVICENOW_INSTANCE_URL",
        "JIRA_BASE_URL",
        "CONFLUENCE_BASE_URL",
        "JENKINS_BASE_URL",
        "SPLUNK_USE_SSO_FALLBACK",
        "SERVICENOW_USE_SSO_FALLBACK",
    ):
        assert v in text, f".env.example missing {v}"


def test_r8_secrets_are_gitignored():
    text = (PROJECT_ROOT / ".gitignore").read_text()
    for pat in (".env", "data/", "logs/"):
        assert pat in text, f".gitignore missing {pat}"


# ---------------------------------------------------------------------------
# Context window awareness (cross-cutting)
# ---------------------------------------------------------------------------
def test_context_packer_fits_phi3_budget():
    from agent.context_packer import available_context_chars

    # Phi-3 4K window − system + answer + headroom ⇒ we want ~2800 chars
    chars = available_context_chars()
    assert 1500 <= chars <= 15_000, f"unexpected context budget: {chars}"


def test_bitbucket_outputs_are_truncated():
    src = (PROJECT_ROOT / "mcp_servers" / "bitbucket_server.py").read_text()
    assert "MAX_DIFF_CHARS" in src
    assert "MAX_FILE_CHARS" in src
    assert "truncate_text(" in src
