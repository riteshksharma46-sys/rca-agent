"""Shared helpers for the MCP servers.

Pure functions + a few tiny classes — no global state. Each server imports
what it needs and remains otherwise self-contained.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TypeVar

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"

# Ensure project root is importable when the server is launched directly.
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Load .env once at import
try:
    from dotenv import load_dotenv

    if ENV_PATH.exists():
        load_dotenv(ENV_PATH)
except ImportError:  # pragma: no cover
    pass


# --------------------------------------------------------------------------
# Logging — structured, stderr-only so stdout stays clean for MCP stdio.
# --------------------------------------------------------------------------
def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        )
        logger.addHandler(handler)
        logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
        logger.propagate = False
    return logger


# --------------------------------------------------------------------------
# Env helpers
# --------------------------------------------------------------------------
def env(key: str, default: Optional[str] = None, required: bool = False) -> Optional[str]:
    val = os.environ.get(key, default)
    if required and not val:
        raise RuntimeError(f"Environment variable {key} is required")
    return val


def env_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# Retry wrapper
# --------------------------------------------------------------------------
T = TypeVar("T")


def with_retry(
    fn: Callable[..., T],
    *args,
    attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 8.0,
    logger: Optional[logging.Logger] = None,
    **kwargs,
) -> T:
    """Call `fn(*args, **kwargs)` with exponential backoff.

    Retries on any Exception (including requests.HTTPError). Last exception
    is re-raised if all attempts fail.
    """
    import time

    delay = base_delay
    last_exc: Optional[Exception] = None
    for i in range(attempts):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if i + 1 >= attempts:
                break
            if logger:
                logger.warning(
                    "retry %d/%d for %s: %s",
                    i + 1,
                    attempts,
                    fn.__name__,
                    exc,
                )
            time.sleep(min(delay, max_delay))
            delay *= 2
    assert last_exc is not None
    raise last_exc


# --------------------------------------------------------------------------
# Response envelope
# --------------------------------------------------------------------------
def envelope(
    summary: str,
    items: Optional[List[Any]] = None,
    **extra: Any,
) -> Dict[str, Any]:
    """Standard response shape for every tool that returns a list of results.

    `summary` is the one-line sentence the model reads first. `items` is the
    list of records (already truncated). `extra` for tool-specific metadata
    like `total_available` or `truncated`.
    """
    out: Dict[str, Any] = {"summary": summary, "items": items or []}
    out.update(extra)
    return out


def error(msg: str, hint: Optional[str] = None) -> Dict[str, Any]:
    """Standard error shape. Use this instead of raising from tool code."""
    out = {"error": msg}
    if hint:
        out["hint"] = hint
    return out


# --------------------------------------------------------------------------
# Truncation helpers — keep outputs model-friendly
# --------------------------------------------------------------------------
def truncate_text(text: str, max_chars: int) -> str:
    if text is None:
        return ""
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 16] + "\n… [truncated]"


def compact_record(
    record: Dict[str, Any],
    keep_fields: List[str],
    text_fields: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Reduce a dict to just the fields that matter for the model.

    `text_fields` maps field-name → max-chars so long text fields get truncated.
    """
    out: Dict[str, Any] = {}
    for f in keep_fields:
        v = record.get(f)
        if v is None:
            continue
        if text_fields and f in text_fields:
            v = truncate_text(str(v), text_fields[f])
        out[f] = v
    return out


# --------------------------------------------------------------------------
# ISO timestamp helper
# --------------------------------------------------------------------------
def iso_hours_ago(hours: int) -> str:
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
