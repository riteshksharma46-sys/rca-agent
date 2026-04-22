"""Vendor documentation ingestion — PDF / DOCX / MD / HTML / TXT."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, List

from loguru import logger

from agent.config import load_config
from ingestion.base import Ingester
from vectorstore.store import Chunk


class VendorDocsIngester(Ingester):
    collection_name = "vendor_docs"

    def __init__(self, universe: str = "shared"):
        # Vendor docs are always shared — ignore the universe parameter.
        super().__init__(universe="shared")

    def yield_chunks(self) -> Iterable[Chunk]:
        cfg = (load_config().get("shared") or {}).get("vendor_docs") \
            or load_config()["ingestion"].get("vendor_docs", {})
        root = Path(cfg["path"])
        if not root.exists():
            logger.warning(f"[vendor_docs] path not found: {root}")
            return
        exts = set(e.lower() for e in cfg["include_extensions"])
        chunk_tokens = cfg["chunk_size_tokens"]
        overlap_tokens = cfg["chunk_overlap_tokens"]

        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in exts:
                continue
            try:
                text = self._read(path)
            except Exception as exc:
                logger.debug(f"skip {path}: {exc}")
                continue
            if not text or not text.strip():
                continue
            for i, piece in enumerate(
                self._chunk_text(text, chunk_tokens, overlap_tokens)
            ):
                yield Chunk(
                    id=Chunk.make_id(str(path), str(i)),
                    text=piece,
                    metadata={
                        "file_path": str(path),
                        "title": path.stem,
                        "chunk_index": i,
                    },
                )

    # ---------------- readers ----------------
    def _read(self, path: Path) -> str:
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            return self._read_pdf(path)
        if suffix == ".docx":
            return self._read_docx(path)
        if suffix in {".html", ".htm"}:
            return self._read_html(path)
        # md, markdown, txt
        return path.read_text(encoding="utf-8", errors="ignore")

    def _read_pdf(self, path: Path) -> str:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        return "\n".join((p.extract_text() or "") for p in reader.pages)

    def _read_docx(self, path: Path) -> str:
        import docx  # python-docx

        doc = docx.Document(str(path))
        return "\n".join(p.text for p in doc.paragraphs)

    def _read_html(self, path: Path) -> str:
        from bs4 import BeautifulSoup

        html = path.read_text(encoding="utf-8", errors="ignore")
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style", "nav", "footer"]):
            tag.decompose()
        return soup.get_text(separator="\n")

    # ---------------- chunker ----------------
    def _chunk_text(self, text: str, chunk_tokens: int, overlap_tokens: int) -> List[str]:
        # ~4 chars per token heuristic
        chunk_chars = chunk_tokens * 4
        overlap_chars = overlap_tokens * 4
        step = max(1, chunk_chars - overlap_chars)
        text = text.strip()
        out: List[str] = []
        for i in range(0, len(text), step):
            piece = text[i : i + chunk_chars].strip()
            if piece:
                out.append(piece)
            if i + chunk_chars >= len(text):
                break
        return out


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("--wipe", action="store_true")
    args = p.parse_args()
    VendorDocsIngester().run(wipe=args.wipe)
