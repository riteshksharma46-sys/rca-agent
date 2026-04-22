"""Pytest fixtures + dependency stubs.

If pytest is unavailable we fall back to scripts/run_tests_offline.py, which
uses the same stubs below. Either path produces identical results.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _install_stub_loguru():
    if "loguru" in sys.modules:
        return
    mod = types.ModuleType("loguru")

    class _Logger:
        def _noop(self, *a, **kw): return None
        info = warning = error = debug = exception = success = critical = trace = _noop
    mod.logger = _Logger()
    sys.modules["loguru"] = mod


def _install_stub_tenacity():
    if "tenacity" in sys.modules:
        return
    mod = types.ModuleType("tenacity")

    def retry(*dargs, **dkwargs):
        def deco(fn):
            return fn
        # Support both @retry and @retry(stop=...) call styles
        if dargs and callable(dargs[0]) and not dkwargs:
            return dargs[0]
        return deco

    def stop_after_attempt(n): return n
    def wait_exponential(**kw): return kw
    def wait_fixed(n): return n
    mod.retry = retry
    mod.stop_after_attempt = stop_after_attempt
    mod.wait_exponential = wait_exponential
    mod.wait_fixed = wait_fixed
    sys.modules["tenacity"] = mod


def _install_stub_mcp():
    """Enough of mcp.server.fastmcp to let the servers import."""
    if "mcp" in sys.modules:
        return
    mcp = types.ModuleType("mcp")
    server = types.ModuleType("mcp.server")
    fastmcp = types.ModuleType("mcp.server.fastmcp")

    class _FastMCP:
        def __init__(self, name): self.name = name
        def tool(self, *a, **k):
            def deco(fn): return fn
            return deco
        def run(self, *a, **k): return None

    fastmcp.FastMCP = _FastMCP
    mcp.server = server
    server.fastmcp = fastmcp
    sys.modules["mcp"] = mcp
    sys.modules["mcp.server"] = server
    sys.modules["mcp.server.fastmcp"] = fastmcp


def _install_stub_chromadb():
    if "chromadb" in sys.modules:
        return
    mod = types.ModuleType("chromadb")
    config = types.ModuleType("chromadb.config")

    class Settings:
        def __init__(self, *a, **kw): pass

    class _Coll:
        def __init__(self): self._n = 0
        def count(self): return self._n
        def upsert(self, **kw): self._n += len(kw.get("ids", []))
        def query(self, **kw): return {"documents": [[]], "metadatas": [[]], "distances": [[]]}

    class _Client:
        def __init__(self, *a, **kw): self._colls = {}
        def get_or_create_collection(self, name, metadata=None):
            return self._colls.setdefault(name, _Coll())
        def delete_collection(self, name): self._colls.pop(name, None)

    def PersistentClient(**kw): return _Client()

    mod.PersistentClient = PersistentClient
    config.Settings = Settings
    mod.config = config
    sys.modules["chromadb"] = mod
    sys.modules["chromadb.config"] = config


def _install_stub_rank_bm25():
    """Enough of rank_bm25 to let embedder.rerank() work in tests without
    the real package installed."""
    if "rank_bm25" in sys.modules:
        return
    mod = types.ModuleType("rank_bm25")

    class BM25Okapi:
        def __init__(self, tokenised_corpus):
            self.corpus = tokenised_corpus

        def get_scores(self, query_tokens):
            # Deterministic mock score: count of overlapping tokens per doc.
            q = set(query_tokens)
            return [float(sum(1 for t in doc if t in q)) for doc in self.corpus]

    mod.BM25Okapi = BM25Okapi
    sys.modules["rank_bm25"] = mod


# Always install stubs for missing optional packages
_install_stub_loguru()
_install_stub_tenacity()
_install_stub_mcp()
_install_stub_chromadb()
_install_stub_rank_bm25()

# Provide ServiceNow URL so import of servicenow_server doesn't raise
os.environ.setdefault("SERVICENOW_INSTANCE_URL", "https://test.example.com")
