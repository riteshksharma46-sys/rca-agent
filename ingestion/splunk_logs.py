"""Splunk ingestion — app logs (error/warn) + server perf logs.

Two collections:
  splunk_app  : severity >= WARN events, bucketed & deduped
  splunk_perf : 1-hour performance summaries

TODO for the user:
  - Customise `build_app_query()` and `build_perf_query()` for your SPL.
  - Confirm indexes in config.yaml.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Dict, Iterable, List

from loguru import logger

from agent.config import env, get_universe_config, load_config
from ingestion.base import Ingester
from vectorstore.store import Chunk


def _splunk_client():
    import splunklib.client as client  # type: ignore

    host = env("SPLUNK_HOST", required=True)
    # SDK expects host w/o scheme + port
    from urllib.parse import urlparse

    parsed = urlparse(host)
    kwargs = {
        "host": parsed.hostname,
        "port": parsed.port or 8089,
        "scheme": parsed.scheme or "https",
    }
    token = env("SPLUNK_TOKEN")
    if token:
        kwargs["token"] = token.replace("Bearer ", "")
    else:
        kwargs["username"] = env("SPLUNK_USERNAME", required=True)
        kwargs["password"] = env("SPLUNK_PASSWORD", required=True)
    if env("SPLUNK_VERIFY_SSL", "true").lower() == "false":
        import ssl
        import splunklib.binding as binding  # type: ignore

        binding.HTTPSConnection  # touch
        # splunklib uses its own HTTP layer; for self-signed certs you may
        # need: export PYTHONHTTPSVERIFY=0 before launching Python.
    return client.connect(**kwargs)


def _iter_events(svc, spl: str, earliest: str, latest: str, page_size: int, max_events: int):
    """Paginated oneshot search, yielding dicts."""
    import splunklib.results as results  # type: ignore

    returned = 0
    offset = 0
    kwargs = {
        "earliest_time": earliest,
        "latest_time": latest,
        "output_mode": "json",
        "exec_mode": "blocking",
    }
    job = svc.jobs.create(spl, **kwargs)
    while not job.is_done():
        pass
    total = int(job["resultCount"])
    while returned < min(total, max_events):
        batch = min(page_size, max_events - returned)
        stream = job.results(offset=offset, count=batch, output_mode="json")
        for rec in results.JSONResultsReader(stream):
            if isinstance(rec, dict):
                yield rec
                returned += 1
        offset += batch
        if offset >= total:
            break


def build_app_query(index: str, severities: List[str]) -> str:
    """
    Default app-log SPL. Override per your environment.
    """
    sev = " OR ".join(severities)
    return (
        f'search index={index} ({sev}) '
        f'| eval severity=case(match(_raw, "FATAL"),"FATAL",'
        f'match(_raw, "ERROR"),"ERROR",match(_raw, "WARN"),"WARN",1==1,"INFO") '
        f'| table _time host sourcetype source severity _raw'
    )


def build_perf_query(index: str) -> str:
    """
    Default perf SPL: per-host hourly CPU/mem/disk summary.
    """
    return (
        f'search index={index} sourcetype=cpu OR sourcetype=vmstat OR sourcetype=df '
        f'| bucket _time span=1h '
        f'| stats avg(pctCPU) as avg_cpu, max(pctCPU) as max_cpu, '
        f'avg(pctMem) as avg_mem, max(pctMem) as max_mem, '
        f'max(UsePct) as max_disk_pct by _time, host '
        f'| sort -_time'
    )


class SplunkAppIngester(Ingester):
    collection_name = "splunk_app"

    def __init__(self, universe: str):
        super().__init__(universe=universe)

    def yield_chunks(self) -> Iterable[Chunk]:
        defaults = load_config()["ingestion"]["splunk"]
        per_u = get_universe_config(self.universe).get("splunk", {}) or {}
        cfg = {**defaults, **per_u}
        svc = _splunk_client()
        lookback = cfg["lookback_days"]
        earliest = f"-{lookback}d@d"
        latest = "now"
        severities = cfg["app_severity"]
        bucket_min = cfg["bucket_minutes"]
        page = cfg["page_size"]
        cap = cfg["max_events_per_run"]

        for index in cfg["app_indexes"]:
            spl = build_app_query(index, severities)
            logger.info(f"[splunk_app] {index}: {spl}")

            # bucket events by (signature, window)
            buckets: Dict[str, Dict] = {}
            try:
                for ev in _iter_events(svc, spl, earliest, latest, page, cap):
                    raw = ev.get("_raw", "")
                    host = ev.get("host", "")
                    sev = ev.get("severity", "INFO")
                    ts = ev.get("_time", "")
                    sig = _signature(raw)
                    try:
                        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    except Exception:
                        dt = datetime.utcnow()
                    window_start = dt - timedelta(minutes=dt.minute % bucket_min)
                    window_key = window_start.strftime("%Y%m%d_%H%M")
                    key = f"{index}::{sig}::{window_key}"
                    b = buckets.setdefault(
                        key,
                        {"count": 0, "hosts": set(), "examples": [], "sev": sev,
                         "ts": window_start.isoformat(), "index": index},
                    )
                    b["count"] += 1
                    b["hosts"].add(host)
                    if len(b["examples"]) < 3:
                        b["examples"].append(raw)
            except Exception as exc:
                logger.error(f"[splunk_app] {index} failed: {exc}")
                continue

            for key, b in buckets.items():
                text = (
                    f"Window {b['ts']} | index={b['index']} | severity={b['sev']} | "
                    f"count={b['count']} | hosts={','.join(sorted(b['hosts'])[:5])}\n"
                    + "\n---\n".join(b["examples"])
                )
                yield Chunk(
                    id=Chunk.make_id(key),
                    text=text,
                    metadata={
                        "index": b["index"],
                        "severity": b["sev"],
                        "timestamp": b["ts"],
                        "count": b["count"],
                        "hosts": ",".join(sorted(b["hosts"])[:10]),
                    },
                )


class SplunkPerfIngester(Ingester):
    collection_name = "splunk_perf"

    def __init__(self, universe: str):
        super().__init__(universe=universe)

    def yield_chunks(self) -> Iterable[Chunk]:
        defaults = load_config()["ingestion"]["splunk"]
        per_u = get_universe_config(self.universe).get("splunk", {}) or {}
        cfg = {**defaults, **per_u}
        svc = _splunk_client()
        lookback = cfg["lookback_days"]
        earliest = f"-{lookback}d@d"
        latest = "now"

        for index in cfg["perf_indexes"]:
            spl = build_perf_query(index)
            logger.info(f"[splunk_perf] {index}: {spl}")
            try:
                for ev in _iter_events(
                    svc,
                    spl,
                    earliest,
                    latest,
                    cfg["page_size"],
                    cfg["max_events_per_run"],
                ):
                    text = (
                        f"host={ev.get('host','?')} ts={ev.get('_time','?')} "
                        f"cpu avg/max={ev.get('avg_cpu','?')}/{ev.get('max_cpu','?')} "
                        f"mem avg/max={ev.get('avg_mem','?')}/{ev.get('max_mem','?')} "
                        f"disk_max_pct={ev.get('max_disk_pct','?')}"
                    )
                    yield Chunk(
                        id=Chunk.make_id(index, ev.get("host", ""), ev.get("_time", "")),
                        text=text,
                        metadata={
                            "index": index,
                            "host": ev.get("host", ""),
                            "timestamp": ev.get("_time", ""),
                        },
                    )
            except Exception as exc:
                logger.error(f"[splunk_perf] {index} failed: {exc}")


def _signature(raw: str) -> str:
    """Hash a log line after stripping timestamps/numbers to get a dedupe key."""
    import re

    normalised = re.sub(r"\d+", "N", raw)
    normalised = re.sub(r"[0-9a-f]{8,}", "X", normalised, flags=re.I)
    return hashlib.sha1(normalised.encode()).hexdigest()[:16]


if __name__ == "__main__":
    import argparse

    from agent.config import list_universes

    p = argparse.ArgumentParser()
    p.add_argument("--universe", choices=list_universes(), required=True)
    p.add_argument("--only", choices=["app", "perf"], help="Ingest just one")
    p.add_argument("--wipe", action="store_true")
    args = p.parse_args()
    if args.only != "perf":
        SplunkAppIngester(universe=args.universe).run(wipe=args.wipe)
    if args.only != "app":
        SplunkPerfIngester(universe=args.universe).run(wipe=args.wipe)
