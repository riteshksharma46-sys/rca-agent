#!/usr/bin/env bash
# =============================================================================
# RTCE AI — master bootstrap.
# Idempotent: safe to run multiple times. Does NOT overwrite your .env or data.
#
# Usage:
#   ./setup.sh             # full setup
#   ./setup.sh --quick     # skip optional pieces (reranker, playwright)
#   ./setup.sh --minimal   # just the venv + deps, skip dir scaffolding
# =============================================================================
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_ROOT"

# ---- flags ----
QUICK=false
MINIMAL=false
SKIP_PLAYWRIGHT=false
for arg in "$@"; do
  case "$arg" in
    --quick) QUICK=true ;;
    --minimal) MINIMAL=true ;;
    --skip-playwright) SKIP_PLAYWRIGHT=true ;;
    -h|--help)
      grep '^#' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
  esac
done

# ---- helpers ----
c_red()    { printf '\033[31m%s\033[0m\n' "$*"; }
c_green()  { printf '\033[32m%s\033[0m\n' "$*"; }
c_yellow() { printf '\033[33m%s\033[0m\n' "$*"; }
c_blue()   { printf '\033[34m%s\033[0m\n' "$*"; }
step()     { c_blue "\n▶ $*"; }
ok()       { c_green "  ✓ $*"; }
warn()     { c_yellow "  ⚠ $*"; }
die()      { c_red "  ✗ $*"; exit 1; }

# =============================================================================
# 1. Check prerequisites
# =============================================================================
step "Checking prerequisites"

PYTHON_BIN="${PYTHON_BIN:-python3.11}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  # Fall back to python3 if 3.11 isn't pinned
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN=python3
    warn "python3.11 not found; using $(python3 --version)"
  else
    die "No Python 3 found. Install Python 3.11 and retry."
  fi
fi
PY_VERSION=$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
case "$PY_VERSION" in
  3.1[0-9]|3.2[0-9]) ok "Python $PY_VERSION";;
  *) die "Python $PY_VERSION is too old; need 3.10+" ;;
esac

command -v git >/dev/null 2>&1 && ok "git available" || warn "git not found (required for source_code ingestion)"
command -v curl >/dev/null 2>&1 && ok "curl available" || warn "curl not found (used for connectivity checks)"

# =============================================================================
# 2. Create directory structure
# =============================================================================
if ! $MINIMAL; then
  step "Creating directory structure"
  for d in \
      data/chroma \
      data/repos \
      data/cookies \
      logs/audit \
      logs/ingestion \
      logs/mcp
  do
    mkdir -p "$d"
    ok "$d"
  done
fi

# =============================================================================
# 3. Seed .env (never overwrite)
# =============================================================================
step "Bootstrapping .env"
if [[ -f .env ]]; then
  ok ".env already present — leaving it alone"
else
  cp .env.example .env
  ok "Created .env from .env.example  ← EDIT THIS NEXT"
  warn "Open .env and fill in the backend credentials before running anything."
fi

# =============================================================================
# 4. Virtualenv + dependencies
# =============================================================================
step "Creating virtualenv (.venv)"
if [[ ! -d .venv ]]; then
  "$PYTHON_BIN" -m venv .venv
  ok "Created .venv with $PYTHON_BIN"
else
  ok ".venv already exists"
fi
# shellcheck source=/dev/null
source .venv/bin/activate
pip install --upgrade --quiet pip

step "Installing Python dependencies"
pip install --quiet -r requirements.txt
ok "Base dependencies installed"

# With the new architecture embeddings live in a second llama-server, not
# in a Python model. Nothing to pre-download here — but we do probe that
# the endpoint is reachable so the operator finds out NOW rather than on
# the first query.
step "Probing embedder endpoint"
python - <<'PY'
try:
    from vectorstore.embedder import get_embedder, get_reranker
    ok_e = get_embedder()
    ok_r = get_reranker()
    print(f"  embedder endpoint reachable: {ok_e}")
    print(f"  BM25 rerank available:       {ok_r}")
    if not ok_e:
        print("  HINT: start a second llama-server with --embedding on the")
        print("        port set by EMBEDDER_BASE_URL (default 8081).")
    if not ok_r:
        print("  HINT: pip install rank_bm25 (or confirm your Artifactory has it)")
except Exception as e:
    print(f"  probe skipped: {e}")
PY

# =============================================================================
# 5. Optional: Playwright for SSO fallback
# =============================================================================
if $SKIP_PLAYWRIGHT; then
  warn "--skip-playwright: will not install Playwright. SSO cookie-fallback auth will be unavailable."
else
  step "Installing Playwright for SSO fallback (optional)"
  if pip show playwright >/dev/null 2>&1; then
    ok "playwright package already installed"
  else
    pip install --quiet playwright
    ok "playwright installed"
  fi
  # Install browser binary only if not already present
  if ! .venv/bin/playwright --version >/dev/null 2>&1; then
    warn "playwright CLI not on venv PATH — skipping browser download"
  else
    # Chromium is small-ish (~130 MB); skip if already cached
    if [[ ! -d "$HOME/.cache/ms-playwright/chromium-"* ]]; then
      .venv/bin/playwright install chromium 2>&1 | tail -n 3 || warn "chromium install failed; SSO fallback won't work"
    fi
    ok "Playwright chromium ready"
  fi
fi

# =============================================================================
# 6. llama-server connectivity (warn only)
# =============================================================================
step "Checking llama-server"
LLAMA_URL=$(grep -E '^LLAMA_BASE_URL=' .env 2>/dev/null | cut -d= -f2- || true)
LLAMA_URL=${LLAMA_URL:-http://127.0.0.1:8080}
if curl -fsS --max-time 3 "$LLAMA_URL/v1/models" >/dev/null 2>&1; then
  ok "llama-server reachable at $LLAMA_URL"
else
  warn "llama-server not reachable at $LLAMA_URL — start it before the first query"
fi

# =============================================================================
# 7. Run the doctor
# =============================================================================
step "Running doctor (pre-flight checks)"
python scripts/doctor.py || warn "Doctor reported issues — review output above"

# =============================================================================
# 8. Hint next steps
# =============================================================================
cat <<EOF

$(c_green "Setup complete.")

Next steps:
  1. Edit .env and fill in credentials for the backends you use
       \$EDITOR .env
  2. Edit config.yaml to point at your Bitbucket repos / Splunk indexes / paths
       \$EDITOR config.yaml
  3. Verify your llama-server is up
       python -m agent.llm_client --ping
  4. Run first ingestion (try one source first)
       python -m ingestion.run_all --only vendor_docs
  5. Launch UI
       ./scripts/start_ui.sh   # opens on http://localhost:8501

Useful:
  Register MCP servers with Claude Code:
       bash mcp_servers/install_mcp_servers.sh
  View audit trail:
       python scripts/view_audit.py --tail 10
  Health check anytime:
       python scripts/doctor.py
EOF
