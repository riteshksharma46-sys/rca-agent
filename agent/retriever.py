"""Per-source retrieval + cross-encoder reranking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from loguru import logger

from agent.config import load_config, retrieval_universe_filter
from vectorstore.embedder import rerank
from vectorstore.store import get_store


@dataclass
class RetrievedChunk:
    text: str
    source: str
    metadata: Dict[str, Any]
    score: float


def retrieve(
    query: str,
    sources: List[str],
    universe: Optional[str] = None,
    where_per_source: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[RetrievedChunk]:
    """
    Query each source collection independently, then rerank across all candidates.

    `universe`: the active universe (e.g. 'legacy', 'new'). Every retrieval
    is filtered to chunks tagged with that universe OR 'shared'. If None,
    no universe filter is applied (legacy behaviour — not recommended in prod).

    `where_per_source` is an optional dict like {"splunk_app": {"severity": "ERROR"}}
    merged on top of the universe filter.

    The feedback_runbook collection (human-reviewed RCAs) is *always* queried
    regardless of routing intent, and its chunks get an additive rerank boost.
    """
    cfg = load_config()["retriever"]
    per_source_k = cfg["top_k_per_source"]
    rerank_n = cfg["rerank_top_n"]
    max_chars = cfg["max_chunk_chars"]
    always_include = cfg.get("always_include", [])
    runbook_boost = float(cfg.get("runbook_rerank_boost", 0.25))
    runbook_max = int(cfg.get("runbook_max_chunks", 2))

    # Union the intent-chosen sources with the always-included ones.
    all_sources = list(dict.fromkeys(list(sources) + list(always_include)))

    # Build the universe filter once — applied to every collection.
    universe_filter = retrieval_universe_filter(universe) if universe else None

    candidates: List[tuple] = []
    for src in all_sources:
        try:
            store = get_store(src)
        except ValueError:
            logger.debug(f"collection '{src}' not declared; skipping")
            continue
        # Merge universe filter with any per-source filter
        extra = (where_per_source or {}).get(src)
        filt = universe_filter
        if extra:
            if filt:
                filt = {"$and": [filt, extra]}
            else:
                filt = extra
        hits = store.search(query, top_k=per_source_k, where=filt)
        for text, meta, dist in hits:
            # truncate early for rerank speed + safety
            t = text if len(text) <= max_chars else text[:max_chars] + " …[truncated]"
            candidates.append((t, {"source": src, "_retrieval_distance": float(dist), **meta}))

    if not candidates:
        logger.warning(f"No candidates for query '{query}' across {all_sources}")
        return []

    # Standard cross-encoder rerank
    reranked = rerank(query, candidates, top_n=rerank_n * 2)

    # Apply boost to runbook chunks (additive on the rerank score)
    boosted = [
        (t, m, (s + runbook_boost) if m.get("source") == "feedback_runbook" else s)
        for (t, m, s) in reranked
    ]
    # Re-sort after boost
    boosted.sort(key=lambda r: r[2], reverse=True)

    # Cap runbook chunks — they shouldn't dominate the 4K window
    out: List[tuple] = []
    runbook_used = 0
    for t, m, s in boosted:
        if m.get("source") == "feedback_runbook":
            if runbook_used >= runbook_max:
                continue
            runbook_used += 1
        out.append((t, m, s))
        if len(out) >= rerank_n:
            break

    return [
        RetrievedChunk(text=t, source=m["source"], metadata=m, score=s)
        for (t, m, s) in out
    ]
