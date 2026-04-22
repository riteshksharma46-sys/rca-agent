"""Human-in-the-loop feedback capture.

Each agent response gets a trace_id. A human reviewer marks that trace as
one of three verdicts and optionally provides a correction:

    spot_on   — the RCA was correct and complete. Use as-is as precedent.
    close     — mostly right but incomplete or slightly off. Reviewer provides
                the canonical version. THAT is what enters the runbook.
    incorrect — the RCA was wrong. No runbook entry created; just signal.

Feedback is stored as JSONL in logs/feedback/YYYY-MM-DD.jsonl, mirroring the
audit layout. Downstream, `ingestion/feedback_runbook.py` turns the spot-on
and close entries into an authoritative `feedback_runbook` retrieval source.

This module has **no dependencies beyond stdlib** so it's safe to call from
any path (UI, CLI, tests).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

FEEDBACK_DIR = Path(__file__).resolve().parent.parent / "logs" / "feedback"


# ---------------------------------------------------------------------------
# Verdict vocabulary
# ---------------------------------------------------------------------------
SPOT_ON = "spot_on"
CLOSE = "close"
INCORRECT = "incorrect"
VALID_VERDICTS = (SPOT_ON, CLOSE, INCORRECT)

VERDICT_LABELS = {
    SPOT_ON: "Spot-on",
    CLOSE: "Close but not complete",
    INCORRECT: "Incorrect",
}


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------
@dataclass
class Feedback:
    trace_id: str
    verdict: str
    query: str
    original_answer: str
    universe: str = ""        # 'legacy' | 'new' (required for new entries; empty = legacy)
    canonical_answer: str = ""
    reviewer: str = ""
    notes: str = ""
    ts: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def validate(self) -> None:
        if self.verdict not in VALID_VERDICTS:
            raise ValueError(
                f"verdict '{self.verdict}' not in {VALID_VERDICTS}"
            )
        if self.verdict == CLOSE and not self.canonical_answer.strip():
            raise ValueError(
                "'close' verdict requires a canonical_answer (the reviewer's correction)"
            )


# ---------------------------------------------------------------------------
# Write / read
# ---------------------------------------------------------------------------
def record(
    trace_id: str,
    verdict: str,
    query: str,
    original_answer: str,
    universe: str = "",
    canonical_answer: str = "",
    reviewer: str = "",
    notes: str = "",
) -> Feedback:
    """Persist a feedback entry. Appends to today's JSONL file.

    `universe`: 'legacy' | 'new' | 'shared'. This scopes the runbook entry so a
    Legacy verdict does not influence a New-universe query and vice versa.

    For `spot_on`: canonical = original (reviewer endorses as-is).
    For `close`:   canonical = reviewer's correction (REQUIRED).
    For `incorrect`: canonical is ignored; entry is kept for analytics only.
    """
    fb = Feedback(
        trace_id=trace_id,
        verdict=verdict,
        query=query,
        original_answer=original_answer,
        universe=universe,
        canonical_answer=(
            original_answer if verdict == SPOT_ON and not canonical_answer
            else canonical_answer
        ),
        reviewer=reviewer,
        notes=notes,
    )
    fb.validate()
    FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = FEEDBACK_DIR / f"{today}.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(asdict(fb), ensure_ascii=False) + "\n")
    _maybe_trigger_runbook_refresh()
    return fb


def _maybe_trigger_runbook_refresh() -> None:
    """Event-driven re-ingestion: after every verdict, kick off a background
    runbook refresh so the new precedent is retrievable within seconds.

    Disabled in tests and demo by setting FEEDBACK_AUTO_INGEST=false.
    Fire-and-forget subprocess — never blocks the UI thread.
    """
    if os.environ.get("FEEDBACK_AUTO_INGEST", "true").lower() in {"0", "false", "no"}:
        return
    try:
        import subprocess
        import sys

        subprocess.Popen(
            [sys.executable, "-m", "ingestion.feedback_runbook"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
    except Exception:  # noqa: BLE001
        # Never fail the verdict write because of an ingestion hiccup.
        pass


def iter_all(days_back: int = 365) -> Iterator[Feedback]:
    """Yield every Feedback entry across the last N days."""
    from datetime import timedelta

    if not FEEDBACK_DIR.exists():
        return
    today = datetime.now(timezone.utc).date()
    for delta in range(days_back):
        date = today - timedelta(days=delta)
        path = FEEDBACK_DIR / f"{date.isoformat()}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                d = json.loads(line)
                yield Feedback(**d)
            except (json.JSONDecodeError, TypeError):
                continue


def get_for_trace(trace_id: str) -> Optional[Feedback]:
    for fb in iter_all():
        if fb.trace_id == trace_id:
            return fb
    return None


def has_feedback(trace_id: str) -> bool:
    return get_for_trace(trace_id) is not None


def summary_counts(days_back: int = 30) -> Dict[str, int]:
    """How many of each verdict in the last N days."""
    counts = {SPOT_ON: 0, CLOSE: 0, INCORRECT: 0}
    for fb in iter_all(days_back):
        if fb.verdict in counts:
            counts[fb.verdict] += 1
    return counts


def unreviewed_traces_from_audit(days_back: int = 7) -> List[Dict[str, Any]]:
    """Audit traces without a matching Feedback record.

    Used by scripts/review_queue.py to show "what still needs review".
    """
    from agent import audit

    reviewed = {fb.trace_id for fb in iter_all(days_back)}
    unreviewed = []
    for entry in audit.iter_entries(days_back=days_back):
        tid = entry.get("trace_id")
        if tid and tid not in reviewed:
            unreviewed.append(entry)
    return unreviewed
