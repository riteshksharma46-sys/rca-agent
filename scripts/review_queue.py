"""CLI for batch-reviewing RCAs.

Shows audit traces without feedback, lets you rate one (and add a correction
for 'close'), and writes the feedback record. Also supports `--stats` and
`--export` for runbook-curation workflows.

Usage:
    python scripts/review_queue.py                 # interactive review
    python scripts/review_queue.py --stats         # counts, no interaction
    python scripts/review_queue.py --limit 3       # review only 3
    python scripts/review_queue.py --days 14       # look back further
    python scripts/review_queue.py --export runbook.md
"""

from __future__ import annotations

import argparse
import sys
import textwrap
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent import feedback
from agent.audit import iter_entries


COLOR = sys.stdout.isatty()
def c_b(s): return f"\033[1m{s}\033[0m" if COLOR else s
def c_g(s): return f"\033[32m{s}\033[0m" if COLOR else s
def c_y(s): return f"\033[33m{s}\033[0m" if COLOR else s
def c_r(s): return f"\033[31m{s}\033[0m" if COLOR else s
def c_d(s): return f"\033[2m{s}\033[0m" if COLOR else s


def print_stats(days: int) -> None:
    counts = feedback.summary_counts(days_back=days)
    total = sum(counts.values())
    print(c_b(f"Feedback in last {days} days"))
    print("─" * 40)
    print(f"  {c_g('✓ Spot-on'):25s} {counts.get(feedback.SPOT_ON, 0):>5d}")
    print(f"  {c_y('≈ Close'):25s} {counts.get(feedback.CLOSE, 0):>5d}")
    print(f"  {c_r('✗ Incorrect'):25s} {counts.get(feedback.INCORRECT, 0):>5d}")
    print(f"  total: {total}")
    queue = feedback.unreviewed_traces_from_audit(days_back=days)
    print(f"\n  unreviewed in audit: {len(queue)}")


def export_runbook(path: str) -> None:
    """Write a human-readable markdown summary of every spot-on / close entry."""
    p = Path(path)
    entries = [fb for fb in feedback.iter_all() if fb.verdict != feedback.INCORRECT]
    with p.open("w", encoding="utf-8") as f:
        f.write("# Runbook — verified RCAs\n\n")
        f.write(f"Exported from rca-agent feedback. {len(entries)} verified entries.\n\n")
        for fb in entries:
            f.write(f"## {fb.query}\n\n")
            f.write(f"- verdict: **{feedback.VERDICT_LABELS[fb.verdict]}**\n")
            f.write(f"- reviewer: {fb.reviewer or 'anonymous'}\n")
            f.write(f"- reviewed: {fb.ts}\n")
            f.write(f"- origin trace: `{fb.trace_id}`\n\n")
            f.write("**Canonical RCA:**\n\n")
            f.write(fb.canonical_answer.strip() + "\n\n")
            if fb.notes:
                f.write(f"_Notes:_ {fb.notes.strip()}\n\n")
            f.write("---\n\n")
    print(f"wrote {len(entries)} entries to {p}")


def prompt_verdict() -> str | None:
    print("\n[1] ✓ spot-on     [2] ≈ close     [3] ✗ incorrect     [s] skip     [q] quit")
    while True:
        choice = input("verdict> ").strip().lower()
        if choice in {"1", "spot", "s1", "y", "yes"}:  return feedback.SPOT_ON
        if choice in {"2", "close"}:                    return feedback.CLOSE
        if choice in {"3", "wrong", "no"}:              return feedback.INCORRECT
        if choice in {"s", "skip"}:                     return "skip"
        if choice in {"q", "quit", "x"}:                return "quit"
        print("  pick one of 1 / 2 / 3 / s / q")


def interactive_review(days: int, limit: int) -> None:
    queue = feedback.unreviewed_traces_from_audit(days_back=days)
    if not queue:
        print("All recent audit entries have feedback. Nothing to review.")
        return

    queue = queue[:limit]
    print(c_b(f"Reviewing {len(queue)} unreviewed RCAs (--days {days})"))
    reviewer = input("your name (blank = anonymous): ").strip()

    for i, entry in enumerate(queue, 1):
        print("\n" + "=" * 64)
        print(c_b(f"[{i}/{len(queue)}]  trace {entry.get('trace_id')}"))
        print(c_d(f"ts: {entry.get('ts', '?')}  intent: {entry.get('routing', {}).get('intent', '?')}"))
        print()
        print(c_y("Query:"))
        print(textwrap.indent(entry.get("query", ""), "  "))
        print()
        print(c_g("Agent answer:"))
        print(textwrap.indent(entry.get("response", ""), "  "))

        verdict = prompt_verdict()
        if verdict == "quit":
            break
        if verdict == "skip" or verdict is None:
            continue

        canonical = ""
        notes = ""
        if verdict == feedback.CLOSE:
            print("\nEnter the canonical RCA. Finish with an empty line:")
            canonical = _read_multiline()
            if not canonical.strip():
                print("(no canonical provided — treating as skip)")
                continue
            print("Notes (optional, empty line to end):")
            notes = _read_multiline()
        elif verdict == feedback.INCORRECT:
            print("What was wrong? (optional, empty line to end):")
            notes = _read_multiline()

        fb = feedback.record(
            trace_id=entry.get("trace_id"),
            verdict=verdict,
            query=entry.get("query", ""),
            original_answer=entry.get("response", ""),
            canonical_answer=canonical,
            reviewer=reviewer,
            notes=notes,
        )
        print(c_g(f"  recorded: {feedback.VERDICT_LABELS[fb.verdict]}"))

    print("\nDone. Run `python -m ingestion.feedback_runbook` to update the runbook.")


def _read_multiline() -> str:
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line == "":
            break
        lines.append(line)
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stats", action="store_true")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--export", metavar="FILE", help="Write markdown runbook to FILE")
    args = p.parse_args()

    if args.stats:
        print_stats(args.days)
        return
    if args.export:
        export_runbook(args.export)
        return
    interactive_review(args.days, args.limit)


if __name__ == "__main__":
    main()
