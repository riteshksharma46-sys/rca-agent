"""Intent router — decides which sources to retrieve from for a given query.

Heuristic-first (fast, deterministic, no extra LLM call). Falls back to the
default source list from config if no rule matches. Tune keywords in config.yaml.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List

from agent.config import load_config


@dataclass
class RoutingDecision:
    intent: str
    sources: List[str]


def route(query: str) -> RoutingDecision:
    cfg = load_config()["router"]
    q = query.lower()

    best_intent = None
    best_hits = 0
    for intent_name, rule in cfg["intents"].items():
        hits = sum(1 for kw in rule["keywords"] if kw.lower() in q)
        if hits > best_hits:
            best_intent = intent_name
            best_hits = hits

    if best_intent:
        return RoutingDecision(
            intent=best_intent,
            sources=cfg["intents"][best_intent]["sources"],
        )
    return RoutingDecision(intent="default", sources=cfg["default_sources"])


if __name__ == "__main__":
    import sys

    q = " ".join(sys.argv[1:]) or "why did FIN_DAILY_BATCH fail last night?"
    d = route(q)
    print(f"query   : {q}")
    print(f"intent  : {d.intent}")
    print(f"sources : {d.sources}")
