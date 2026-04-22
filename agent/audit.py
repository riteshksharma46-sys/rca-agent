"""Offline audit trail for every agent response.

Every agent `answer()` call emits a structured JSONL entry to
`logs/audit/YYYY-MM-DD.jsonl`, capturing *why* the answer came out the way
it did. Think LangSmith but entirely local and dependency-free.

Entry schema:
    {
      "ts": "2026-04-19T12:34:56Z",
      "trace_id": "uuid",
      "query": "why did FIN_DAILY_BATCH fail",
      "routing": {"intent": "rca", "sources": [...]},
      "retrieval": [
        {"source": "controlm_logs", "score": 0.83, "preview": "...",
         "metadata": {...}}
      ],
      "context": {"packed_chars": 2850, "num_chunks": 5},
      "prompt": {"system_chars": 480, "user_chars": 3120, "total_tokens_est": 900},
      "llm": {"model": "phi3-mini", "duration_sec": 8.3, "response_chars": 640},
      "response": "<the text>",
      "tools_used": [],
      "notes": []   # anything the agent flagged along the way
    }

Viewer: `python scripts/view_audit.py --tail 10`
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

AUDIT_DIR = Path(__file__).resolve().parent.parent / "logs" / "audit"


# --------------------------------------------------------------------------
# PII / secret scrubbing
# --------------------------------------------------------------------------
# Audit logs contain queries and LLM responses. Treat them as sensitive.
# Customise by setting AUDIT_SCRUB_PATTERNS in the env as a comma-separated
# list of regexes — each match is replaced with "[REDACTED]" before write.
_DEFAULT_PATTERNS = [
    r"password\s*[:=]\s*\S+",
    r"token\s*[:=]\s*\S+",
    r"\bbearer\s+\S+",              # any bearer token, case-insensitive
    r"\b\d{16}\b",                  # 16-digit card-shaped numbers
    r"\b\d{3}-\d{2}-\d{4}\b",       # SSN-shaped
]


def _compile_scrubbers() -> List[re.Pattern]:
    patterns = list(_DEFAULT_PATTERNS)
    custom = os.environ.get("AUDIT_SCRUB_PATTERNS", "").strip()
    if custom:
        patterns.extend(p for p in custom.split(",") if p.strip())
    return [re.compile(p, re.IGNORECASE) for p in patterns]


_SCRUBBERS: Optional[List[re.Pattern]] = None


def _scrub(text: str) -> str:
    global _SCRUBBERS
    if _SCRUBBERS is None:
        _SCRUBBERS = _compile_scrubbers()
    out = text
    for pat in _SCRUBBERS:
        out = pat.sub("[REDACTED]", out)
    return out


def _preview(text: str, chars: int = 240) -> str:
    if not text:
        return ""
    s = " ".join(text.split())
    return s if len(s) <= chars else s[:chars] + "…"


@dataclass
class AuditEntry:
    query: str
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    universe: str = ""   # 'legacy' | 'new' | (empty for legacy records)
    routing: Dict[str, Any] = field(default_factory=dict)
    retrieval: List[Dict[str, Any]] = field(default_factory=list)
    context: Dict[str, Any] = field(default_factory=dict)
    prompt: Dict[str, Any] = field(default_factory=dict)
    llm: Dict[str, Any] = field(default_factory=dict)
    response: str = ""
    tools_used: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    _t0: float = field(default_factory=time.time, repr=False)

    # ---------- recorders -------------------------------------------------
    def set_routing(self, intent: str, sources: List[str]) -> None:
        self.routing = {"intent": intent, "sources": list(sources)}

    def add_chunk(self, source: str, score: float, text: str, metadata: Dict[str, Any]) -> None:
        self.retrieval.append(
            {
                "source": source,
                "rerank_score": round(float(score), 4),
                # Original vector-distance (captured in retriever.py) is useful
                # for debugging "why didn't X rank high"; None if reranker was bypassed.
                "retrieval_distance": (
                    round(float(metadata["_retrieval_distance"]), 4)
                    if "_retrieval_distance" in metadata
                    else None
                ),
                "preview": _preview(text),
                "text_chars": len(text),
                "metadata": {
                    k: v for k, v in metadata.items()
                    if k in ("repo", "file_path", "symbol", "timestamp",
                             "host", "job_name", "title", "severity")
                },
            }
        )

    def set_context(self, packed_chars: int, num_chunks: int) -> None:
        self.context = {"packed_chars": packed_chars, "num_chunks": num_chunks}

    def set_prompt(self, system_chars: int, user_chars: int) -> None:
        # rough tokens estimate = chars / 4
        self.prompt = {
            "system_chars": system_chars,
            "user_chars": user_chars,
            "total_tokens_est": (system_chars + user_chars) // 4,
        }

    def set_llm(self, model: str, duration_sec: float, response: str) -> None:
        self.llm = {
            "model": model,
            "duration_sec": round(duration_sec, 3),
            "response_chars": len(response),
        }
        self.response = response

    def add_tool_use(self, tool: str, args: Dict[str, Any], ok: bool, note: str = "") -> None:
        self.tools_used.append({"tool": tool, "args": args, "ok": ok, "note": note})

    def note(self, msg: str) -> None:
        self.notes.append(msg)

    # ---------- emit ------------------------------------------------------
    def to_json(self) -> str:
        return json.dumps(
            {
                "ts": self.ts,
                "trace_id": self.trace_id,
                "universe": self.universe,
                "query": _scrub(self.query),
                "routing": self.routing,
                "retrieval": [
                    {**r, "preview": _scrub(r.get("preview", ""))}
                    for r in self.retrieval
                ],
                "context": self.context,
                "prompt": self.prompt,
                "llm": self.llm,
                "response": _scrub(self.response),
                "tools_used": self.tools_used,
                "notes": self.notes,
                "total_duration_sec": round(time.time() - self._t0, 3),
            },
            ensure_ascii=False,
        )

    def write(self) -> Path:
        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        path = AUDIT_DIR / f"{today}.jsonl"
        with path.open("a", encoding="utf-8") as f:
            f.write(self.to_json() + "\n")
        return path


# --------------------------------------------------------------------------
# Convenience: a no-op audit entry when disabled
# --------------------------------------------------------------------------
class _NullEntry(AuditEntry):
    def __init__(self):
        super().__init__(query="")

    def write(self) -> Path:  # type: ignore[override]
        return Path("/dev/null")


def start(query: str) -> AuditEntry:
    """Begin an audit entry. Caller fills it in and calls .write() at the end."""
    if os.environ.get("AUDIT_DISABLED", "").lower() in {"1", "true", "yes"}:
        return _NullEntry()
    return AuditEntry(query=query)


# --------------------------------------------------------------------------
# Read helpers (used by scripts/view_audit.py)
# --------------------------------------------------------------------------
def iter_entries(days_back: int = 7):
    """Yield audit entries (most recent first) across the last `days_back` days."""
    from datetime import timedelta

    today = datetime.now(timezone.utc).date()
    for delta in range(days_back):
        date = today - timedelta(days=delta)
        path = AUDIT_DIR / f"{date.isoformat()}.jsonl"
        if not path.exists():
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue
