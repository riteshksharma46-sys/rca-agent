"""Feedback → runbook ingester.

Walks `logs/feedback/*.jsonl` and emits one chunk per human-verified RCA
into the `feedback_runbook` ChromaDB collection.

Rules:
  spot_on   → create chunk using the agent's original answer.
  close     → create chunk using the reviewer's canonical answer.
  incorrect → skip. No positive reinforcement for wrong answers.

Each chunk is compact (small-model constraint) — one short "precedent card"
holding the query pattern, the canonical answer, and the reviewer attribution.
Metadata includes the verdict, reviewer, timestamp, and original trace_id so
the audit trail can say which precedents influenced a new response.

Run standalone:
    python -m ingestion.feedback_runbook
Runs as part of `python -m ingestion.run_all`.
"""

from __future__ import annotations

from typing import Iterable

from loguru import logger

from agent import feedback
from ingestion.base import Ingester
from vectorstore.store import Chunk


MAX_CHUNK_CHARS = 1400  # compact — we want runbook chunks to be dense


class FeedbackRunbookIngester(Ingester):
    collection_name = "feedback_runbook"

    def __init__(self, universe: str = "shared"):
        # The universe argument is accepted for signature uniformity with
        # other ingesters, but each chunk carries its own per-entry universe
        # so runbook retrieval stays scoped per the reviewer's universe.
        super().__init__(universe="shared")

    def yield_chunks(self) -> Iterable[Chunk]:
        kept = 0
        for fb in feedback.iter_all():
            if fb.verdict == feedback.INCORRECT:
                continue
            if not fb.canonical_answer.strip():
                # defensive — spot_on gets auto-populated, close is validated
                continue

            text = self._render(fb)
            if len(text) > MAX_CHUNK_CHARS:
                text = text[: MAX_CHUNK_CHARS - 16] + "\n… [truncated]"

            yield Chunk(
                id=Chunk.make_id("feedback", fb.trace_id),
                text=text,
                metadata={
                    "trace_id": fb.trace_id,
                    "verdict": fb.verdict,
                    "reviewer": fb.reviewer or "anonymous",
                    "timestamp": fb.ts,
                    "title": f"Verified RCA ({fb.verdict})",
                    # Universe: fall back to 'shared' for historical
                    # feedback that pre-dates the universe split.
                    "universe": fb.universe or "shared",
                },
            )
            kept += 1
        logger.info(f"[feedback_runbook] queued {kept} verified entries")

    @staticmethod
    def _render(fb: "feedback.Feedback") -> str:
        verdict_label = {
            feedback.SPOT_ON: "VERIFIED SPOT-ON",
            feedback.CLOSE: "VERIFIED (human-corrected)",
        }.get(fb.verdict, fb.verdict.upper())

        lines = [
            f"# Precedent: {verdict_label}",
            f"# Reviewer: {fb.reviewer or 'anonymous'}  •  Reviewed: {fb.ts}",
            f"# Original trace: {fb.trace_id}",
            "",
            f"## Question pattern",
            fb.query.strip(),
            "",
            f"## Canonical RCA",
            fb.canonical_answer.strip(),
        ]
        if fb.notes.strip():
            lines += ["", "## Reviewer notes", fb.notes.strip()]
        return "\n".join(lines)


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("--wipe", action="store_true")
    args = p.parse_args()
    FeedbackRunbookIngester().run(wipe=args.wipe)
