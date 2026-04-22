"""Run every ingester in sequence, across universes.

Per-universe sources (looped per declared universe):
    source_code · splunk_app · splunk_perf · controlm_logs · controlm_defs

Shared sources (run once):
    vendor_docs · feedback_runbook
"""

from __future__ import annotations

import argparse
import sys

from loguru import logger

from agent.config import list_universes
from ingestion.controlm_defs import ControlMDefsIngester
from ingestion.controlm_logs import ControlMLogsIngester
from ingestion.feedback_runbook import FeedbackRunbookIngester
from ingestion.source_code import SourceCodeIngester
from ingestion.splunk_logs import SplunkAppIngester, SplunkPerfIngester
from ingestion.vendor_docs import VendorDocsIngester

PER_UNIVERSE = {
    "source_code": SourceCodeIngester,
    "splunk_app": SplunkAppIngester,
    "splunk_perf": SplunkPerfIngester,
    "controlm_logs": ControlMLogsIngester,
    "controlm_defs": ControlMDefsIngester,
}

SHARED = {
    "vendor_docs": VendorDocsIngester,
    "feedback_runbook": FeedbackRunbookIngester,
}

INGESTERS = {**PER_UNIVERSE, **SHARED}  # for tests / CLI discovery


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--only",
        nargs="+",
        choices=list(INGESTERS),
        help="Only run these ingesters",
    )
    parser.add_argument(
        "--universe",
        choices=list_universes() + ["all"],
        default="all",
        help="Limit per-universe ingesters to this universe (shared sources always run)",
    )
    parser.add_argument("--wipe", action="store_true", help="Wipe collection(s) first")
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        default=True,
        help="Keep going if one ingester fails",
    )
    args = parser.parse_args()

    selected = set(args.only) if args.only else set(INGESTERS)
    universes = list_universes() if args.universe == "all" else [args.universe]
    totals = {}

    # Per-universe sources
    for name, cls in PER_UNIVERSE.items():
        if name not in selected:
            continue
        for universe in universes:
            key = f"{name}[{universe}]"
            logger.info(f"==== starting {key} ====")
            try:
                n = cls(universe=universe).run(wipe=args.wipe)
                totals[key] = n
            except Exception as exc:  # noqa: BLE001
                logger.exception(f"{key} failed: {exc}")
                totals[key] = f"FAILED: {exc}"
                if not args.continue_on_error:
                    sys.exit(1)

    # Shared sources (once)
    for name, cls in SHARED.items():
        if name not in selected:
            continue
        logger.info(f"==== starting {name} (shared) ====")
        try:
            n = cls().run(wipe=args.wipe)
            totals[name] = n
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"{name} failed: {exc}")
            totals[name] = f"FAILED: {exc}"
            if not args.continue_on_error:
                sys.exit(1)

    logger.success("==== summary ====")
    for k, v in totals.items():
        logger.info(f"  {k}: {v}")


if __name__ == "__main__":
    main()
