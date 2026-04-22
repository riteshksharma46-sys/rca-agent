"""Minimal HTTP receiver for Bitbucket post-receive webhooks.

Triggers an immediate source_code re-ingest for the affected universe the
moment code lands on a watched branch. For teams who want sub-minute fresh
code context instead of the hourly cron cadence.

Usage:
    # Run it (port 9090 by default)
    python scripts/webhook_receiver.py --port 9090

    # In Bitbucket Server: Repository → Settings → Webhooks →
    #   URL: http://<wsl-host>:9090/bitbucket
    #   Events: push
    # For Bitbucket Cloud similar — add the URL under repo settings.

Auth: expects the shared secret in `X-Webhook-Secret` header. Set it in
the env as WEBHOOK_SECRET.

Universe routing: mapped by repo → universe in config.yaml. The receiver
looks up which universe owns the pushed repo and calls:

    python -m ingestion.source_code --universe <u>

This is deliberately a **fire-and-forget subprocess** — the webhook returns
200 immediately. The ingestion runs in the background.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent.config import env as env_var
from agent.config import get_universe_config, list_universes


def repo_to_universe(repo_name: str) -> str | None:
    """Find which universe owns this repo. Returns None if not tracked."""
    for u in list_universes():
        repos = (get_universe_config(u).get("source_code") or {}).get("repos") or []
        for cfg_repo in repos:
            if cfg_repo.endswith(repo_name) or repo_name in cfg_repo:
                return u
    return None


class _Handler(BaseHTTPRequestHandler):
    server_version = "RCAAgentWebhook/1.0"

    def log_message(self, fmt, *args):
        # Route to stderr with timestamp
        sys.stderr.write(f"[webhook] {self.address_string()} - {fmt % args}\n")

    def _reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        if self.path not in ("/bitbucket", "/"):
            return self._reply(404, {"error": "unknown path"})

        secret = env_var("WEBHOOK_SECRET")
        if secret and self.headers.get("X-Webhook-Secret") != secret:
            return self._reply(401, {"error": "bad secret"})

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return self._reply(400, {"error": "invalid json"})

        # Bitbucket Server has `repository.slug`; Cloud uses `repository.name`.
        repo = (
            payload.get("repository", {}).get("slug")
            or payload.get("repository", {}).get("name")
        )
        if not repo:
            return self._reply(400, {"error": "no repo in payload"})

        universe = repo_to_universe(repo)
        if not universe:
            self.log_message("repo '%s' not tracked in any universe; ignoring", repo)
            return self._reply(200, {"ok": True, "ignored": True, "repo": repo})

        cmd = [sys.executable, "-m", "ingestion.source_code", "--universe", universe]
        subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.log_message("fired: %s (universe=%s, repo=%s)", " ".join(cmd), universe, repo)
        return self._reply(200, {"ok": True, "repo": repo, "universe": universe})


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=9090)
    args = p.parse_args()

    srv = HTTPServer((args.host, args.port), _Handler)
    print(f"webhook listening on http://{args.host}:{args.port}/bitbucket", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
