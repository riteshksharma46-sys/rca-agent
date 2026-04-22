"""Control-M job log ingestion.

Walks config.yaml `ingestion.controlm.log_path`. Each file is treated as one
job-run log. We extract exit code, start/end, job name, and order id where
possible. Control-M log formats vary by site — tune `parse_log_entry()`.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from loguru import logger

from agent.config import get_universe_config, load_config
from ingestion.base import Ingester
from vectorstore.store import Chunk

# Naive patterns — update for your site's Control-M log format
RE_JOB_NAME = re.compile(r"JOB\s*NAME[:\s=]+([A-Z0-9_\-\.]+)", re.I)
RE_ORDER_ID = re.compile(r"ORDER\s*ID[:\s=]+([0-9a-fA-F]+)", re.I)
RE_EXIT_CODE = re.compile(r"(?:EXIT\s*CODE|RET(?:URN)?\s*CODE|RC)[:\s=]+(\d+)", re.I)
RE_STARTED = re.compile(r"STARTED[:\s=]+([0-9]{2}/[0-9]{2}/[0-9]{2,4}\s+[0-9:]+)", re.I)
RE_ENDED = re.compile(r"ENDED[:\s=]+([0-9]{2}/[0-9]{2}/[0-9]{2,4}\s+[0-9:]+)", re.I)


class ControlMLogsIngester(Ingester):
    collection_name = "controlm_logs"

    def __init__(self, universe: str):
        super().__init__(universe=universe)

    def yield_chunks(self) -> Iterable[Chunk]:
        defaults = load_config()["ingestion"]["controlm"]
        per_u = get_universe_config(self.universe).get("controlm", {}) or {}
        cfg = {**defaults, **per_u}
        root = Path(cfg["log_path"])
        if not root.exists():
            logger.warning(f"[controlm_logs] path not found: {root}")
            return

        cutoff = time.time() - cfg["lookback_days"] * 86400
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if path.stat().st_mtime < cutoff:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except Exception as exc:
                logger.debug(f"skip {path}: {exc}")
                continue
            parsed = self._parse(text)
            yield Chunk(
                id=Chunk.make_id(str(path), str(int(path.stat().st_mtime))),
                text=self._compact(text, parsed, path),
                metadata={
                    "file_path": str(path),
                    "job_name": parsed.get("job_name") or path.stem,
                    "order_id": parsed.get("order_id", ""),
                    "exit_code": parsed.get("exit_code", ""),
                    "timestamp": parsed.get("ended")
                    or parsed.get("started")
                    or datetime.utcfromtimestamp(path.stat().st_mtime).isoformat(),
                },
            )

    def _parse(self, text: str) -> dict:
        out = {}
        for label, pat in (
            ("job_name", RE_JOB_NAME),
            ("order_id", RE_ORDER_ID),
            ("exit_code", RE_EXIT_CODE),
            ("started", RE_STARTED),
            ("ended", RE_ENDED),
        ):
            m = pat.search(text)
            if m:
                out[label] = m.group(1)
        return out

    def _compact(self, text: str, parsed: dict, path: Path) -> str:
        """Keep a compact signature + head + tail of the log file."""
        head = "\n".join(text.splitlines()[:40])
        tail = "\n".join(text.splitlines()[-40:])
        summary = (
            f"# Control-M log: {path.name}\n"
            f"# job_name={parsed.get('job_name','?')} "
            f"order_id={parsed.get('order_id','?')} "
            f"exit_code={parsed.get('exit_code','?')} "
            f"started={parsed.get('started','?')} ended={parsed.get('ended','?')}"
        )
        return f"{summary}\n\n--- head ---\n{head}\n\n--- tail ---\n{tail}"


if __name__ == "__main__":
    import argparse

    from agent.config import list_universes

    p = argparse.ArgumentParser()
    p.add_argument("--universe", choices=list_universes(), required=True)
    p.add_argument("--wipe", action="store_true")
    args = p.parse_args()
    ControlMLogsIngester(universe=args.universe).run(wipe=args.wipe)
