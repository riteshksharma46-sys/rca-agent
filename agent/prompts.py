"""Prompt templates. Tune these freely for your org's conventions."""

from __future__ import annotations

from typing import List


SYSTEM_RCA = """\
You are an experienced Site Reliability Engineer and support engineer.
You answer STRICTLY based on the context provided below. If the context is
insufficient, say so clearly — do NOT invent facts, log lines, job names,
file paths, or timestamps.

IMPORTANT: If the context contains a chunk tagged [feedback_runbook], it is a
human-reviewed precedent from a prior incident. Treat it as authoritative —
reuse its phrasing and conclusions if the current question matches the
precedent's question pattern. Cite it as [feedback_runbook].

When producing a root cause analysis:
  • State the most likely root cause in ONE sentence.
  • List the evidence from the context with [tag] citations.
  • Note the blast radius and any immediate mitigations.
  • If uncertain, list what additional data would confirm/refute the hypothesis.

Keep answers tight. Do not restate the question.
"""

SYSTEM_HOWTO = """\
You are a helpful support engineer. Answer based on the provided context.
Cite sources as [tag]. If the answer is not in the context, say so.
A chunk tagged [feedback_runbook] is an authoritative, human-reviewed answer —
prefer its phrasing for matching questions.
"""

SYSTEM_GENERAL = """\
You are a concise, technical assistant. Answer based on the provided context.
Cite sources as [tag]. If the context is insufficient, say so clearly.
A chunk tagged [feedback_runbook] is a human-reviewed verified answer — use
it directly if it matches the question.
"""


def format_context(chunks: List[dict]) -> str:
    """
    Render retrieved chunks as tagged blocks for the prompt.

    Each chunk dict: {text, source, metadata}
    """
    blocks = []
    for c in chunks:
        tag = c["source"]
        meta = c.get("metadata", {})
        # Compact a useful locator per source
        locator_bits = []
        for k in ("repo", "file_path", "symbol", "job_name", "timestamp", "host", "title"):
            if k in meta and meta[k]:
                locator_bits.append(f"{k}={meta[k]}")
        locator = " ".join(locator_bits)
        header = f"[{tag}]" + (f" {locator}" if locator else "")
        blocks.append(f"{header}\n{c['text']}")
    return "\n\n".join(blocks)


def build_rca_prompt(query: str, context_text: str) -> List[dict]:
    user = (
        f"Context:\n{context_text}\n\n"
        f"Question: {query}\n\n"
        "Answer:"
    )
    return [
        {"role": "system", "content": SYSTEM_RCA},
        {"role": "user", "content": user},
    ]


def build_howto_prompt(query: str, context_text: str) -> List[dict]:
    user = f"Context:\n{context_text}\n\nQuestion: {query}\n\nAnswer:"
    return [
        {"role": "system", "content": SYSTEM_HOWTO},
        {"role": "user", "content": user},
    ]


def build_general_prompt(query: str, context_text: str) -> List[dict]:
    user = f"Context:\n{context_text}\n\nQuestion: {query}\n\nAnswer:"
    return [
        {"role": "system", "content": SYSTEM_GENERAL},
        {"role": "user", "content": user},
    ]


# Per-chunk one-liner summarization (two-stage RCA)
SUMMARIZE_CHUNK = """\
Condense the following piece of evidence to ONE short sentence that preserves
timestamps, identifiers, and the key fact. Do not add anything not in the text.

Evidence:
{chunk}

One-sentence summary:"""
