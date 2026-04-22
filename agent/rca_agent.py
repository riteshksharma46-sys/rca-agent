"""Main agent — the orchestrator that turns a user query into an answer.

Flow:
    query ─▶ route ─▶ retrieve ─▶ rerank ─▶ (optional two-stage summarize)
            ─▶ context_packer ─▶ prompt_builder ─▶ LLM ─▶ answer

Every call also emits a structured audit-trail entry to logs/audit/ so the
team can reconstruct why the agent said what it said.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterable, List, Optional

from loguru import logger

from agent import audit
from agent.config import default_universe, load_config
from agent.context_packer import pack, packed_char_count
from agent.llm_client import LlamaClient
from agent.prompts import (
    SUMMARIZE_CHUNK,
    build_general_prompt,
    build_howto_prompt,
    build_rca_prompt,
    format_context,
)
from agent.retriever import RetrievedChunk, retrieve
from agent.router import RoutingDecision, route


@dataclass
class AgentResult:
    answer: str
    intent: str
    sources_used: List[str]
    chunks: List[RetrievedChunk]
    universe: str = ""
    trace_id: str = ""


class RCAAgent:
    def __init__(self, llm: Optional[LlamaClient] = None):
        self.llm = llm or LlamaClient()
        self.cfg = load_config()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def answer(self, query: str, universe: Optional[str] = None) -> AgentResult:
        """One-shot answer (non-streaming). Always writes an audit entry.

        `universe`: which universe to retrieve from (e.g. 'legacy', 'new').
        Defaults to `config.yaml: default_universe`.
        """
        univ = universe or default_universe()
        entry = audit.start(query)
        entry.universe = univ  # captured in audit JSONL
        try:
            decision = route(query)
            entry.set_routing(decision.intent, decision.sources)
            logger.info(
                f"Routing '{query}' universe={univ} intent={decision.intent} sources={decision.sources}"
            )

            chunks = retrieve(query, decision.sources, universe=univ)
            for c in chunks:
                entry.add_chunk(c.source, c.score, c.text, c.metadata)

            # Flag in the audit when a verified-precedent influenced this answer
            runbook_hits = [c for c in chunks if c.source == "feedback_runbook"]
            for c in runbook_hits:
                tid = c.metadata.get("trace_id", "?")
                verdict = c.metadata.get("verdict", "?")
                reviewer = c.metadata.get("reviewer", "?")
                entry.note(
                    f"precedent used: {verdict} by {reviewer} "
                    f"(origin trace {tid}, rerank={c.score:.3f})"
                )

            if not chunks:
                entry.note("no chunks retrieved — vector store may be empty for this source set")
                entry.set_llm(self.llm.model, 0.0, "")
                answer = (
                    "I don't have enough indexed data to answer that. "
                    "Check that ingestion has run for the relevant sources."
                )
                entry.response = answer
                entry.write()
                return AgentResult(
                    answer=answer,
                    intent=decision.intent,
                    sources_used=decision.sources,
                    chunks=[],
                    universe=univ,
                    trace_id=entry.trace_id,
                )

            if (
                decision.intent == "rca"
                and self.cfg["rca"].get("two_stage")
                and len(chunks) > 3
            ):
                entry.note(f"two-stage summarisation enabled ({len(chunks)} chunks)")
                chunks = self._summarize_each(chunks)

            packed = pack(chunks)
            entry.set_context(packed_char_count(packed), len(packed))
            logger.info(f"Packed context: {packed_char_count(packed)} chars, {len(packed)} chunks")

            context_text = format_context(packed)
            messages = self._build_messages(decision, query, context_text)
            system_chars = sum(len(m["content"]) for m in messages if m["role"] == "system")
            user_chars = sum(len(m["content"]) for m in messages if m["role"] == "user")
            entry.set_prompt(system_chars, user_chars)

            t0 = time.time()
            answer_text = self.llm.chat(messages)
            entry.set_llm(self.llm.model, time.time() - t0, answer_text)

            entry.write()
            return AgentResult(
                answer=answer_text,
                intent=decision.intent,
                sources_used=decision.sources,
                chunks=chunks,
                universe=univ,
                trace_id=entry.trace_id,
            )
        except Exception as exc:  # noqa: BLE001
            entry.note(f"exception: {type(exc).__name__}: {exc}")
            try:
                entry.write()
            except Exception:  # noqa: BLE001
                pass
            raise

    def answer_stream(self, query: str, universe: Optional[str] = None) -> Iterable[str]:
        """Streaming path — emits audit after the generator is exhausted."""
        univ = universe or default_universe()
        entry = audit.start(query)
        entry.universe = univ
        decision = route(query)
        entry.set_routing(decision.intent, decision.sources)

        chunks = retrieve(query, decision.sources, universe=univ)
        for c in chunks:
            entry.add_chunk(c.source, c.score, c.text, c.metadata)

        if not chunks:
            entry.note("no chunks retrieved")
            entry.write()
            yield (
                "I don't have enough indexed data to answer that. "
                "Check that ingestion has run for the relevant sources."
            )
            return

        if (
            decision.intent == "rca"
            and self.cfg["rca"].get("two_stage")
            and len(chunks) > 3
        ):
            entry.note("two-stage summarisation")
            chunks = self._summarize_each(chunks)

        packed = pack(chunks)
        entry.set_context(packed_char_count(packed), len(packed))
        context_text = format_context(packed)
        messages = self._build_messages(decision, query, context_text)
        entry.set_prompt(
            sum(len(m["content"]) for m in messages if m["role"] == "system"),
            sum(len(m["content"]) for m in messages if m["role"] == "user"),
        )

        t0 = time.time()
        buf = []
        for tok in self.llm.chat_stream(messages):
            buf.append(tok)
            yield tok
        entry.set_llm(self.llm.model, time.time() - t0, "".join(buf))
        entry.write()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _build_messages(
        self, decision: RoutingDecision, query: str, context_text: str
    ) -> list:
        if decision.intent == "rca":
            return build_rca_prompt(query, context_text)
        if decision.intent == "howto":
            return build_howto_prompt(query, context_text)
        return build_general_prompt(query, context_text)

    def _summarize_each(self, chunks: List[RetrievedChunk]) -> List[RetrievedChunk]:
        summarised: List[RetrievedChunk] = []
        for c in chunks:
            try:
                prompt = SUMMARIZE_CHUNK.format(chunk=c.text[:1200])
                one_line = self.llm.chat(
                    [{"role": "user", "content": prompt}],
                    max_tokens=80,
                    temperature=0.0,
                ).strip()
                if one_line:
                    summarised.append(
                        RetrievedChunk(
                            text=one_line,
                            source=c.source,
                            metadata=c.metadata,
                            score=c.score,
                        )
                    )
                else:
                    summarised.append(c)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Summarisation failed for chunk; keeping original: {exc}")
                summarised.append(c)
        return summarised


if __name__ == "__main__":
    import sys

    q = " ".join(sys.argv[1:]) or "Why did the FIN_DAILY_BATCH job fail last night?"
    agent = RCAAgent()
    result = agent.answer(q)
    print(f"\n--- intent: {result.intent}  trace: {result.trace_id} ---")
    print(f"--- sources: {result.sources_used} ---\n")
    print(result.answer)
