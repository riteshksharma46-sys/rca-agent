#!/usr/bin/env bash
# One-shot: create an isolated Python venv if needed, install streamlit + light
# deps into it, then launch the click-through demo.
# Works on macOS (Homebrew Python / PEP 668), WSL Ubuntu, and native Linux.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

PROJECT_ROOT="$(pwd)"
DEMO_VENV="$PROJECT_ROOT/.venv-demo"

# ----------------------------------------------------------------------
# 1. Create a venv for the demo if we don't already have one.
#    A separate venv (not the full .venv from setup.sh) keeps the demo light —
#    no torch, no chromadb, no sentence-transformers downloads.
# ----------------------------------------------------------------------
if [[ ! -d "$DEMO_VENV" ]]; then
  echo "→ Creating demo venv at $DEMO_VENV (one-time, ~5 s)…"
  if ! command -v python3 >/dev/null 2>&1; then
    echo "✗ python3 not found — install it first (macOS: 'brew install python')"
    exit 1
  fi
  python3 -m venv "$DEMO_VENV"
fi

# shellcheck source=/dev/null
source "$DEMO_VENV/bin/activate"

# ----------------------------------------------------------------------
# 2. Install demo dependencies (skip if already there)
# ----------------------------------------------------------------------
if ! python -c "import streamlit" 2>/dev/null; then
  echo "→ Installing demo deps into $DEMO_VENV (one-time, ~30 s)…"
  python -m pip install --quiet --upgrade pip
  python -m pip install --quiet \
      streamlit \
      pyyaml \
      python-dotenv \
      requests \
      loguru \
      tenacity
  echo "→ Done."
fi

# ----------------------------------------------------------------------
# 3. Launch
# ----------------------------------------------------------------------
echo "→ Starting Streamlit on http://localhost:8502"
echo "  (Ctrl+C to stop. All demo activity lands in demo/_demo_logs/.)"
exec streamlit run demo/demo_ui.py --server.port 8502
