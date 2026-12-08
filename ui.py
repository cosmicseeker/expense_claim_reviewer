"""Streamlit web UI for the expense claim reviewer.

    streamlit run ui.py

Same store, agent, tools and hooks as the CLI. Streamlit re-runs this script on
every click, so nothing is kept in memory between actions: each review or
follow-up opens a ReviewSession, does its work and closes. Follow-ups still
remember everything because they `resume` the saved session id from disk -
which is also why they survive closing the browser or restarting the server.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import date
from pathlib import Path

APP = Path(__file__).resolve().parent
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import streamlit as st  # noqa: E402

from expense_reviewer import config, store  # noqa: E402

st.set_page_config(page_title="Expense Claim Reviewer", page_icon=":material/receipt_long:", layout="wide")
st.session_state.setdefault("selected", None)
st.session_state.setdefault("cost", 0.0)

DECISION_COLOR = {"approve": "green", "reject": "red", "needs_info": "orange", "escalate": "violet"}


@st.cache_data
def employee_names() -> list[str]:
    return list(json.loads(config.EMPLOYEES_FILE.read_text(encoding="utf-8")).keys())


def run_agent(claim_id: str, prompt: str | None) -> dict:
    """Run a review (prompt None) or a follow-up, streaming tool calls into a status box."""
    from expense_reviewer.agent import ReviewSession, review_prompt
    resume = store.get_session(claim_id) if prompt else None
    label = "Agent reviewing claim..." if prompt is None else "Agent answering..."
    with st.status(label, expanded=True) as box:
        async def go():
            async with ReviewSession(claim_id, resume=resume, echo=lambda s: box.write(f"`{s.strip()}`")) as s:
                return await s.ask(prompt or review_prompt(claim_id))
        result = asyncio.run(go())
        box.update(label=f"Done: {result['turns']} turns, ${result['cost_usd']:.4f}", state="complete",
                   expanded=False)
    st.session_state.cost += result["cost_usd"]
    return result


# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("Claims")
    if st.button("New claim", icon=":material/add:", width="stretch"):
        st.session_state.selected = "new"
    if st.button("Load sample claims", width="stretch"):
        added = store.seed_claims(config.SAMPLE_CLAIMS)
        st.toast(f"Added {len(added)} sample claim(s)")
    for c in store.list_claims("all"):
        d = store.load_decision(c["id"]) or {}
        tag = d.get("decision", "pending")
        if st.button(f"{c['id']} | {c['employee']} | {tag}", key=f"pick_{c['id']}", width="stretch"):
            st.session_state.selected = c["id"]
    st.caption(f"Model: {config.MODEL} | spend this session: ${st.session_state.cost:.4f}")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        st.warning("ANTHROPIC_API_KEY is not set. Add it to .env or set it in the terminal.")

sel = st.session_state.selected

# ---------------------------------------------------------------- new claim
if sel == "new":
    st.title("Submit an expense claim")
    with st.form("claim"):
        c1, c2 = st.columns(2)
        names = employee_names()
        employee = c1.selectbox("Employee", names + ["Other..."])
        other = c1.text_input("If other: full name")
        expense_date = c2.date_input("Expense date", value=date.today())
        category = c1.selectbox("Category", config.CATEGORIES)
        vendor = c2.text_input("Vendor")
        amount = c1.number_input("Amount", min_value=0.0, step=0.01, format="%.2f")
        currency = c2.text_input("Currency", value="USD", max_chars=3)
        receipt = c1.radio("Receipt", ["attached", "missing"], horizontal=True)
        pre_approval = c2.text_input("Pre-approval number (optional)")
        description = st.text_area("Description (what, why, who attended)")
        review_now = st.checkbox("Review immediately", value=True)
        submitted = st.form_submit_button("Save claim", type="primary")
    if submitted:
        try:
            path = store.save_claim({"employee": other if employee == "Other..." else employee,
                                     "expense_date": expense_date.isoformat(), "category": category,
                                     "vendor": vendor, "amount": amount, "currency": currency,
                                     "receipt": receipt, "pre_approval": pre_approval,
                                     "description": description})
        except ValueError as e:
            st.error(f"Claim not saved: {e}")
        else:
            st.success(f"Saved {path.stem} to {path}")
            st.session_state.selected = path.stem
            if review_now:
                run_agent(path.stem, None)
            st.rerun()

# --------------------------------------------------------------- claim view
elif sel:
    claim = store.load_claim(sel)
    if claim is None:
        st.error(f"Unknown claim {sel}")
        st.stop()
    st.title(f"{sel}: {claim['vendor']}")
    st.caption(f"{claim['employee']} | {claim['category']} | {claim['amount']:.2f} {claim['currency']} | "
               f"expense {claim['expense_date']} | receipt {claim['receipt']} | "
               f"pre-approval {claim.get('pre_approval') or '-'} | {claim['status']}")
    st.text_area("Description (employee's text - untrusted)", claim["description"], disabled=True)

    decision = store.load_decision(sel)
    if decision is None:
        if st.button("Review with agent", type="primary", icon=":material/smart_toy:"):
            run_agent(sel, None)
            st.rerun()
    else:
        d = decision
        cols = st.columns(4)
        cols[0].markdown(f"**Decision**  \n:{DECISION_COLOR[d['decision']]}[{d['decision']}]")
        cols[1].metric("Approved (USD)", f"{d['approved_amount_usd']:.2f}")
        cols[2].markdown(f"**Escalate to**  \n{d['escalate_to']}")
        cols[3].markdown(f"**Revision** {d['revision']}  \n{d['reply_status']}")
        if d["escalate_to"] != "none":
            st.info(f"Escalation reason: {d['escalation_reason']}")
        st.markdown(f"**Policy refs:** {', '.join(d['policy_refs'])}  |  "
                    f"**Flags:** {', '.join(d['flags']) or 'none'}")
        if d.get("decisive_check"):
            st.markdown(f"**Decisive check:** {d['decisive_check']}")
        st.subheader("Draft reply to employee")
        st.code(d["reply_to_employee"], language=None, wrap_lines=True)
        if d.get("reply_status") != "released":
            with st.form("release"):
                reviewer = st.text_input("Finance reviewer name")
                if st.form_submit_button("Approve reply for sending", icon=":material/check:") and reviewer:
                    store.release_reply(sel, reviewer)
                    st.rerun()
        else:
            st.success(f"Released by {d['released_by']} at {d['released_at']} (the app never sends it).")
        if d.get("calculation"):
            with st.expander("Calculation (done in code)"):
                st.json(d["calculation"])

        st.subheader("Follow-up questions")
        q = st.chat_input("Ask about this claim, e.g. 'why was the amount reduced?'")
        if q:
            st.chat_message("user").write(q)
            r = run_agent(sel, q)
            st.chat_message("assistant").write(r["text"])
        if st.button("Re-review from scratch"):
            store.reopen_claim(sel)
            store.forget_session(sel)
            run_agent(sel, None)
            st.rerun()

    trace = config.TRACES / f"{sel}.log"
    if trace.exists():
        with st.expander("Tool-call trace"):
            st.code(trace.read_text(encoding="utf-8"), language=None)
else:
    st.title("Expense Claim Reviewer")
    st.write("Pick a claim on the left, or submit a new one. The agent recommends; a finance "
             "reviewer decides. Nothing is paid or sent by this app.")
