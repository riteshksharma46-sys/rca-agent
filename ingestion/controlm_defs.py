"""Control-M job-definition ingestion.

Parses exported XML (EMAPI) or JSON job definitions. One chunk per job.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from loguru import logger

from agent.config import get_universe_config, load_config
from ingestion.base import Ingester
from vectorstore.store import Chunk


class ControlMDefsIngester(Ingester):
    collection_name = "controlm_defs"

    def __init__(self, universe: str):
        super().__init__(universe=universe)

    def yield_chunks(self) -> Iterable[Chunk]:
        defaults = load_config()["ingestion"]["controlm"]
        per_u = get_universe_config(self.universe).get("controlm", {}) or {}
        cfg = {**defaults, **per_u}
        root = Path(cfg["def_path"])
        if not root.exists():
            logger.warning(f"[controlm_defs] path not found: {root}")
            return

        formats = set(cfg["def_formats"])
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in formats:
                continue
            if path.suffix.lower() == ".json":
                yield from self._parse_json(path)
            else:
                yield from self._parse_xml(path)

    # -- JSON defs --
    def _parse_json(self, path: Path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug(f"skip {path}: {exc}")
            return
        jobs = self._flatten_json(data)
        for job in jobs:
            name = job.get("JobName") or job.get("name") or path.stem
            body = json.dumps(job, indent=2, default=str)[:4000]
            yield Chunk(
                id=Chunk.make_id(str(path), name),
                text=f"# Control-M job definition: {name}\n{body}",
                metadata={
                    "file_path": str(path),
                    "job_name": name,
                    "schedule": str(job.get("RunAs", "")),
                    "application": str(job.get("Application", "")),
                    "sub_application": str(job.get("SubApplication", "")),
                },
            )

    def _flatten_json(self, data):
        if isinstance(data, list):
            for d in data:
                yield from self._flatten_json(d)
        elif isinstance(data, dict):
            # If looks like a single job, yield it
            if "JobName" in data or "name" in data and "Type" in data:
                yield data
            else:
                for v in data.values():
                    yield from self._flatten_json(v)

    # -- XML EMAPI defs --
    def _parse_xml(self, path: Path):
        try:
            from lxml import etree  # type: ignore
        except Exception as exc:
            logger.error(f"lxml not available: {exc}")
            return
        try:
            tree = etree.parse(str(path))
        except Exception as exc:
            logger.debug(f"skip {path}: {exc}")
            return
        # EMAPI puts jobs under //JOB elements
        for job in tree.iter():
            if job.tag.upper() != "JOB":
                continue
            name = (
                job.get("JOBNAME")
                or job.get("JobName")
                or job.get("NAME")
                or "anon_job"
            )
            body = etree.tostring(job, pretty_print=True, encoding="unicode")[:4000]
            yield Chunk(
                id=Chunk.make_id(str(path), name),
                text=f"# Control-M job definition: {name}\n{body}",
                metadata={
                    "file_path": str(path),
                    "job_name": name,
                    "application": job.get("APPLICATION", ""),
                    "sub_application": job.get("SUB_APPLICATION", ""),
                },
            )


if __name__ == "__main__":
    import argparse

    from agent.config import list_universes

    p = argparse.ArgumentParser()
    p.add_argument("--universe", choices=list_universes(), required=True)
    p.add_argument("--wipe", action="store_true")
    args = p.parse_args()
    ControlMDefsIngester(universe=args.universe).run(wipe=args.wipe)
