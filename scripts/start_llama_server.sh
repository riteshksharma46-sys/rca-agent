#!/usr/bin/env bash
# Reference launch for llama-server (llama.cpp).
# Adjust MODEL and PORT to match your setup.
set -euo pipefail

MODEL="${MODEL:-$HOME/models/Phi-3-mini-4k-instruct-q4_0.gguf}"
PORT="${PORT:-8080}"
CTX="${CTX:-4096}"
THREADS="${THREADS:-$(nproc)}"

if [[ ! -f "$MODEL" ]]; then
  echo "Model file not found: $MODEL"
  echo "Download Phi-3-mini-4k-instruct Q4_0 GGUF and export MODEL=/path/to/it"
  exit 1
fi

exec llama-server \
  -m "$MODEL" \
  -c "$CTX" \
  -t "$THREADS" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --chat-template phi3
