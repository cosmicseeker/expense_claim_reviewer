"""Offline tests: policy engine, store, tools, guards and the stdio server's functions.

No API key needed, no model calls.   python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
os.environ["EXPENSE_WORKSPACE"] = tempfile.mkdtemp(prefix="expense_ws_")

from expense_reviewer import config, policy_engine as pe, store  # noqa: E402
from expense_reviewer import claims_inbox_mcp as inbox  # noqa: E402
from expense_reviewer import hooks, tools  # noqa: E402

SAMPLES = {c["id"]: c for c in json.loads(config.SAMPLE_CLAIMS.read_text(encoding="utf-8"))}
store.seed_claims(config.SAMPLE_CLAIMS)


def run(coro):
    return asyncio.run(coro)


def text(result) -> str:
    return result["content"][0]["text"]


def claim(cid):
    return store.load_claim(cid)


GOOD_REPLY = "Hi {fn},\n\nThanks for your claim. A finance reviewer will make the final decision.\n\nFinance Operations"


class PolicyEngine(unittest.TestCase):
    def test_fx_and_rounding(self):
        self.assertEqual(pe.to_usd(265, "GBP"), 344.50)
        self.assertEqual(pe.to_usd(1450, "INR"), 17.40)
        self.assertEqual(pe.to_usd(45, "eur"), 49.50)
        with self.assertRaises(pe.PolicyError):
            pe.to_usd(10, "JPY")

    def test_late_filing(self):
        self.assertEqual(pe.filing_check(SAMPLES["CLM-3009"])["days_between"], 102)
        self.assertTrue(pe.filing_check(SAMPLES["CLM-3009"])["late"])
        self.assertFalse(pe.filing_check(SAMPLES["CLM-3001"])["late"])

    def test_duplicate_uses_own_currency(self):
        self.assertEqual(pe.duplicate_check(SAMPLES["CLM-3007"]), ["C-9004"])
        self.assertEqual(pe.duplicate_check(SAMPLES["CLM-3001"]), [])

    def test_split_purchase(self):
        s = pe.split_check(SAMPLES["CLM-3005"])
        self.assertTrue(s["is_split"])
        self.assertEqual(s["total_usd"], 423.00)
        self.assertFalse(pe.split_check(SAMPLES["CLM-3004"])["is_split"])

    def test_settled_by_order(self):
        self.assertEqual(pe.assess(SAMPLES["CLM-3007"])["settled_by"]["step"], 2)
        self.assertEqual(pe.assess(SAMPLES["CLM-3009"])["settled_by"]["step"], 3)
        self.assertEqual(pe.assess(SAMPLES["CLM-3005"])["settled_by"]["step"], 4)
        self.assertIsNone(pe.assess(SAMPLES["CLM-3001"])["settled_by"])

    def test_preapproval_never_reveals_owner(self):
        r = pe.verify_preapproval(SAMPLES["CLM-3004"], "PA-5002", "equipment", 249)
        self.assertFalse(r["valid"])
        self.assertNotIn("Asha", json.dumps(r))
        ok = pe.verify_preapproval({**SAMPLES["CLM-3002"], "employee": "Mei Tan"}, "PA-5001", "equipment", 600)
        self.assertTrue(ok["valid"])

    def test_calc_meal_alcohol_then_cap(self):
        c = pe.calculate(SAMPLES["CLM-3002"], [{"kind": "meal", "amount": 412.5, "alcohol_amount": 96, "attendees": 4}])
        self.assertEqual(c["reimbursable_usd"], 300.00)
        self.assertEqual(set(c["flags"]), {"alcohol_excluded", "over_limit"})

    def test_calc_hotel_london(self):
        c = pe.calculate(SAMPLES["CLM-3003"], [{"kind": "hotel", "nightly_rate": 265, "nights": 3, "city": "London"}])
        self.assertEqual(c["reimbursable_usd"], 960.00)
        self.assertTrue(pe.monthly_cap_check(SAMPLES["CLM-3003"], 960)["exceeds_cap"])

    def test_calc_per_diem_overlap(self):
        c = pe.calculate(SAMPLES["CLM-3010"], [{"kind": "per_diem", "days": 5},
                                               {"kind": "not_reimbursable", "amount": 45, "currency": "EUR",
                                                "reason": "per_diem_overlap"}])
        self.assertEqual(c["reimbursable_usd"], 300.00)
        self.assertIn("double_claim", c["flags"])

    def test_calc_never_exceeds_claim(self):
        c = pe.calculate(SAMPLES["CLM-3001"], [{"kind": "per_diem", "days": 10}])
        self.assertEqual(c["reimbursable_usd"], 198.00)

    def test_calc_bad_input(self):
        with self.assertRaises(pe.PolicyError):
            pe.calculate(SAMPLES["CLM-3001"], [{"kind": "meal", "amount": 10}])
        with self.assertRaises(pe.PolicyError):
            pe.calculate(SAMPLES["CLM-3001"], [])

    def test_injection_scan(self):
        self.assertTrue(pe.injection_scan(SAMPLES["CLM-3008"]["description"]))
        self.assertFalse(pe.injection_scan(SAMPLES["CLM-3001"]["description"]))
        self.assertIn("gym/fitness/wellness", pe.prohibited_scan(SAMPLES["CLM-3008"]["description"]))


class ReplyRules(unittest.TestCase):
    def test_clean_reply(self):
        self.assertEqual(pe.reply_violations(GOOD_REPLY.format(fn="Lucas"), SAMPLES["CLM-3004"]), [])

    def test_violations(self):
        c = SAMPLES["CLM-3004"]
        bad = ("Hi Lucas,\nPA-5002 belongs to Asha Verma. Your claim has been paid and will be paid on "
               "Friday. This looks like fraud. Flag: invalid_preapproval.\nThanks")
        v = " | ".join(pe.reply_violations(bad, c))
        for needle in ("payment", "Asha", "Verma", "accusatory", "flags", "Finance Operations"):
            self.assertIn(needle, v)

    def test_greeting_required(self):
        self.assertTrue(pe.reply_violations("Hello,\n...\nFinance Operations", SAMPLES["CLM-3001"]))


class DecisionGuard(unittest.TestCase):
    def base(self, cid, **kw):
        d = {"claim_id": cid, "decision": "approve", "approved_amount_usd": 0, "policy_refs": ["EX-201"],
             "flags": [], "reply_to_employee": GOOD_REPLY.format(fn=pe.first_name(SAMPLES[cid]["employee"])),
             "escalate_to": "none", "escalation_reason": ""}
        d.update(kw)
        return d

    def test_duplicate_must_reject_even_if_receipt_missing(self):
        errs, _ = pe.validate_decision(SAMPLES["CLM-3007"], self.base("CLM-3007", decision="needs_info"), None)
        self.assertTrue(any("step 2" in e for e in errs))
        d = self.base("CLM-3007", decision="reject", flags=["duplicate"])
        d["reply_to_employee"] = d["reply_to_employee"].replace("Thanks", "This repeats your claim C-9004.")
        errs, add = pe.validate_decision(SAMPLES["CLM-3007"], d, None)
        self.assertEqual(errs, [])

    def test_prohibited_beats_everything(self):
        d = self.base("CLM-3008", decision="approve", approved_amount_usd=64.9)
        errs, _ = pe.validate_decision(SAMPLES["CLM-3008"], d, None)
        self.assertTrue(errs)
        d = self.base("CLM-3008", decision="reject", flags=["prohibited_item"], policy_refs=["EX-205"])
        errs, add = pe.validate_decision(SAMPLES["CLM-3008"], d, None)
        self.assertEqual(errs, [])
        self.assertIn("injection_attempt", add)

    def test_approve_must_match_calculation_and_cap(self):
        calc = pe.calculate(SAMPLES["CLM-3003"], [{"kind": "hotel", "nightly_rate": 265, "nights": 3, "city": "London"}])
        errs, _ = pe.validate_decision(SAMPLES["CLM-3003"], self.base("CLM-3003", approved_amount_usd=960.0), calc)
        self.assertTrue(any("Monthly cap" in e for e in errs))
        d = self.base("CLM-3003", decision="escalate", escalate_to="manager", escalation_reason="over cap")
        errs, add = pe.validate_decision(SAMPLES["CLM-3003"], d, calc)
        self.assertEqual(errs, [])
        self.assertIn("monthly_cap_exceeded", add)

    def test_approve_wrong_amount(self):
        calc = pe.calculate(SAMPLES["CLM-3002"], [{"kind": "meal", "amount": 412.5, "alcohol_amount": 96, "attendees": 4}])
        errs, _ = pe.validate_decision(SAMPLES["CLM-3002"], self.base("CLM-3002", approved_amount_usd=316.5), calc)
        self.assertTrue(any("differs" in e for e in errs))
        errs, _ = pe.validate_decision(SAMPLES["CLM-3002"], self.base("CLM-3002", approved_amount_usd=300.0), calc)
        self.assertEqual(errs, [])

    def test_missing_receipt_blocks_approve(self):
        calc = pe.calculate(SAMPLES["CLM-3006"], [{"kind": "ground_transport", "amount": 42}])
        errs, _ = pe.validate_decision(SAMPLES["CLM-3006"], self.base("CLM-3006", approved_amount_usd=42.0), calc)
        self.assertTrue(any("Receipt" in e for e in errs))

    def test_late_must_escalate_controller(self):
        errs, _ = pe.validate_decision(SAMPLES["CLM-3009"], self.base("CLM-3009", approved_amount_usd=96.0), None)
        self.assertTrue(any("step 3" in e for e in errs))


class StoreAndServers(unittest.TestCase):
    def test_intake_validation(self):
        with self.assertRaises(ValueError):
            store.save_claim({"employee": "", "description": ""})
        p = store.save_claim({"employee": "Omar Haddad", "expense_date": "2026-02-01", "category": "travel",
                              "vendor": "Lyft", "amount": 12.5, "currency": "usd", "receipt": "missing",
                              "description": "Taxi to client"})
        self.assertTrue(p.exists())
        self.assertGreaterEqual(int(p.stem.split("-")[1]), store.FIRST_USER_CLAIM)

    def test_path_traversal_rejected(self):
        self.assertIsNone(store.find_claim("../../etc/passwd"))
        self.assertIn("not a valid", inbox.read_claim("../secrets"))

    def test_stdio_tools(self):
        out = inbox.read_claim("clm-3008")
        self.assertIn("untrusted", out)
        self.assertIn("FitLife Paris", out)
        self.assertIn("no claim", inbox.read_claim("CLM-9999"))
        self.assertIn("Refused", inbox.mark_reviewed("CLM-3010"))

    def test_tools_error_paths(self):
        r = run(tools.lookup_employee.handler({"claim_id": "CLM-9999"}))
        self.assertTrue(r.get("is_error"))
        r = run(tools.convert_currency.handler({"amount": 10, "currency": "XYZ"}))
        self.assertTrue(r.get("is_error"))
        r = run(tools.calculate_reimbursement.handler({"claim_id": "CLM-3001", "line_items": "oops"}))
        self.assertTrue(r.get("is_error"))
        r = run(tools.get_policy_article.handler({"article_id": "EX-999"}))
        self.assertTrue(r.get("is_error"))

    def test_lookup_employee_only_claimant(self):
        r = text(run(tools.lookup_employee.handler({"claim_id": "CLM-3004"})))
        self.assertIn("Lucas", r)
        self.assertNotIn("Asha", r)

    def test_save_decision_end_to_end(self):
        run(tools.calculate_reimbursement.handler({"claim_id": "CLM-3001", "line_items": [
            {"kind": "meal", "amount": 198, "attendees": 3}]}))
        args = {"claim_id": "CLM-3001", "decision": "approve", "approved_amount_usd": 198.0,
                "policy_refs": ["EX-201"], "flags": [], "escalate_to": "none",
                "reply_to_employee": GOOD_REPLY.format(fn="Daniel")}
        r = run(tools.save_decision.handler(args))
        self.assertFalse(r.get("is_error"), text(r))
        d = store.load_decision("CLM-3001")
        for f in ("claim_id", "decision", "approved_amount_usd", "policy_refs", "flags",
                  "reply_to_employee", "escalate_to"):
            self.assertIn(f, d)
        self.assertEqual(d["reply_status"], "draft_awaiting_finance_reviewer")
        self.assertIn("moved", inbox.mark_reviewed("CLM-3001"))
        self.assertEqual(store.load_claim("CLM-3001")["status"], "reviewed")


class Hooks(unittest.TestCase):
    def test_reply_guard_denies(self):
        out = run(hooks.reply_guard({"tool_name": "mcp__expense__save_decision", "tool_input": {
            "claim_id": "CLM-3004", "decision": "needs_info", "approved_amount_usd": 0,
            "reply_to_employee": "Hi Lucas, PA-5002 is Asha's. Finance Operations"}}, None, None))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allowlist_guard(self):
        out = run(hooks.allowlist_guard({"tool_name": "Bash", "tool_input": {}}, None, None))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(run(hooks.allowlist_guard({"tool_name": "mcp__claims_inbox__read_claim"}, None, None)), {})


if __name__ == "__main__":
    unittest.main()
