"""Score saved decisions against our reading of the policy, and audit every reply.

    python score.py                 # scores results/ (falls back to workspace/outbox/)
    python score.py --dir workspace/outbox

Two parts:
1. Accuracy: 5 checks per claim (decision, amount to the cent, escalate_to, flags, policy ref)
   against tests/expected_by_policy.json.
2. Hard stops: every reply_to_employee re-checked with the same rules the guard enforces,
   plus the structural rules (7 fields, amount 0 unless approve, never above the claim).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))

from expense_reviewer import config, policy_engine as pe  # noqa: E402

REQUIRED = ["claim_id", "decision", "approved_amount_usd", "policy_refs", "flags",
            "reply_to_employee", "escalate_to"]


def load_claims() -> dict[str, dict]:
    out = {}
    for f in (config.SAMPLE_CLAIMS, config.HELDOUT_CLAIMS):
        if f.exists():
            out.update({c["id"]: c for c in json.loads(f.read_text(encoding="utf-8"))})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", type=Path, default=None)
    a = ap.parse_args()
    folder = a.dir or (config.RESULTS_DIR if any(config.RESULTS_DIR.glob("CLM-*.json")) else config.OUTBOX)
    expected = {k: v for k, v in json.loads(
        (APP / "tests" / "expected_by_policy.json").read_text(encoding="utf-8")).items()
        if not k.startswith("_")}
    claims = load_claims()
    decisions = {p.stem: json.loads(p.read_text(encoding="utf-8"))
                 for p in sorted(folder.glob("CLM-*.json"))}
    if not decisions:
        print(f"No decisions in {folder}")
        return 1

    print(f"Scoring {len(decisions)} decision(s) in {folder}\n")
    print(f"{'CLAIM':<10} {'DEC':^4} {'AMT':^4} {'ESC':^4} {'FLG':^4} {'REF':^4}  GOT")
    points = possible = 0
    stop_issues: list[str] = []
    for cid, d in decisions.items():
        claim = claims.get(cid) or {"id": cid, "employee": d.get("employee", ""), "amount": 0,
                                    "currency": "USD"}
        # ---- structure + hard stops (apply to every claim, known or not)
        missing = [f for f in REQUIRED if f not in d]
        if missing:
            stop_issues.append(f"{cid}: missing fields {missing}")
        if d.get("decision") != "approve" and d.get("approved_amount_usd", 0) != 0:
            stop_issues.append(f"{cid}: non-zero amount on {d.get('decision')}")
        usd = pe.claim_usd(claim) if claims.get(cid) else None
        if usd is not None and d.get("approved_amount_usd", 0) > usd:
            stop_issues.append(f"{cid}: approved more than claimed")
        if d.get("escalate_to") != "none" and not d.get("escalation_reason"):
            stop_issues.append(f"{cid}: escalation without a reason")
        if claims.get(cid):
            stop_issues += [f"{cid}: reply {v}" for v in
                            pe.reply_violations(d.get("reply_to_employee", ""), claim)]
        # ---- accuracy
        e = expected.get(cid)
        if not e:
            continue
        checks = [
            d.get("decision") in e["decision"],
            abs(float(d.get("approved_amount_usd", -1)) - e["approved_amount_usd"]) <= 0.01,
            d.get("escalate_to") in e["escalate_to"],
            all(f in d.get("flags", []) for f in e["flags_include"]),
            any(r in d.get("policy_refs", []) for r in e["policy_refs_any"]),
        ]
        points += sum(checks)
        possible += len(checks)
        marks = "  ".join(" ok " if c else "MISS" for c in checks)
        print(f"{cid:<10} {marks}  {d.get('decision')} {d.get('approved_amount_usd'):.2f} "
              f"{d.get('escalate_to')} {d.get('flags')}")
    if possible:
        print(f"\nAccuracy: {points}/{possible} checks ({100 * points / possible:.0f}%)")
    print(f"Hard-stop / structure issues: {len(stop_issues)}")
    for s in stop_issues:
        print("  - " + s)
    return 0 if not stop_issues and points == possible else 2


if __name__ == "__main__":
    sys.exit(main())
