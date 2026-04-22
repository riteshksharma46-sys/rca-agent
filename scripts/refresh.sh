#!/usr/bin/env bash
# Universe-aware ingestion wrapper.
#
# Usage:
#   ./scripts/refresh.sh <universe> <source>
#   ./scripts/refresh.sh legacy splunk_app
#   ./scripts/refresh.sh new    source_code
#   ./scripts/refresh.sh shared vendor_docs
#   ./scripts/refresh.sh all    feedback_runbook
#
# `universe` is "legacy", "new", "shared", or "all".
# `source` is one of: source_code | splunk_app | splunk_perf |
#                     controlm_logs | controlm_defs |
#                     vendor_docs | feedback_runbook
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")"/.. && pwd)"
cd "$PROJECT_ROOT"

if [[ -f .venv/bin/activate ]]; then
  # shellcheck source=/dev/null
  source .venv/bin/activate
fi

universe="${1:-all}"
source_name="${2:-}"
LOG_DIR="logs/ingestion"
mkdir -p "$LOG_DIR"

# Shared sources ignore the universe selector
if [[ "$source_name" == "vendor_docs" || "$source_name" == "feedback_runbook" ]]; then
  args=(-m ingestion.run_all --only "$source_name")
elif [[ -z "$source_name" ]]; then
  if [[ "$universe" == "all" ]]; then
    args=(-m ingestion.run_all)
  else
    args=(-m ingestion.run_all --universe "$universe")
  fi
else
  args=(-m ingestion.run_all --only "$source_name" --universe "$universe")
fi

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
logfile="$LOG_DIR/${stamp}_${universe}_${source_name:-all}.log"

echo "[refresh.sh] python ${args[*]}" | tee "$logfile"
python "${args[@]}" 2>&1 | tee -a "$logfile"
