"""Source-code chunking — Perl, shell, and the monster-sub case.

Does not touch Chroma or the network; constructs an ingester, hands it a
fake repo on disk, and checks the Chunk stream.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# Perl regex symbol extraction
# ---------------------------------------------------------------------------
def test_perl_sub_extraction():
    from ingestion.source_code import SourceCodeIngester

    ing = SourceCodeIngester(universe="legacy")
    text = """\
#!/usr/bin/perl
# EOD batch entry point

sub init_environment {
    # set up DB connection
    return;
}

sub calc_eod_exposure {
    my @deals = @_;
    for my $d (@deals) { process($d); }
}

sub Utils::helper_method {
    return 42;
}
"""
    syms = ing._regex_symbols(text, "perl")
    names = [s[0] for s in syms]
    assert "init_environment" in names
    assert "calc_eod_exposure" in names
    assert "Utils::helper_method" in names  # qualified names captured


def test_bash_function_extraction():
    from ingestion.source_code import SourceCodeIngester

    ing = SourceCodeIngester(universe="legacy")
    text = """\
#!/bin/bash
set -e

# run the vendor binary
run_vendor_core() {
    /opt/vendor/bin/core --mode=EOD
}

function cleanup_tmp {
    rm -rf /tmp/eod-*
}

function report() {
    echo "done"
}
"""
    syms = ing._regex_symbols(text, "bash")
    names = {s[0] for s in syms}
    assert "run_vendor_core" in names
    assert "cleanup_tmp" in names
    assert "report" in names


# ---------------------------------------------------------------------------
# Monster-sub splitting
# ---------------------------------------------------------------------------
def test_monster_sub_gets_split_into_parts(tmp_path, monkeypatch):
    """A 1500-line Perl sub should become multiple chunks tagged partN/of."""
    from ingestion.source_code import SourceCodeIngester
    from vectorstore.store import Chunk

    # Build a repo with one Perl file containing a single huge sub
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    script = repo_root / "huge.pl"
    huge_body = "\n".join([f'    print "line {i}\\n";' for i in range(1500)])
    script.write_text(f"#!/usr/bin/perl\nsub calc_eod_exposure {{\n{huge_body}\n}}\n")

    ing = SourceCodeIngester(universe="legacy")
    chunks = list(
        ing._chunk_file(
            repo="PROJECT/legacy",
            repo_root=repo_root,
            path=script,
            text=script.read_text(),
        )
    )
    assert len(chunks) > 1, "monster sub must be split into multiple chunks"
    # Every chunk should credit the same symbol name
    symbols = {c.metadata["symbol"] for c in chunks}
    assert symbols == {"calc_eod_exposure"}, symbols
    # Every chunk should carry `part` + `total_parts`
    for c in chunks:
        assert "part" in c.metadata
        assert "total_parts" in c.metadata
        assert c.metadata["part"] >= 1
    # part numbers should be monotonic
    parts = [c.metadata["part"] for c in chunks]
    assert parts == sorted(parts)


def test_normal_sized_sub_stays_one_chunk(tmp_path):
    from ingestion.source_code import SourceCodeIngester

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    script = repo_root / "normal.pl"
    small_body = "\n".join([f'    print "hello {i}\\n";' for i in range(20)])
    script.write_text(f"#!/usr/bin/perl\nsub hello_world {{\n{small_body}\n}}\n")

    ing = SourceCodeIngester(universe="legacy")
    chunks = list(
        ing._chunk_file(
            repo="PROJECT/legacy",
            repo_root=repo_root,
            path=script,
            text=script.read_text(),
        )
    )
    assert len(chunks) == 1
    assert chunks[0].metadata["symbol"] == "hello_world"
    assert "part" not in chunks[0].metadata


# ---------------------------------------------------------------------------
# Extensions coverage
# ---------------------------------------------------------------------------
def test_new_extensions_included_in_default_config():
    from agent.config import load_config

    exts = set(load_config()["ingestion"]["source_code"]["include_extensions"])
    # Must now cover Perl and shell to match real legacy codebases
    for ext in (".pl", ".pm", ".sh", ".bash", ".ksh"):
        assert ext in exts, f"missing {ext} in include_extensions"


def test_language_map_has_perl_and_bash():
    from ingestion.source_code import LANG_BY_EXT

    assert LANG_BY_EXT[".pl"] == "perl"
    assert LANG_BY_EXT[".pm"] == "perl"
    assert LANG_BY_EXT[".sh"] == "bash"
    assert LANG_BY_EXT[".bash"] == "bash"
    assert LANG_BY_EXT[".ksh"] == "bash"
