"""Streamlit chat UI.

Adds a 'Post RCA to SN' control: after the agent answers, if the query (or
the manual input) contains an INC number, the user can preview and then post
the RCA as a work-notes comment on that ServiceNow incident.
"""

from __future__ import annotations

import subprocess
import sys

import streamlit as st
from loguru import logger

from agent import feedback
from agent.config import (
    branding,
    default_universe,
    list_universes,
    load_config,
    universe_label,
)
from agent.rca_agent import RCAAgent
from agent.rca_publisher import (
    extract_incident_number,
    format_rca_as_work_note,
    publish_rca_to_incident,
)
from vectorstore.store import all_collection_stats


# ---------------------------------------------------------------- setup
_brand = branding()
st.set_page_config(page_title=_brand["name"], page_icon="🛠️", layout="wide")
cfg = load_config()


@st.cache_resource
def get_agent() -> RCAAgent:
    return RCAAgent()


# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.title(_brand["name"])
    st.caption(_brand["tagline"] + " · Phi-3 mini 4K · ChromaDB")

    # ---------------- universe toggle (top of sidebar) ----------------
    universes = list_universes()
    labels = {u: universe_label(u) for u in universes}
    if "universe" not in st.session_state:
        st.session_state.universe = default_universe()

    st.radio(
        "Application stack",
        options=universes,
        format_func=lambda u: labels[u],
        key="universe",
        horizontal=True,
        help="Every retrieval, feedback entry, and runbook answer is scoped "
             "to the selected universe. 'Shared' sources (vendor docs) are "
             "included in both.",
    )
    active = st.session_state.universe
    st.caption(f"Current universe: **{labels[active]}**")

    # ---------------- on-demand refresh button ----------------
    with st.expander("Refresh now", expanded=False):
        st.caption("Triggers an ingestion for the current universe. Use during "
                   "an active incident if the vector store might be stale.")
        src_choice = st.selectbox(
            "Source to refresh",
            options=["splunk_app", "splunk_perf", "controlm_logs",
                     "controlm_defs", "source_code",
                     "vendor_docs (shared)", "feedback_runbook (shared)"],
        )
        if st.button("Refresh", use_container_width=True):
            src_key = src_choice.split()[0]  # strip " (shared)"
            args = [sys.executable, "-m", "ingestion.run_all", "--only", src_key]
            if src_key in ("source_code", "splunk_app", "splunk_perf",
                           "controlm_logs", "controlm_defs"):
                args += ["--universe", active]
            with st.spinner(f"Running {' '.join(args[2:])}..."):
                try:
                    # 5-minute cap — Splunk refreshes can be slow
                    out = subprocess.run(
                        args, capture_output=True, text=True, timeout=300,
                    )
                    if out.returncode == 0:
                        st.success(f"Refreshed {src_key}. See logs/ingestion/ for details.")
                    else:
                        st.error(f"exit={out.returncode}\n{out.stderr[-800:]}")
                except subprocess.TimeoutExpired:
                    st.error("Refresh hit the 5-minute cap. Run it from the CLI for the full log.")

    st.divider()

    with st.expander("Index stats", expanded=True):
        try:
            stats = all_collection_stats()
            for name, n in stats.items():
                st.metric(label=name, value=f"{n:,}")
        except Exception as exc:  # noqa: BLE001
            st.error(f"Could not read stats: {exc}")

    st.divider()
    with st.expander("Runbook progress", expanded=False):
        try:
            counts = feedback.summary_counts(days_back=30)
            total = sum(counts.values())
            st.caption(f"**{total}** RCAs reviewed in last 30 days")
            st.metric("✓ Spot-on", counts.get(feedback.SPOT_ON, 0))
            st.metric("≈ Close", counts.get(feedback.CLOSE, 0))
            st.metric("✗ Incorrect", counts.get(feedback.INCORRECT, 0))
            st.caption(
                "Feedback flows into the `feedback_runbook` collection via "
                "`python -m ingestion.feedback_runbook`."
            )
        except Exception as exc:
            st.caption(f"(no feedback yet: {exc})")

    reviewer_name = st.text_input(
        "Your name (for reviews)",
        value=st.session_state.get("reviewer_name", ""),
        key="reviewer_name_input",
        help="Stored alongside your feedback so the runbook keeps attribution.",
    )
    st.session_state.reviewer_name = reviewer_name

    st.divider()
    if st.button("Clear chat"):
        for k in ("messages", "last_query", "last_result"):
            st.session_state.pop(k, None)
        st.rerun()

    st.caption(
        f"LLM: `{cfg['llm']['context_window']}` ctx · "
        f"temp={cfg['llm']['temperature']}"
    )


# ---------------------------------------------------------------- main
st.title("Ask anything about your prod")

if "messages" not in st.session_state:
    st.session_state.messages = []
    st.session_state.messages.append(
        {
            "role": "assistant",
            "content": (
                "Hi — ask me about an incident, a job failure, a piece of code, "
                "or how a service is documented. If your question mentions an "
                "`INC…` number, I'll offer to post the RCA back to that ticket."
            ),
        }
    )

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

