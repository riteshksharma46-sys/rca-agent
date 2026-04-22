# UI sneak peek

Two ways to see what the UI looks like without setting up the full stack.

## Option 1 — static HTML preview (no install, ~10 seconds)

Open [`ui_preview.html`](ui_preview.html) directly in any browser:

```bash
# Linux / WSL
xdg-open demo/ui_preview.html

# macOS
open demo/ui_preview.html

# Windows (from WSL)
explorer.exe demo/ui_preview.html

# or just double-click the file
```

Four annotated scenes, switchable from the top-right toolbar:

1. **Fresh start** — the blank landing page with sidebar stats.
2. **Mid-conversation** — an RCA answer citing a `[feedback_runbook]` precedent.
3. **Feedback widget open** — the three-button rating UI.
4. **SN posting** — dry-run preview + post controls.

No backend, no Python, no Streamlit. Just the visual.

## Option 2 — interactive Streamlit demo (~1 minute first time)

Click-through the real app with stubbed LLM + retrieval:

```bash
bash demo/start_demo.sh
# → installs streamlit if needed, opens http://localhost:8502
```

What's stubbed:
- LLM → returns a canned RCA after a 1 s "thinking" delay
- Retrieval → hand-crafted chunks including a `feedback_runbook` precedent
- ChromaDB counts → fake numbers (see `_fake_collection_stats` in `demo_ui.py`)
- ServiceNow posting → logs the call, no network

What's **real**:
- The feedback rating widget, form for corrections, verdict persistence
  (written to `demo/_demo_logs/feedback/`)
- The audit trail (written to `demo/_demo_logs/audit/`)
- The sidebar panels (index stats, runbook progress)
- The SN dry-run preview

Try this sequence to exercise the full loop:

1. Ask: *"Why did FIN_DAILY_BATCH fail overnight on INC0012345?"*
2. Click **✓ Spot-on** — feedback is recorded to `demo/_demo_logs/feedback/...jsonl`
3. Expand **📤 Post this RCA to ServiceNow** → click **Dry-run**
4. Clear chat, ask the same question again → the runbook stats in the
   sidebar show your verdict count going up

All feedback written during the demo stays in `demo/_demo_logs/` and does
not touch the real `logs/` directory, so you can throw it away freely.

## Cleanup

```bash
rm -rf demo/_demo_logs
```
