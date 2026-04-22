# Setup Checklist

Follow in order. Takes ~30 min on a fresh WSL Ubuntu box once downloads finish.

## 0. Verify prereqs

```bash
# In WSL
lsb_release -a            # Ubuntu 22.04+
python3 --version         # 3.11+
git --version
curl --version

# llama-server must be running
curl http://127.0.0.1:8080/v1/models
```

## 1. Install

```bash
cd ~/rca-agent     # wherever you put this project
python3.11 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

Heads-up on first import of `sentence-transformers`: it downloads ~130 MB
embedder + ~260 MB reranker on first run. Allow them to finish.

## 2. Configure

```bash
cp .env.example .env
${EDITOR:-nano} .env         # fill Bitbucket + Splunk creds
${EDITOR:-nano} config.yaml  # update repo names, Splunk indexes, paths
```

Minimum fields to set:

- `.env` → `BITBUCKET_*`, `SPLUNK_*`, `LLAMA_BASE_URL`
- `config.yaml` →
  - `ingestion.source_code.repos`
  - `ingestion.splunk.app_indexes`, `perf_indexes`
  - `ingestion.controlm.log_path`, `def_path`
  - `ingestion.vendor_docs.path`

## 3. Smoke-test the pieces

```bash
# Config + modules load
pytest tests/

# llama-server reachable
python -m agent.llm_client --ping

# One-shot LLM sanity check
python -m agent.llm_client --say "say hello in 5 words"

# Vector store plumbing (no data yet)
python -m vectorstore.store --stats
```

## 4. First ingestion

Start small — pick one source:

```bash
# Vendor docs only (fastest, no network)
python -m ingestion.run_all --only vendor_docs

# Check it landed
python -m vectorstore.store --stats
```

If that looks right, run the rest:

```bash
python -m ingestion.run_all
```

Initial full ingestion can take 10-60 min depending on repo size, Splunk
`lookback_days`, and network.

## 5. Launch the UI

```bash
./scripts/start_ui.sh
# Open http://localhost:8501
```

## 6. Wire up cron (optional, recommended)

```bash
crontab -e
```

Add:

```
# Refresh RCA knowledge base every 6 hours
0 */6 * * *  /home/ritesh/rca-agent/scripts/run_ingestion.sh >> /home/ritesh/rca-agent/logs/ingest.log 2>&1
```

## 7. Register MCP servers (optional)

If you use Claude Code or Cowork:

```bash
claude mcp add bitbucket -- python ~/rca-agent/mcp_servers/bitbucket_server.py
claude mcp add splunk    -- python ~/rca-agent/mcp_servers/splunk_server.py
```

Now Claude Code can query your Bitbucket and Splunk live.

---

## Troubleshooting

### `ModuleNotFoundError: mcp`
You did not install into the venv, or you launched the server outside the venv.
Re-source `.venv/bin/activate` before launching MCP servers.

### Splunk `SSLError`
For self-signed certs, set `SPLUNK_VERIFY_SSL=false` and export before launch:
```
export PYTHONHTTPSVERIFY=0
```

### `pytorch` wheel too big
If pip is slow, install CPU-only torch explicitly:
```
pip install torch --index-url https://download.pytorch.org/whl/cpu
```

### Chroma: `no such column: collections.config`
You have an old Chroma DB from a pre-0.5 install. Delete `data/chroma/` and rerun ingestion.

### llama-server returns empty responses
- Check `--chat-template phi3` is set in your llama-server launch.
- Bump `--ctx-size` to 4096.
- Check `LLAMA_MODEL` in `.env` matches the `id` from `/v1/models`.
