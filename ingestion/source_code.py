"""Source code ingestion.

- Clones (or pulls) each configured Bitbucket repo into data/repos/.
- Walks the tree, filters by extension & exclude globs.
- Chunks by top-level symbols using tree-sitter where possible, else by sliding
  window over lines.
- Each chunk carries {repo, file_path, symbol, language, last_modified}.

TODO for the user:
  - Confirm config.yaml `ingestion.source_code.repos` matches your Bitbucket.
  - If you use Bitbucket Server (on-prem), clone URLs look like
    https://<host>/scm/<PROJECT>/<repo>.git. For Cloud, use
    https://<user>:<app_password>@bitbucket.org/<workspace>/<repo>.git
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Iterable, Optional

from loguru import logger

from agent.config import env, get_universe_config, load_config
from ingestion.base import Ingester
from vectorstore.store import Chunk

LANG_BY_EXT = {
    ".py": "python",
    ".java": "java",
    ".js": "javascript",
    ".ts": "typescript",
    ".go": "go",
    ".sql": "sql",
    # Perl — tree-sitter-perl not bundled; regex fallback on `sub <name>`
    ".pl": "perl",
    ".pm": "perl",
    # Shell — tree-sitter-languages bundles `bash`; regex fallback otherwise
    ".sh": "bash",
    ".bash": "bash",
    ".ksh": "bash",
}


class SourceCodeIngester(Ingester):
    collection_name = "source_code"

    def __init__(self, universe: str):
        super().__init__(universe=universe)
        # Defaults (shared across universes) + per-universe repo list
        defaults = load_config()["ingestion"]["source_code"]
        per_u = get_universe_config(universe).get("source_code", {}) or {}
        self.cfg = {**defaults, **per_u}  # per-universe wins
        self.clone_dir = Path(self.cfg["clone_dir"]).resolve() / universe
        self.clone_dir.mkdir(parents=True, exist_ok=True)
        self.base_url = env("BITBUCKET_BASE_URL", required=False)
        self.username = env("BITBUCKET_USERNAME")
        self.app_password = env("BITBUCKET_APP_PASSWORD")
        self.workspace = env("BITBUCKET_WORKSPACE")

    # ------------------ clone / pull ------------------

    def _clone_url(self, repo_spec: str) -> str:
        """
        repo_spec:
          - "PROJECT/repo-slug" for Bitbucket Server
          - "workspace/repo-slug" for Bitbucket Cloud (workspace overrides .env)
        """
        if not self.base_url:
            raise RuntimeError("BITBUCKET_BASE_URL not set")
        user = self.username or ""
        pw = self.app_password or ""
        auth = f"{user}:{pw}@" if user and pw else ""

        # Cloud vs Server
        if "bitbucket.org" in self.base_url:
            return f"https://{auth}bitbucket.org/{repo_spec}.git"
        # Server
        project, slug = repo_spec.split("/", 1)
        host = re.sub(r"^https?://", "", self.base_url).rstrip("/")
        return f"https://{auth}{host}/scm/{project}/{slug}.git"

    def _sync_repo(self, repo_spec: str) -> Path:
        local_path = self.clone_dir / repo_spec.replace("/", "__")
        url = self._clone_url(repo_spec)
        branch = self.cfg.get("branch", "main")

        if local_path.exists():
            age_h = (time.time() - local_path.stat().st_mtime) / 3600
            if age_h < self.cfg.get("refresh_after_hours", 24):
                logger.info(f"[source_code] {repo_spec} fresh (age={age_h:.1f}h)")
                return local_path
            logger.info(f"[source_code] pulling {repo_spec}")
            subprocess.run(
                ["git", "-C", str(local_path), "pull", "--ff-only", "origin", branch],
                check=False,
            )
        else:
            logger.info(f"[source_code] cloning {repo_spec}")
            subprocess.run(
                ["git", "clone", "--depth", "50", "--branch", branch, url, str(local_path)],
                check=False,
            )
        return local_path

    # ------------------ walk + chunk ------------------

    def _is_included(self, path: Path, repo_root: Path) -> bool:
        if path.suffix.lower() not in self.cfg["include_extensions"]:
            return False
        rel = path.relative_to(repo_root).as_posix()
        for pattern in self.cfg.get("exclude_globs", []):
            if fnmatch.fnmatch(rel, pattern):
                return False
        return True

    def yield_chunks(self) -> Iterable[Chunk]:
        for repo_spec in self.cfg["repos"]:
            try:
                repo_path = self._sync_repo(repo_spec)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[source_code] {repo_spec} sync failed: {exc}")
                continue

            for path in repo_path.rglob("*"):
                if not path.is_file() or not self._is_included(path, repo_path):
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except Exception:  # noqa: BLE001
                    continue
                yield from self._chunk_file(repo_spec, repo_path, path, text)

    def _chunk_file(self, repo: str, repo_root: Path, path: Path, text: str):
        rel = path.relative_to(repo_root).as_posix()
        lang = LANG_BY_EXT.get(path.suffix.lower(), "text")
        mtime = int(path.stat().st_mtime)

        # Pull tunables (monster-sub handling)
        max_sym = int(self.cfg.get("max_symbol_chars", 4000))
        mc_lines = int(self.cfg.get("monster_chunk_lines", 80))
        mc_step = int(self.cfg.get("monster_chunk_step", 60))

        symbols = self._extract_symbols(text, lang)
        if symbols:
            for sym_name, sym_body in symbols:
                # If this symbol is small enough, emit as one chunk
                if len(sym_body) <= max_sym:
                    chunk_text = f"# {repo}/{rel} :: {sym_name}\n{sym_body}"
                    cid = Chunk.make_id(repo, rel, sym_name, str(mtime))
                    yield Chunk(
                        id=cid,
                        text=chunk_text,
                        metadata={
                            "repo": repo,
                            "file_path": rel,
                            "symbol": sym_name,
                            "language": lang,
                            "last_modified": mtime,
                        },
                    )
                    continue

                # Monster symbol — split into window'd sub-chunks, keeping the
                # sub name in metadata so retrieval can group or filter.
                lines = sym_body.splitlines()
                total_parts = max(1, (len(lines) + mc_step - 1) // mc_step)
                part_no = 0
                for i in range(0, len(lines), mc_step):
                    part_no += 1
                    piece = "\n".join(lines[i : i + mc_lines])
                    if not piece.strip():
                        continue
                    part_label = f"{sym_name}#part{part_no}of{total_parts}"
                    chunk_text = (
                        f"# {repo}/{rel} :: {sym_name}  "
                        f"(part {part_no} of {total_parts}, lines {i}-{i + mc_lines} within sub)\n"
                        f"{piece}"
                    )
                    cid = Chunk.make_id(repo, rel, part_label, str(mtime))
                    yield Chunk(
                        id=cid,
                        text=chunk_text,
                        metadata={
                            "repo": repo,
                            "file_path": rel,
                            "symbol": sym_name,       # same symbol across parts
                            "part": part_no,
                            "total_parts": total_parts,
                            "language": lang,
                            "last_modified": mtime,
                        },
                    )
        else:
            # Sliding-window fallback for files with no recognisable structure
            lines = text.splitlines()
            for i in range(0, len(lines), mc_step):
                piece = "\n".join(lines[i : i + mc_lines])
                if not piece.strip():
                    continue
                cid = Chunk.make_id(repo, rel, f"L{i}", str(mtime))
                yield Chunk(
                    id=cid,
                    text=f"# {repo}/{rel} (lines {i}-{i + mc_lines})\n{piece}",
                    metadata={
                        "repo": repo,
                        "file_path": rel,
                        "symbol": f"L{i}",
                        "language": lang,
                        "last_modified": mtime,
                    },
                )

    def _extract_symbols(self, text: str, language: str):
        """Try tree-sitter first; fall back to regex for python/java/js/ts."""
        try:
            return self._tree_sitter_symbols(text, language)
        except Exception:
            return self._regex_symbols(text, language)

    def _tree_sitter_symbols(self, text: str, language: str):
        from tree_sitter_languages import get_parser

        parser = get_parser(language)
        tree = parser.parse(bytes(text, "utf-8"))
        root = tree.root_node
        targets = {
            "python": {"function_definition", "class_definition"},
            "java": {"method_declaration", "class_declaration"},
            "javascript": {"function_declaration", "class_declaration", "method_definition"},
            "typescript": {"function_declaration", "class_declaration", "method_definition"},
            "go": {"function_declaration", "method_declaration"},
            # bash grammar node for `name() { … }` and `function name { … }`
            "bash": {"function_definition"},
        }.get(language, set())
        if not targets:
            return []
        results = []
        src_bytes = text.encode("utf-8")

        def walk(node):
            if node.type in targets:
                name_node = node.child_by_field_name("name")
                name = (
                    src_bytes[name_node.start_byte : name_node.end_byte].decode("utf-8")
                    if name_node
                    else f"anon_{node.start_point[0]}"
                )
                body = src_bytes[node.start_byte : node.end_byte].decode("utf-8")
                results.append((name, body))
            for child in node.children:
                walk(child)

        walk(root)
        return results

    def _regex_symbols(self, text: str, language: str):
        """Best-effort symbol extraction when tree-sitter isn't available.

        Patterns are intentionally lenient — false-positive splits are cheap
        (we just get one more chunk); missed splits mean a giant chunk slips
        through, which is bad. So we prefer over-splitting.
        """
        if language == "python":
            pattern = re.compile(r"^(?:def|class)\s+(\w+)", re.M)
        elif language in {"java", "javascript", "typescript"}:
            pattern = re.compile(
                r"^\s*(?:public|private|protected|static|\s)*\s+\w+\s+(\w+)\s*\(", re.M
            )
        elif language == "perl":
            # Matches:  sub foo { … }   and   sub foo ($args) { … }
            # Method-style (Mouse/Moose) and prototype-style both captured.
            pattern = re.compile(r"^\s*sub\s+([A-Za-z_][\w:]*)\b", re.M)
        elif language == "bash":
            # Two valid shell function syntaxes:
            #   name() { … }
            #   function name { … }   or   function name() { … }
            pattern = re.compile(
                r"^\s*(?:function\s+([A-Za-z_]\w*)\s*(?:\(\))?|([A-Za-z_]\w*)\s*\(\))\s*\{",
                re.M,
            )
        else:
            return []

        symbols = []
        matches = list(pattern.finditer(text))
        for i, m in enumerate(matches):
            start = m.start()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            # Bash pattern has two alternative capture groups; pick whichever matched
            if language == "bash":
                name = m.group(1) or m.group(2) or f"anon_L{text.count(chr(10), 0, start)}"
            else:
                name = m.group(1)
            symbols.append((name, text[start:end]))
        return symbols


if __name__ == "__main__":
    import argparse

    from agent.config import list_universes

    p = argparse.ArgumentParser()
    p.add_argument("--universe", choices=list_universes(), required=True)
    p.add_argument("--wipe", action="store_true")
    args = p.parse_args()
    SourceCodeIngester(universe=args.universe).run(wipe=args.wipe)