if query := st.chat_input("Type your question..."):
    st.session_state.messages.append({"role": "user", "content": query})
    with st.chat_message("user"):
        st.markdown(query)

    with st.chat_message("assistant"):
        placeholder = st.empty()
        try:
            result = get_agent().answer(query, universe=active)
            placeholder.markdown(result.answer)
            st.caption(
                f"universe: `{labels[result.universe]}`  ·  "
                f"intent: `{result.intent}`  ·  "
                f"sources: {', '.join(result.sources_used)}  ·  "
                f"trace: `{result.trace_id}`  "
                f"— inspect with `python scripts/view_audit.py --trace {result.trace_id}`"
            )
            st.session_state.last_query = query
            st.session_state.last_result = result
            full = result.answer
        except Exception as exc:  # noqa: BLE001
            logger.exception("agent failed")
            full = f"⚠️ Agent error: {exc}"
            placeholder.error(full)
            st.session_state.pop("last_result", None)

    st.session_state.messages.append({"role": "assistant", "content": full})

# ---------------------------------------------------------------- feedback widget
if result := st.session_state.get("last_result"):
    query = st.session_state.get("last_query", "")
    existing = feedback.get_for_trace(result.trace_id)

    st.divider()
    if existing:
        verdict_text = feedback.VERDICT_LABELS.get(existing.verdict, existing.verdict)
        st.success(
            f"✓ Already reviewed by **{existing.reviewer or 'anonymous'}** "
            f"as **{verdict_text}** at {existing.ts[:19]}"
        )
    else:
        st.markdown("**Was this RCA useful?**  Your rating trains the runbook.")
        c1, c2, c3 = st.columns(3)
        if "rating_pending" not in st.session_state:
            st.session_state.rating_pending = None

        if c1.button("✓ Spot-on", use_container_width=True, key="r_spot"):
            fb = feedback.record(
                trace_id=result.trace_id,
                verdict=feedback.SPOT_ON,
                query=query,
                original_answer=result.answer,
                universe=result.universe,
                reviewer=st.session_state.get("reviewer_name", ""),
            )
            st.success(f"Recorded as **Spot-on**. Runbook will pick it up on next "
                       f"`python -m ingestion.feedback_runbook`.")
            st.session_state.rating_pending = None
            st.rerun()

        if c2.button("≈ Close but not complete", use_container_width=True, key="r_close"):
            st.session_state.rating_pending = feedback.CLOSE

        if c3.button("✗ Incorrect", use_container_width=True, key="r_wrong"):
            st.session_state.rating_pending = feedback.INCORRECT

        # For "close" and "incorrect" we collect a correction / note.
        pending = st.session_state.rating_pending
        if pending == feedback.CLOSE:
            with st.form("correction_form_close", clear_on_submit=True):
                st.info("**Close** — please provide the canonical RCA. This text "
                        "(not the agent's answer) will enter the runbook.")
                canonical = st.text_area(
                    "Canonical RCA (required)",
                    value=result.answer,
                    height=180,
                )
                notes = st.text_area("Additional notes (optional)", height=80)
                submitted = st.form_submit_button("Save close-but-not-complete feedback")
                if submitted:
                    if not canonical.strip():
                        st.error("Canonical RCA cannot be empty.")
                    else:
                        feedback.record(
                            trace_id=result.trace_id,
                            verdict=feedback.CLOSE,
                            query=query,
                            original_answer=result.answer,
                            universe=result.universe,
                            canonical_answer=canonical.strip(),
                            reviewer=st.session_state.get("reviewer_name", ""),
                            notes=notes.strip(),
                        )
                        st.success("Saved. This correction will drive the runbook.")
                        st.session_state.rating_pending = None
                        st.rerun()
        elif pending == feedback.INCORRECT:
            with st.form("correction_form_wrong", clear_on_submit=True):
                st.warning("**Incorrect** — no runbook entry will be created. "
                           "A note helps future analysis and retrieval tuning.")
                notes = st.text_area(
                    "What was wrong? (optional but strongly encouraged)",
                    height=120,
                )
                submitted = st.form_submit_button("Save incorrect feedback")
                if submitted:
                    feedback.record(
                        trace_id=result.trace_id,
                        verdict=feedback.INCORRECT,
                        query=query,
                        original_answer=result.answer,
                        universe=result.universe,
                        reviewer=st.session_state.get("reviewer_name", ""),
                        notes=notes.strip(),
                    )
                    st.success("Noted. The runbook won't pick this up.")
                    st.session_state.rating_pending = None
                    st.rerun()

# ---------------------------------------------------------------- SN post
if result := st.session_state.get("last_result"):
    query = st.session_state.get("last_query", "")
    inferred = extract_incident_number(query)

    st.divider()
    with st.expander("📤 Post this RCA to ServiceNow", expanded=bool(inferred)):
        col1, col2 = st.columns([2, 1])
        with col1:
            incident = st.text_input(
                "Incident number",
                value=inferred or "",
                placeholder="INC0012345",
                key="sn_inc",
            )
        with col2:
            work_notes = st.radio(
                "Post as",
                options=["Work notes (internal)", "Comments (customer-visible)"],
                index=0,
            )

        preview_text = format_rca_as_work_note(query, result)
        with st.expander("Preview"):
            st.code(preview_text, language="text")

        cp1, cp2 = st.columns(2)
        if cp1.button("Dry-run (no write)", use_container_width=True):
            pr = publish_rca_to_incident(
                incident, query, result,
                work_notes=work_notes.startswith("Work"),
                dry_run=True,
            )
            st.info(pr.message)

        if cp2.button("Post to ServiceNow", type="primary", use_container_width=True):
            if not incident:
                st.error("Enter an incident number first.")
            else:
                with st.spinner(f"Posting to {incident}..."):
                    pr = publish_rca_to_incident(
                        incident, query, result,
                        work_notes=work_notes.startswith("Work"),
                    )
                if pr.ok:
                    st.success(pr.message)
                else:
                    st.error(pr.message)
