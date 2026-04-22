#!/usr/bin/env bash
# Register all six MCP servers with Claude Code in one shot.
# Requires `claude` CLI on PATH and a venv with requirements installed.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")"/.. && pwd)"
PY="${PROJECT_ROOT}/.venv/bin/python"
if [[ ! -x "$PY" ]]; then PY="$(command -v python3.11 || command -v python3)"; fi

declare -A servers=(
  [bitbucket]="${PROJECT_ROOT}/mcp_servers/bitbucket_server.py"
  [splunk]="${PROJECT_ROOT}/mcp_servers/splunk_server.py"
  [servicenow]="${PROJECT_ROOT}/mcp_servers/servicenow_server.py"
  [jira]="${PROJECT_ROOT}/mcp_servers/jira_server.py"
  [confluence]="${PROJECT_ROOT}/mcp_servers/confluence_server.py"
  [jenkins]="${PROJECT_ROOT}/mcp_servers/jenkins_server.py"
)

for name in "${!servers[@]}"; do
  script="${servers[$name]}"
  echo "→ registering $name ($script)"
  claude mcp add "$name" -- "$PY" "$script" || echo "  (already exists? skipping)"
done

echo ""
echo "Done. Verify with: claude mcp list"
