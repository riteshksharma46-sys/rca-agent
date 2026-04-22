"""
Fits retrieved chunks into a limited context window.

Phi-3 Q4_0 has a 4K window. After the system prompt, instructions, question,
and answer headroom, we get ~2800 tokens for retrieved context. We approximate
tokens as chars/4 (close enough for English; conservative).

Strategies:
  - For logs: keep first + last N chars if too long (middle is usually noise).
  - For code: keep function signature + docstring + body head.
  - For docs: simple truncation with "… [truncated]".
"""

from __future__ import annotations

import re
from typing import List

from agent.config import load_config
from agent.retriever import RetrievedChunk

CHARS_PER_TOKEN = 4


def available_context_chars() -> int:
    cfg = load_config()["llm"]
    ctx = cfg["context_window"]
    reserved = cfg["reserved_tokens"] + cfg["max_new_tokens"]
    return max(0, (ctx - reserved) * CHARS_PER_TOKEN)


def _trim_log(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    head = budget // 2
    tail = budget - head - 20
    return text[:head] + "\n… [middle truncated] …\n" + text[-tail:]


def _trim_code(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    # Keep leading comment + signature + first 60% of body
    head = int(budget * 0.9)
    return text[:head] + "\n# … [body truncated] …"


def _trim_doc(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    return text[:budget] + " … [truncated]"


def pack(chunks: List[RetrievedChunk]) -> List[dict]:
    """
    Return list of {text, source, metadata} dicts that fit within the budget.

    Allocates budget proportional to each chunk's score (rerank score),
    with a floor per chunk so low-ranked chunks aren't starved to uselessness.
    """
    if not chunks:
        return []

    total_budget = available_context_chars()
    n = len(chunks)
    floor = max(200, total_budget // (n * 3))
    floor_total = floor * n
    flex_budget = max(0, total_budget - floor_total)

    # Normalise scores to non-negative weights
    scores = [max(c.score, 0.0) + 1e-6 for c in chunks]
    s_sum = sum(scores)
    weights = [s / s_sum for s in scores]

    packed: List[dict] = []
    for chunk, w in zip(chunks, weights):
        budget = floor + int(flex_budget * w)
        src = chunk.source
        text = chunk.text
        if src in {"splunk_app", "splunk_perf", "controlm_logs"}:
            trimmed = _trim_log(text, budget)
        elif src == "source_code":
            trimmed = _trim_code(text, budget)
        else:
            trimmed = _trim_doc(text, budget)
        packed.append(
            {"text": trimmed, "source": chunk.source, "metadata": chunk.metadata}
        )
    return packed


def packed_char_count(packed: List[dict]) -> int:
    return sum(len(p["text"]) for p in packed)
