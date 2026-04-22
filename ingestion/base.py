"""Base class for ingestion pipelines — universe-aware."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Iterable, List, Optional

from loguru import logger

from vectorstore.store import Chunk, VectorStore

SHARED = "shared"


class Ingester(ABC):
    """Base for ingesters.

    Subclass, set `collection_name`, implement `yield_chunks()`, and call `run()`.

    Universe handling:
      * Subclasses that are per-universe (source_code, splunk, controlm_*) MUST
        read from `self.universe` when building config paths and tag every
        emitted Chunk's metadata with `universe=self.universe`.
      * Subclasses that are shared (vendor_docs, feedback_runbook) use
        `self.universe = "shared"` and tag accordingly.

    The base class guarantees that every chunk written to the store has a
    `universe` metadata key — if the subclass forgets to set one, it defaults
    to the ingester's `self.universe`.
    """

    BATCH_SIZE = 128

    def __init__(self, universe: str = SHARED):
        self.universe = universe

    @property
    @abstractmethod
    def collection_name(self) -> str: ...

    @abstractmethod
    def yield_chunks(self) -> Iterable[Chunk]: ...

    # ---------------- defence: tag untagged chunks ------------------
    def _ensure_universe_tag(self, chunk: Chunk) -> Chunk:
        if "universe" not in chunk.metadata:
            chunk.metadata["universe"] = self.universe
        return chunk

    def run(self, wipe: bool = False) -> int:
        store = VectorStore(self.collection_name)
        if wipe:
            store.wipe()

        total = 0
        batch: List[Chunk] = []
        for chunk in self.yield_chunks():
            batch.append(self._ensure_universe_tag(chunk))
            if len(batch) >= self.BATCH_SIZE:
                n = store.upsert(batch)
                total += n
                logger.info(
                    f"[{self.collection_name} universe={self.universe}] "
                    f"upserted batch of {n} (total={total})"
                )
                batch = []
        if batch:
            n = store.upsert(batch)
            total += n
            logger.info(
                f"[{self.collection_name} universe={self.universe}] "
                f"upserted tail of {n} (total={total})"
            )
        logger.success(
            f"[{self.collection_name} universe={self.universe}] done. {total} chunks indexed."
        )
        return total
