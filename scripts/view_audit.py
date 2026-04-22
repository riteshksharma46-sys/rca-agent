"""View recent audit-trail entries.

Usage:
    python scripts/view_audit.py --tail 10
    python scripts/view_audit.py --trace abc123def456
    python scripts/view_audit.py --days 3 --grep FIN_DAILY
    python scripts/view_audit.py --tail 5 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.audit import iter_entries


COLOR = sys.stdout.isatty()
def c_b(s):  return f"\033[1m{s}\033[0m" if COLOR else s
def c_d(s):  return f"\033[2m{s}\033[0m" if COLOR else s
def c_g(s):  return f"\033[32m{s}\033[0m" if COLOR else s
def c_y(s):  return f"\033[33m{s}\033[0m" if COLOR else s
def c_r(s):  return f"\033[31m{s}\033[0m" if COLOR else s


def render(entry: Dict[str, Any]) -> str:
    out: List[str] = []
    ts = entry.get("ts", "?")
    trace = entry.get("trace_id", "?")
    q = entry.get("query", "")
    out.append(f"{c_b('───')} {c_g(ts)} {c_d('[' + trace + ']')} {c_b(q[:120])}")

    routing = entry.get("routing") or {}
    if routing:
        out.append(f"  intent={c_y(routing.get('intent', '?'))}  "
                   f"sources={routing.get('sources')}")

    retr = entry.get("retrieval") or []
    if retr:
        out.append(f"  retrieval ({len(retr)} chunks):")
        for r in retr:
            rerank = r.get("rerank_score", r.get("score", 0)) or 0
            dist = r.get("retrieval_distance")
            score_str = f"rerank={rerank:.3f}"
            if dist is not None:
                score_str += f" dist={dist:.3f}"
            meta_bits = " ".join(f"{k}={v}" for k, v in (r.get('metadata') or {}).items())
            out.append(f"    • [{r.get('source')}] {c_d(score_str)} {meta_bits}")
            out.append(f"      {c_d(r.get('preview', ''))}")

    ctx = entry.get("context") or {}
    if ctx:
        out.append(f"  packed: {ctx.get('packed_chars')} chars / "
                   f"{ctx.get('num_chunks')} chunks")

    prm = entry.get("prompt") or {}
    if prm:
        out.append(f"  prompt: system={prm.get('system_chars')} "
                   f"user={prm.get('user_chars')} "
                   f"≈{prm.get('total_tokens_est')} tokens")

    llm = entry.get("llm") or {}
    if llm:
        dur = llm.get('duration_sec', 0)
        out.append(f"  llm: {llm.get('model')} {dur}s → "
                   f"{llm.get('response_chars')} chars")

    tools = entry.get("tools_used") or []
    for t in tools:
        marker = "✓" if t.get("ok") else "✗"
        out.append(f"  tool {marker} {t.get('tool')}({t.get('args')}) {t.get('note') or ''}")

    notes = entry.get("notes") or []
    for n in notes:
        out.append(f"  {c_y('note:')} {n}")

    resp = entry.get("response") or ""
    if resp:
        preview = " ".join(resp.split())
        if len(preview) > 200:
            preview = preview[:200] + "…"
        out.append(f"  {c_g('response:')} {preview}")

    total = entry.get("total_duration_sec")
    if total:
        out.append(f"  {c_d(f'total: {total}s')}")

    return "\n".join(out)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tail", type=int, default=10, help="How many recent entries to show")
    p.add_argument("--days", type=int, default=7, help="Days back to scan")
    p.add_argument("--trace", help="Filter to a specific trace_id")
    p.add_argument("--grep", help="Case-insensitive substring in query or response")
    p.add_argument("--json", action="store_true", help="Raw JSON output")
    args = p.parse_args()

    kw = (args.grep or "").lower()
    shown = 0
    for entry in iter_entries(days_back=args.days):
        if args.trace and entry.get("trace_id") != args.trace:
            continue
        if kw:
            hay = (entry.get("query", "") + " " + entry.get("response", "")).lower()
            if kw not in hay:
                continue
        if args.json:
            print(json.dumps(entry, ensure_ascii=False))
        else:
            print(render(entry))
            print()
        shown += 1
        if shown >= args.tail:
            break
    if shown == 0:
        print("(no entries matched — try larger --days, check logs/audit/)")


if __name__ == "__main__":
    main()
