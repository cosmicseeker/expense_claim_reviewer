"""Command-line front end.

    python -m expense_reviewer submit                 # interactive intake form (R1)
    python -m expense_reviewer seed                   # load data/claims.json into the inbox
    python -m expense_reviewer list
    python -m expense_reviewer review CLM-3001        # agent loop (R2); add --chat for follow-ups
    python -m expense_reviewer review --all           # batch mode + summary table with cost
    python -m expense_reviewer ask CLM-3001 "why was the amount reduced?"   # one follow-up (R3)
    python -m expense_reviewer chat CLM-3001          # interactive follow-ups (resumes after restart)
    python -m expense_reviewer show CLM-3001
    python -m expense_reviewer trace CLM-3001         # every tool call the agent made
    python -m expense_reviewer release CLM-3001 --reviewer "A. Person"   # human releases the reply
    python -m expense_reviewer export                 # copy decisions to results/
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
from typing import Any

from . import config, store

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _need_key() -> None:
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_USE_BEDROCK")
            or os.environ.get("CLAUDE_CODE_USE_VERTEX")):
        sys.exit("ANTHROPIC_API_KEY is not set. Add it to .env or set it in the terminal.")


def _known_claim(claim_id: str) -> str:
    cid = claim_id.strip().upper()
    if store.load_claim(cid) is None:
        sys.exit(f"Unknown claim id {claim_id!r}. Run `list` to see the claims on disk.")
    return cid


def print_decision(claim_id: str) -> None:
    d = store.load_decision(claim_id)
    if d is None:
        print(f"No decision saved for {claim_id} yet.")
        return
    esc = d["escalate_to"] + (f"  ({d['escalation_reason']})" if d["escalate_to"] != "none" else "")
    print(f"\n=== Decision for {claim_id} (revision {d['revision']}, {d['reply_status']}) ===")
    print(f"  decision            : {d['decision']}")
    print(f"  approved_amount_usd : {d['approved_amount_usd']:.2f}")
    print(f"  escalate_to         : {esc}")
    print(f"  policy_refs         : {', '.join(d['policy_refs'])}")
    print(f"  flags               : {', '.join(d['flags']) or '-'}")
    if d.get("decisive_check"):
        print(f"  decisive check      : {d['decisive_check']}")
    print("\n--- draft reply to employee (not sent; a finance reviewer decides) ---")
    print(d["reply_to_employee"])
    print("-" * 70)


# ================================================================= commands

def _prompt(label: str, default: str = "") -> str:
    v = input(f"{label}{f' [{default}]' if default else ''}: ").strip()
    return v or default


def cmd_submit(a: argparse.Namespace) -> None:
    fields: dict[str, Any] = {"employee": a.employee, "expense_date": a.date, "category": a.category,
                              "vendor": a.vendor, "amount": a.amount, "currency": a.currency,
                              "receipt": a.receipt, "pre_approval": a.pre_approval,
                              "description": a.description}
    if a.description is None:   # interactive form
        print("New expense claim (Ctrl+C to cancel)")
        fields["employee"] = _prompt("Employee full name", a.employee or "")
        fields["expense_date"] = _prompt("Expense date (YYYY-MM-DD)", a.date or "")
        fields["category"] = _prompt(f"Category {config.CATEGORIES}", a.category or "")
        fields["vendor"] = _prompt("Vendor", a.vendor or "")
        fields["amount"] = _prompt("Amount", str(a.amount or ""))
        fields["currency"] = _prompt("Currency", a.currency or "USD")
        fields["receipt"] = _prompt("Receipt attached? (attached/missing)", a.receipt or "attached")
        fields["pre_approval"] = _prompt("Pre-approval number (optional)", a.pre_approval or "")
        fields["description"] = _prompt("Description")
    try:
        path = store.save_claim(fields)
    except ValueError as e:
        sys.exit(f"Claim not saved: {e}")
    cid = path.stem
    print(f"Saved {cid} -> {path}")
    if a.review:
        cmd_review(argparse.Namespace(claim_id=cid, all=False, force=False, chat=a.chat, quiet=False))


def cmd_seed(a: argparse.Namespace) -> None:
    source = config.HELDOUT_CLAIMS if a.heldout else config.SAMPLE_CLAIMS
    added = store.seed_claims(source, a.ids or None)
    print(f"Added {len(added)} claim(s) from {source.name}: {', '.join(added) or '(none new)'}")


def cmd_list(a: argparse.Namespace) -> None:
    claims = store.list_claims("all")
    if not claims:
        print("No claims yet. Use `submit` or `seed`.")
        return
    print(f"{'ID':<10} {'STATUS':<9} {'EMPLOYEE':<16} {'AMOUNT':>12}  {'DECISION':<11} VENDOR")
    for c in claims:
        d = store.load_decision(c["id"]) or {}
        print(f"{c['id']:<10} {c['status']:<9} {c['employee'][:16]:<16} "
              f"{c['amount']:>8.2f} {c['currency']:<3}  {d.get('decision', '-'):<11} {c['vendor']}")


async def _review_one(cid: str, force: bool, quiet: bool) -> dict[str, Any]:
    from .agent import review_claim
    if force:
        store.reopen_claim(cid)
        store.forget_session(cid)
    print(f"\n>>> Reviewing {cid} (model {config.MODEL})")
    summary = await review_claim(cid, verbose=not quiet)
    print(f"<<< {cid}: {summary['subtype']}, {summary['turns']} turns, "
          f"${summary['cost_usd']:.4f}, tools: {len(summary['tools'])}")
    return summary


def cmd_review(a: argparse.Namespace) -> None:
    _need_key()
    if a.all:
        ids = [c["id"] for c in store.list_claims("pending")]
        if not ids:
            print("Inbox is empty.")
            return
        rows, total = [], 0.0
        for cid in ids:
            try:
                s = asyncio.run(_review_one(cid, False, a.quiet))
                total += s["cost_usd"]
                rows.append((cid, s))
            except Exception as e:   # one bad claim must not stop the batch
                print(f"!!! {cid} failed: {e}")
                rows.append((cid, {"subtype": f"failed: {e}", "cost_usd": 0, "turns": 0}))
        print(f"\n{'CLAIM':<10} {'DECISION':<11} {'USD':>9}  {'ESCALATE':<19} {'TURNS':>5} {'COST':>8}  FLAGS")
        for cid, s in rows:
            d = store.load_decision(cid) or {}
            print(f"{cid:<10} {d.get('decision', '-'):<11} {d.get('approved_amount_usd', 0):>9.2f}  "
                  f"{d.get('escalate_to', '-'):<19} {s.get('turns', 0):>5} ${s.get('cost_usd', 0):>7.4f}  "
                  f"{', '.join(d.get('flags', []))}")
        print(f"Total cost: ${total:.4f} for {len(rows)} claims "
              f"(avg ${total / max(len(rows), 1):.4f})")
        return
    if not a.claim_id:
        sys.exit("Give a claim id or --all.")
    cid = _known_claim(a.claim_id)
    if store.load_decision(cid) and not a.force:
        print(f"{cid} already has a decision; use `ask`/`chat` for follow-ups or --force to re-review.")
        print_decision(cid)
        return
    summary = asyncio.run(_review_one(cid, a.force, a.quiet))
    print(f"\nAgent summary:\n{summary['text']}")
    print_decision(cid)
    if a.chat:
        asyncio.run(_chat(cid))


async def _followup(cid: str, questions: list[str]) -> None:
    from .agent import ReviewSession
    sid = store.get_session(cid)
    if sid is None:
        sys.exit(f"{cid} has not been reviewed yet (no saved session). Run `review {cid}` first.")
    print(f"(resuming saved session {sid[:8]}... for {cid})")
    before = (store.load_decision(cid) or {}).get("revision")
    async with ReviewSession(cid, resume=sid) as s:
        for q in questions:
            print(f"\nreviewer> {q}")
            r = await s.ask(q)
            print(f"\nagent> {r['text']}\n   ({r['turns']} turns, ${r['cost_usd']:.4f})")
    after = (store.load_decision(cid) or {}).get("revision")
    if after != before:
        print(f"\nDecision updated (revision {before} -> {after}):")
        print_decision(cid)


async def _chat(cid: str) -> None:
    from .agent import ReviewSession
    sid = store.get_session(cid)
    if sid is None:
        sys.exit(f"{cid} has not been reviewed yet. Run `review {cid}` first.")
    print(f"Follow-up chat about {cid} (session {sid[:8]}...). Empty line or 'exit' to quit.")
    async with ReviewSession(cid, resume=sid) as s:
        while True:
            try:
                q = input("\nreviewer> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if q.lower() in ("", "exit", "quit"):
                break
            before = (store.load_decision(cid) or {}).get("revision")
            r = await s.ask(q)
            print(f"\nagent> {r['text']}\n   ({r['turns']} turns, ${r['cost_usd']:.4f})")
            if (store.load_decision(cid) or {}).get("revision") != before:
                print_decision(cid)


def cmd_ask(a: argparse.Namespace) -> None:
    _need_key()
    asyncio.run(_followup(_known_claim(a.claim_id), [" ".join(a.question)]))


def cmd_chat(a: argparse.Namespace) -> None:
    _need_key()
    asyncio.run(_chat(_known_claim(a.claim_id)))


def cmd_show(a: argparse.Namespace) -> None:
    cid = _known_claim(a.claim_id)
    print(json.dumps(store.load_claim(cid), indent=2))
    print_decision(cid)


def cmd_trace(a: argparse.Namespace) -> None:
    cid = _known_claim(a.claim_id)
    path = config.TRACES / f"{cid}.log"
    print(path.read_text(encoding="utf-8") if path.exists() else f"No trace for {cid} yet.")


def cmd_release(a: argparse.Namespace) -> None:
    cid = _known_claim(a.claim_id)
    try:
        d = store.release_reply(cid, a.reviewer)
    except FileNotFoundError as e:
        sys.exit(str(e))
    print(f"Reply for {cid} released by {d['released_by']} at {d['released_at']}. "
          "(The app never sends it; Finance Operations does.)")


def cmd_export(a: argparse.Namespace) -> None:
    config.RESULTS_DIR.mkdir(exist_ok=True)
    n = 0
    for p in sorted(config.OUTBOX.glob("CLM-*")):
        if a.ids and p.name.split(".")[0] not in a.ids:
            continue
        shutil.copy2(p, config.RESULTS_DIR / p.name)
        n += 1
    print(f"Copied {n} file(s) to {config.RESULTS_DIR}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m expense_reviewer", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("submit", help="enter a new claim (saved to inbox/)")
    s.add_argument("--employee"); s.add_argument("--date"); s.add_argument("--category")
    s.add_argument("--vendor"); s.add_argument("--amount", type=float); s.add_argument("--currency")
    s.add_argument("--receipt", choices=["attached", "missing"]); s.add_argument("--pre-approval")
    s.add_argument("--description", help="omit to use the interactive form")
    s.add_argument("--review", action="store_true", help="review immediately after saving")
    s.add_argument("--chat", action="store_true", help="with --review: stay for follow-ups")
    s.set_defaults(fn=cmd_submit)

    s = sub.add_parser("seed", help="load sample claims into the inbox")
    s.add_argument("ids", nargs="*"); s.add_argument("--heldout", action="store_true",
                                                    help="load data/heldout_claims.json instead")
    s.set_defaults(fn=cmd_seed)

    sub.add_parser("list", help="list claims and decisions").set_defaults(fn=cmd_list)

    s = sub.add_parser("review", help="run the agent on a claim (or --all)")
    s.add_argument("claim_id", nargs="?"); s.add_argument("--all", action="store_true")
    s.add_argument("--force", action="store_true", help="re-review from scratch")
    s.add_argument("--chat", action="store_true", help="stay for follow-up questions")
    s.add_argument("--quiet", action="store_true", help="hide the live tool-call trace")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("ask", help="one follow-up question about a reviewed claim")
    s.add_argument("claim_id"); s.add_argument("question", nargs="+"); s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("chat", help="interactive follow-ups (works after restart)")
    s.add_argument("claim_id"); s.set_defaults(fn=cmd_chat)

    for name, fn in (("show", cmd_show), ("trace", cmd_trace)):
        s = sub.add_parser(name); s.add_argument("claim_id"); s.set_defaults(fn=fn)

    s = sub.add_parser("release", help="a finance reviewer approves the draft reply")
    s.add_argument("claim_id"); s.add_argument("--reviewer", required=True); s.set_defaults(fn=cmd_release)

    s = sub.add_parser("export", help="copy outbox decisions to results/")
    s.add_argument("ids", nargs="*"); s.set_defaults(fn=cmd_export)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
