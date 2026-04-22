"""Embedder (via llama-server HTTP) + BM25 reranker.

Embeddings come from a local llama-server instance running with `--embedding`,
typically on port 8081 with a GGUF embedding model (default:
nomic-embed-text-v1.5). Nothing in Python land downloads a model or imports
HuggingFace — the GGUF lives on disk, we just HTTP to llama-server.

Reranking uses BM25 (via `rank_bm25`) over the top-K vector candidates.
Pure keyword-overlap scoring; no cross-encoder, no external model.

Why the split-brain (vectors + BM25)?
  - Vector similarity via nomic catches *semantic* matches (e.g. "crashed"
    finds "failed").
  - BM25 rerank boosts *exact-keyword* matches — job names, error codes,
    hostnames — which is dominant in log/code retrieval.
  - Together you get better retrieval than either alone.

All tunables live in config.yaml: embedder, reranker, retriever blocks.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import List, Sequence, Tuple

import requests
from loguru import logger

from agent.config import env, load_config


# --------------------------------------------------------------------------
# Tokeniser — used by BM25 and (eventually) by any diagnostics that want
# to inspect how a query would match against a chunk.
# --------------------------------------------------------------------------
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def _tokenize(text: str) -> List[str]:
    """Lowercase alphanumeric + underscore tokens.

    Keeps identifiers intact (e.g. `FIN_DAILY_BATCH` stays as one token),
    which matters enormously for retrieval over code and log lines where
    these identifiers are the whole point.
    """
    return [t.lower() for t in _TOKEN_RE.findall(text or "")]


# --------------------------------------------------------------------------
# Embedder — HTTP client for llama-server /v1/embeddings
# --------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _cfg() -> dict:
    raw = load_config().get("embedder", {}) or {}
    return {
        "endpoint": env(
            "EMBEDDER_BASE_URL",
            raw.get("endpoint", "http://127.0.0.1:8081"),
        ).rstrip("/"),
        "model": raw.get("model_name", "nomic-embed-text-v1.5"),
        "dims": int(raw.get("dims", 768)),
        "batch_size": int(raw.get("batch_size", 32)),
        "timeout_sec": int(raw.get("timeout_sec", 120)),
        "query_prefix": raw.get("query_prefix", "search_query: "),
        "document_prefix": raw.get("document_prefix", "search_document: "),
    }


def _post_embeddings(inputs: List[str]) -> List[List[float]]:
    cfg = _cfg()
    r = requests.post(
        f"{cfg['endpoint']}/v1/embeddings",
        json={"input": inputs, "model": cfg["model"]},
        timeout=cfg["timeout_sec"],
    )
    r.raise_for_status()
    data = r.json().get("data", [])
    return [item["embedding"] for item in data]


def embed_texts(texts: Sequence[str]) -> List[List[float]]:
    """Embed documents. Applies the nomic `search_document:` prefix.

    Batches respectfully in case the server caps input array size.
    """
    if not texts:
        return []
    cfg = _cfg()
    prefixed = [cfg["document_prefix"] + (t or "") for t in texts]
    bs = cfg["batch_size"]
    out: List[List[float]] = []
    for i in range(0, len(prefixed), bs):
        out.extend(_post_embeddings(prefixed[i : i + bs]))
    return out


def embed_query(text: str) -> List[float]:
    """Embed a query. Applies the nomic `search_query:` prefix."""
    cfg = _cfg()
    prefixed = cfg["query_prefix"] + (text or "")
    return _post_embeddings([prefixed])[0]


def get_embedder() -> bool:
    """Liveness probe — is the embedder endpoint reachable?

    Used by `setup.sh` / `scripts/doctor.py` to sanity-check that a second
    llama-server with --embedding is actually running. Returns True/False
    rather than raising so callers can report it cleanly.
    """
    cfg = _cfg()
    try:
        r = requests.get(f"{cfg['endpoint']}/v1/models", timeout=5)
        if r.status_code == 200:
            logger.info(f"embedder reachable at {cfg['endpoint']}")
            return True
        logger.warning(f"embedder HTTP {r.status_code} at {cfg['endpoint']}")
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"embedder unreachable at {cfg['endpoint']}: {exc}")
        return False


# --------------------------------------------------------------------------
# Reranker — BM25 over the vector-retrieved candidates
# --------------------------------------------------------------------------
def get_reranker() -> bool:
    """BM25 is stateless — nothing to warm. Kept for API compatibility with
    `scripts/doctor.py` and any caller that checks reranker availability."""
    try:
        import rank_bm25  # noqa: F401
        return True
    except ImportError:
        return False


def rerank(
    query: str,
    candidates: Sequence[Tuple[str, dict]],
    top_n: int,
) -> List[Tuple[str, dict, float]]:
    """BM25 rerank over (text, metadata) candidates from the vector stage.

    Builds a fresh BM25 index over just the candidate set — at the typical
    rerank-input size of ~15 candidates, construction + scoring is
    sub-millisecond.

    Returns top_n as (text, metadata, score) sorted by BM25 score descending.
    Falls back to input order if rank_bm25 is missing (shouldn't happen in
    production, but keeps tests + offline environments usable).
    """
    if not candidates:
        return []

    try:
        from rank_bm25 import BM25Okapi
    except ImportError:
        logger.warning("rank_bm25 not installed — skipping rerank")
        return [(t, m, 0.0) for t, m in candidates[:top_n]]

    texts = [t for t, _ in candidates]
    tokenised_corpus = [_tokenize(t) for t in texts]
    q_tokens = _tokenize(query)
    if not q_tokens or all(not toks for toks in tokenised_corpus):
        return [(t, m, 0.0) for t, m in candidates[:top_n]]

    bm25 = BM25Okapi(tokenised_corpus)
    raw_scores = bm25.get_scores(q_tokens)
    # rank_bm25 returns numpy array; coerce to plain floats for portability
    scores = list(raw_scores) if not hasattr(raw_scores, "tolist") else raw_scores.tolist()

    indexed = sorted(enumerate(scores), key=lambda x: x[1], reverse=True)
    out: List[Tuple[str, dict, float]] = []
    for idx, score in indexed[:top_n]:
        text, meta = candidates[idx]
        out.append((text, meta, float(score)))
    return out
