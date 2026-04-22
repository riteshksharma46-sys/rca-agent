"""ChromaDB wrapper with per-source collections."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from loguru import logger

from agent.config import load_config
from vectorstore.embedder import embed_query, embed_texts

_client_singleton = None


def _client():
    global _client_singleton
    if _client_singleton is None:
        import chromadb
        from chromadb.config import Settings

        cfg = load_config()["vector_store"]
        _client_singleton = chromadb.PersistentClient(
            path=cfg["persist_dir"],
            settings=Settings(anonymized_telemetry=False, allow_reset=True),
        )
        logger.info(f"ChromaDB persisted at {cfg['persist_dir']}")
    return _client_singleton


@dataclass
class Chunk:
    id: str
    text: str
    metadata: Dict[str, Any]

    @staticmethod
    def make_id(*parts: str) -> str:
        return hashlib.sha1("::".join(parts).encode()).hexdigest()


class VectorStore:
    """Thin wrapper around a Chroma collection."""

    def __init__(self, collection_name: str):
        cfg = load_config()["vector_store"]
        if collection_name not in cfg["collections"]:
            raise ValueError(
                f"Unknown collection '{collection_name}'. "
                f"Declared collections: {list(cfg['collections'])}"
            )
        metadata = {"hnsw:space": cfg["collections"][collection_name]["distance"]}
        self.collection = _client().get_or_create_collection(
            name=collection_name,
            metadata=metadata,
        )
        self.name = collection_name

    # ---------------- write ----------------

    def upsert(self, chunks: Sequence[Chunk]) -> int:
        if not chunks:
            return 0
        texts = [c.text for c in chunks]
        vecs = embed_texts(texts)
        self.collection.upsert(
            ids=[c.id for c in chunks],
            documents=texts,
            embeddings=vecs,
            metadatas=[c.metadata for c in chunks],
        )
        return len(chunks)

    def wipe(self) -> None:
        _client().delete_collection(self.name)
        self.__init__(self.name)
        logger.warning(f"Wiped collection '{self.name}'")

    def count(self) -> int:
        return self.collection.count()

    # ---------------- read ----------------

    def search(
        self,
        query: str,
        top_k: int = 5,
        where: Optional[Dict[str, Any]] = None,
    ) -> List[Tuple[str, Dict[str, Any], float]]:
        """Return list of (text, metadata, distance) sorted by best first."""
        if self.collection.count() == 0:
            return []
        qvec = embed_query(query)
        res = self.collection.query(
            query_embeddings=[qvec],
            n_results=top_k,
            where=where,
        )
        docs = res.get("documents", [[]])[0]
        metas = res.get("metadatas", [[]])[0]
        dists = res.get("distances", [[]])[0]
        return list(zip(docs, metas, dists))


def get_store(collection_name: str) -> VectorStore:
    return VectorStore(collection_name)


def all_collection_stats() -> Dict[str, int]:
    cfg = load_config()["vector_store"]
    return {name: VectorStore(name).count() for name in cfg["collections"]}


# ---------------- CLI ----------------
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Vector store maintenance CLI.")
    parser.add_argument("--stats", action="store_true", help="Show per-collection counts")
    parser.add_argument("--wipe", metavar="COLLECTION", help="Wipe a specific collection")
    parser.add_argument("--wipe-all", action="store_true", help="Wipe every collection")
    args = parser.parse_args()

    if args.stats:
        for name, n in all_collection_stats().items():
            print(f"{name:20s} {n:>8d} chunks")
    elif args.wipe:
        VectorStore(args.wipe).wipe()
    elif args.wipe_all:
        for name in load_config()["vector_store"]["collections"]:
            VectorStore(name).wipe()
    else:
        parser.print_help()
