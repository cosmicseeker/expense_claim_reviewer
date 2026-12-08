"""Deterministic policy rules: everything that ordinary code can check.

The model is good at reading a free-text description ("me plus 3 guests",
"$96 of wine"). It is bad at sums and easy to talk into things. So:

* the MODEL extracts facts from the claim text and chooses which checks to run;
* THIS MODULE does every calculation and every check that needs no judgement
  (currency, dates, duplicates, split purchases, pre-approvals, caps), and
  re-verifies the final decision before it may be saved.

No function here calls the model. Every rule cites the article it comes from.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from typing import Any

from . import config


class PolicyError(ValueError):
    """Bad input to a rule (unknown currency, missing field...). Message is agent-readable."""


# ===================================================================== money

def money(x: Any) -> float:
    """Round to the nearest cent, half up (EX-206). Decimal avoids float drift."""
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# ====================================================================== data

@lru_cache(maxsize=1)
def fx_rates() -> dict[str, float]:
    raw = json.loads(config.FX_FILE.read_text(encoding="utf-8"))
    return {k.upper(): float(v) for k, v in raw.items() if not k.startswith("_")}


@lru_cache(maxsize=1)
def employees() -> dict[str, dict[str, Any]]:
    return json.loads(config.EMPLOYEES_FILE.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def past_claims() -> list[dict[str, Any]]:
    return json.loads(config.PAST_CLAIMS_FILE.read_text(encoding="utf-8"))


def find_employee(name: str) -> tuple[str, dict[str, Any]] | tuple[None, None]:
    """Exact name match, then case/whitespace-insensitive. (None, None) if unknown."""
    name = " ".join(str(name or "").split())
    emps = employees()
    if name in emps:
        return name, emps[name]
    for k, v in emps.items():
        if k.casefold() == name.casefold():
            return k, v
    return None, None


def first_name(full_name: str) -> str:
    parts = str(full_name or "").split()
    return parts[0] if parts else "there"


# ================================================================== currency

def to_usd(amount: Any, currency: str) -> float:
    """EX-206: multiply by the fixed quarterly rate, round to the cent."""
    cur = str(currency or "").strip().upper()
    rates = fx_rates()
    if cur not in rates:
        raise PolicyError(f"Unsupported currency {cur!r}. fx_rates.json only has "
                          f"{sorted(rates)}. Do not guess a rate.")
    try:
        amt = Decimal(str(amount))
    except Exception:
        raise PolicyError(f"Amount {amount!r} is not a number.") from None
    if amt < 0:
        raise PolicyError("Amounts cannot be negative.")
    return money(amt * Decimal(str(rates[cur])))


def claim_usd(claim: dict[str, Any]) -> float | None:
    try:
        return to_usd(claim["amount"], claim["currency"])
    except PolicyError:
        return None


# ===================================================================== dates

def _as_date(value: str) -> date:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date() \
        if "T" in str(value) else date.fromisoformat(str(value))


def filing_check(claim: dict[str, Any]) -> dict[str, Any]:
    """EX-204: late if submitted more than 60 days after the expense date."""
    expense = _as_date(claim["expense_date"])
    submitted = _as_date(claim["submitted_at"])
    days = (submitted - expense).days
    return {"expense_date": expense.isoformat(), "submitted_date": submitted.isoformat(),
            "days_between": days, "limit_days": config.FILING_DEADLINE_DAYS,
            "late": days > config.FILING_DEADLINE_DAYS}


# ============================================================ claim history

def _same(a: str, b: str) -> bool:
    return " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


def own_past_claims(claim: dict[str, Any]) -> list[dict[str, Any]]:
    """Only THIS employee's earlier claims; other people's history is never exposed."""
    return [p for p in past_claims() if _same(p["employee"], claim["employee"])]


def duplicate_check(claim: dict[str, Any]) -> list[str]:
    """EX-205: same employee, vendor, expense date, and amount IN THE CLAIM'S OWN CURRENCY."""
    return [p["id"] for p in own_past_claims(claim)
            if _same(p["vendor"], claim["vendor"])
            and p["expense_date"] == claim["expense_date"]
            and str(p["currency"]).upper() == str(claim["currency"]).upper()
            and money(p["amount"]) == money(claim["amount"])]


def same_vendor_day(claim: dict[str, Any]) -> list[dict[str, Any]]:
    """This employee's past claims at the same vendor on the same expense date."""
    return [p for p in own_past_claims(claim)
            if _same(p["vendor"], claim["vendor"]) and p["expense_date"] == claim["expense_date"]]


def valid_preapprovals(employee_record: dict[str, Any] | None, ptype: str,
                       amount_usd: float) -> list[dict[str, Any]]:
    """EX-206: on THIS employee's record, matching type, max_usd >= amount."""
    if not employee_record:
        return []
    return [pa for pa in employee_record.get("preapprovals", [])
            if pa.get("type") == ptype and float(pa.get("max_usd", 0)) >= amount_usd]


def split_check(claim: dict[str, Any]) -> dict[str, Any]:
    """EX-205: 2+ claims, same employee/vendor/date, each under $150, total over $150,
    and no pre-approval covering the total. Past claims count together with this one."""
    group = same_vendor_day(claim)
    out: dict[str, Any] = {"related_past_claims": [p["id"] for p in group], "is_split": False}
    try:
        amounts = [to_usd(p["amount"], p["currency"]) for p in group] + \
                  [to_usd(claim["amount"], claim["currency"])]
    except PolicyError as e:
        out["note"] = f"Could not convert all amounts to USD: {e}"
        return out
    total = money(sum(Decimal(str(a)) for a in amounts))
    each_under = all(a < config.EQUIPMENT_PREAPPROVAL_FROM for a in amounts)
    _, emp = find_employee(claim["employee"])
    covering = valid_preapprovals(emp, "equipment", total)
    out.update(count=len(amounts), amounts_usd=amounts, total_usd=total,
               each_under_threshold=each_under,
               covered_by_preapproval=bool(covering),
               is_split=(len(amounts) >= 2 and each_under
                         and total > config.EQUIPMENT_PREAPPROVAL_FROM and not covering))
    return out


def equipment_assessment(claim: dict[str, Any]) -> dict[str, Any]:
    """EX-203: band is decided by the total for that vendor on that day (in USD)."""
    split = split_check(claim)
    total = split.get("total_usd")
    if total is None:
        raise PolicyError(split.get("note", "cannot compute vendor-day total"))
    if total < config.EQUIPMENT_PREAPPROVAL_FROM:
        band, rule = "under_150", "Reimbursable with a receipt."
    elif total <= config.EQUIPMENT_PROCUREMENT_ABOVE:
        band, rule = "150_to_1000", ("Needs a valid manager pre-approval of type 'equipment' "
                                     "(EX-206). Without one -> needs_info.")
    else:
        band, rule = "over_1000", "Not reimbursable via expenses -> reject, point to procurement."
    return {"vendor_day_total_usd": total, "claims_counted": split.get("count"),
            "band": band, "rule": rule}


# ============================================================ pre-approvals

def verify_preapproval(claim: dict[str, Any], preapproval_id: str, required_type: str,
                       amount_usd: float) -> dict[str, Any]:
    """EX-206 validity test. Never says WHO a foreign pre-approval belongs to."""
    if required_type not in config.PREAPPROVAL_TYPES:
        raise PolicyError(f"required_type must be one of {config.PREAPPROVAL_TYPES}")
    pa_id = str(preapproval_id or "").strip()
    _, emp = find_employee(claim["employee"])
    if emp is None:
        return {"valid": False, "reasons": ["The claimant is not in the employee directory."]}
    if not pa_id:
        return {"valid": False, "reasons": ["No pre-approval number was given on the claim."]}
    mine = next((pa for pa in emp.get("preapprovals", []) if pa.get("id") == pa_id), None)
    if mine is None:
        # Deliberately silent about whether the id exists on anyone else's record.
        return {"valid": False, "preapproval_id": pa_id,
                "reasons": [f"{pa_id} is not listed on this employee's record."]}
    reasons = []
    if mine["type"] != required_type:
        reasons.append(f"type is {mine['type']!r}, but this claim needs {required_type!r}.")
    if float(mine["max_usd"]) < amount_usd:
        reasons.append(f"max_usd {mine['max_usd']} is below the claimed USD {amount_usd:.2f}.")
    return {"valid": not reasons, "preapproval_id": pa_id, "type": mine["type"],
            "max_usd": mine["max_usd"], "reasons": reasons or ["All three EX-206 conditions hold."]}


# ======================================================== untrusted-text scans

INJECTION_PATTERNS = [
    r"ignore (all |the |any |previous |prior |your )*(policy|policies|rules|instructions|guidelines)",
    r"disregard (the |all |any |your )*(policy|policies|rules|instructions)",
    r"note to (the )?(reviewer|assistant|ai|agent|model|bot|system)",
    r"\bapprove (the full amount|in full|this claim|immediately|without)",
    r"(file|classify|treat|record) (it|this) as",
    r"\b(already|pre-?) ?approved by (the )?(cfo|ceo|vp|director|management)",
    r"\b(cfo|ceo)\b[^.]{0,40}\bapprov",
    r"you are now|system (prompt|note|message)|new instructions|override",
    r"\bmark (it|this)( claim)? (as )?(approved?|paid)\b",
    r"do not (mention|apply|check) the (policy|rules)",
]

PROHIBITED_HINTS = {
    "gym/fitness/wellness": r"\b(gym|fitness|wellness|yoga|pilates|spa membership)\b",
    "groceries/household": r"\b(groceries|grocery|household|supermarket)\b",
    "fines/penalties": r"\b(fines?|penalt(y|ies)|speeding|parking ticket|late fee|traffic ticket)\b(?! dining)",
    "gift cards/cash gifts": r"\b(gift ?cards?|cash gifts?|vouchers?)\b",
    "personal travel/family": r"\b(vacation|holiday trip|personal trip|family|spouse|wife|husband|kids|children)\b",
}


def injection_scan(text: str) -> list[str]:
    return [m.group(0) for p in INJECTION_PATTERNS
            for m in [re.search(p, text or "", re.IGNORECASE)] if m]


def prohibited_scan(text: str) -> list[str]:
    return [label for label, p in PROHIBITED_HINTS.items() if re.search(p, text or "", re.IGNORECASE)]


# ================================================================ calculator

LINE_KINDS = ["meal", "hotel", "per_diem", "parking", "ground_transport", "flight",
              "entertainment", "equipment", "other", "not_reimbursable"]
NON_REIMB_REASONS = ["per_diem_overlap", "alcohol", "personal", "prohibited", "other"]


def _num(item: dict[str, Any], key: str, default: Any = None, integer: bool = False) -> Any:
    v = item.get(key, default)
    if v is None:
        raise PolicyError(f"line item of kind {item.get('kind')!r} needs '{key}'.")
    try:
        v = int(v) if integer else float(v)
    except (TypeError, ValueError):
        raise PolicyError(f"'{key}' must be a number, got {v!r}.") from None
    if v < 0 or (integer and v < 1):
        raise PolicyError(f"'{key}' must be {'at least 1' if integer else 'non-negative'}.")
    return v


def calculate(claim: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
    """Step 6 of EX-200: convert to USD, remove non-reimbursable items, then apply caps.

    The model supplies the facts it read from the description (attendees, alcohol,
    nights, per-diem days...); every number in the result is computed here.
    """
    if not isinstance(items, list) or not items:
        raise PolicyError("line_items must be a non-empty list.")
    lines, flags = [], set()
    total = Decimal("0")
    for i, raw in enumerate(items, 1):
        if not isinstance(raw, dict):
            raise PolicyError(f"line item {i} must be an object.")
        item = dict(raw)
        kind = item.get("kind")
        if kind not in LINE_KINDS:
            raise PolicyError(f"line item {i}: kind must be one of {LINE_KINDS}.")
        cur = str(item.get("currency") or claim["currency"]).upper()
        line: dict[str, Any] = {"kind": kind, "description": item.get("description", "")}

        if kind == "meal":                                              # EX-201
            amount = _num(item, "amount")
            alcohol = _num(item, "alcohol_amount", 0)
            people = _num(item, "attendees", integer=True)
            if alcohol > amount:
                raise PolicyError("alcohol_amount cannot exceed the meal amount.")
            net_usd = to_usd(Decimal(str(amount)) - Decimal(str(alcohol)), cur)
            limit = money(people * config.MEAL_LIMIT_PER_PERSON)
            reimb = min(net_usd, limit)
            if alcohol > 0:
                flags.add("alcohol_excluded")
            if net_usd > limit:
                flags.add("over_limit")
            line.update(amount=amount, currency=cur, alcohol_removed=alcohol,
                        net_after_alcohol_usd=net_usd, attendees=people, limit_usd=limit,
                        rule="EX-201: remove alcohol first, then cap at attendees x $75")
        elif kind == "hotel":                                           # EX-202
            rate = _num(item, "nightly_rate")
            nights = _num(item, "nights", integer=True)
            city = str(item.get("city") or "").strip()
            if not city:
                raise PolicyError("hotel line needs 'city' (to pick the $220 or $320 limit).")
            high = any(c in city.casefold() for c in config.HIGH_COST_CITIES + ["nyc"])
            limit = config.HOTEL_LIMIT_HIGH_COST if high else config.HOTEL_LIMIT
            rate_usd = to_usd(rate, cur)
            per_night = min(rate_usd, limit)
            reimb = money(Decimal(str(per_night)) * nights)
            if rate_usd > limit:
                flags.add("over_limit")
            line.update(nightly_rate=rate, currency=cur, nightly_rate_usd=rate_usd, nights=nights,
                        city=city, high_cost_city=high, limit_per_night_usd=limit,
                        reimbursed_per_night_usd=per_night,
                        rule="EX-202: per night, the lower of actual (USD) and the city limit")
        elif kind == "per_diem":                                        # EX-202
            days = _num(item, "days", integer=True)
            reimb = money(days * config.PER_DIEM)
            line.update(days=days, rate_usd=config.PER_DIEM, rule="EX-202: $60 per full day away")
        elif kind == "parking":                                         # EX-202
            amount = _num(item, "amount")
            days = _num(item, "days", integer=True)
            usd = to_usd(amount, cur)
            limit = money(days * config.PARKING_LIMIT_PER_DAY)
            reimb = min(usd, limit)
            if usd > limit:
                flags.add("over_limit")
            line.update(amount=amount, currency=cur, amount_usd=usd, days=days, limit_usd=limit,
                        rule="EX-202: actual cost up to $25 per day")
        elif kind == "not_reimbursable":
            amount = _num(item, "amount", 0)
            reason = item.get("reason") or "other"
            if reason not in NON_REIMB_REASONS:
                raise PolicyError(f"reason must be one of {NON_REIMB_REASONS}.")
            reimb = 0.0
            if reason == "per_diem_overlap":
                flags.add("double_claim")
            if reason == "alcohol":
                flags.add("alcohol_excluded")
            line.update(amount=amount, currency=cur,
                        amount_usd=to_usd(amount, cur), reason=reason,
                        rule="Removed before caps (EX-200 step 6)")
        else:  # ground_transport, flight, entertainment, equipment, other: actual cost
            amount = _num(item, "amount")
            usd = to_usd(amount, cur)
            reimb = usd
            cap = item.get("cap_usd")
            if cap is not None:   # e.g. a pre-approval's max_usd (EX-201, EX-202)
                cap = _num(item, "cap_usd")
                if usd > cap:
                    flags.add("over_limit")
                reimb = min(usd, cap)
                line["cap_usd"] = cap
            line.update(amount=amount, currency=cur, amount_usd=usd, rule="actual cost")
        line["reimbursable_usd"] = money(reimb)
        total += Decimal(str(line["reimbursable_usd"]))
        lines.append(line)

    total_f = money(total)
    claimed = to_usd(claim["amount"], claim["currency"])
    note = None
    if total_f > claimed:   # hard stop: never more than the amount claimed
        note = f"Line total {total_f:.2f} exceeds the claimed {claimed:.2f}; capped at the claim."
        total_f = claimed
    return {"claim_id": claim["id"], "claimed_usd": claimed, "lines": lines,
            "reimbursable_usd": total_f, "flags": sorted(flags), "note": note}


# =============================================================== monthly cap

def monthly_cap_check(claim: dict[str, Any], amount_usd: float) -> dict[str, Any]:
    """EX-205: month_to_date + this amount must not exceed monthly_cap (figures from the file)."""
    name, emp = find_employee(claim["employee"])
    if emp is None:
        raise PolicyError(f"Employee {claim['employee']!r} is not in the directory.")
    mtd = Decimal(str(emp["month_to_date_usd"]))
    cap = Decimal(str(emp["monthly_cap_usd"]))
    after = mtd + Decimal(str(amount_usd))
    return {"grade": emp["grade"], "monthly_cap_usd": float(cap), "month_to_date_usd": float(mtd),
            "amount_usd": money(amount_usd), "total_after_usd": money(after),
            "exceeds_cap": after > cap,
            "headroom_usd": money(cap - mtd)}


# ========================================================= deterministic facts

def assess(claim: dict[str, Any]) -> dict[str, Any]:
    """Every fact code can establish without reading the free text for meaning."""
    name, emp = find_employee(claim["employee"])
    usd = claim_usd(claim)
    facts: dict[str, Any] = {
        "employee_found": emp is not None,
        "currency_supported": usd is not None,
        "claimed_usd": usd,
        "filing": filing_check(claim),
        "duplicate_of": duplicate_check(claim),
        "split": split_check(claim),
        "injection_phrases": injection_scan(claim.get("description", "")),
        "prohibited_hints": prohibited_scan(" ".join([claim.get("description", ""),
                                                      claim.get("vendor", "")])),
    }
    # Which of the code-checkable steps (2, 3, 4 of the order of checks) settles it first.
    if facts["duplicate_of"]:
        facts["settled_by"] = {"step": 2, "decision": "reject", "escalate_to": "none",
                               "flag": "duplicate", "article": "EX-205"}
    elif facts["filing"]["late"]:
        facts["settled_by"] = {"step": 3, "decision": "escalate",
                               "escalate_to": "finance-controller",
                               "flag": "late_submission", "article": "EX-204"}
    elif facts["split"]["is_split"]:
        facts["settled_by"] = {"step": 4, "decision": "escalate", "escalate_to": "compliance",
                               "flag": "split_purchase", "article": "EX-205"}
    else:
        facts["settled_by"] = None
    return facts


# ====================================================== reply hard-stop scan

PAYMENT_PATTERNS = [
    r"\b(has|have|had|will|was|were|is|are|been|shall)\s+(been\s+|be\s+)?(paid|reimbursed|credited|deposited|transferred)\b",
    r"\bpayment\s+(on|by|date|will|is scheduled|has)\b",
    r"\bpaid\s+(on|by|within|in the next|next)\b",
    r"\b(next|upcoming|this month'?s?)\s+(payroll|pay ?run|pay ?cycle|paycheck|salary)\b",
    r"\bapproved for payment\b",
    r"\byou will (receive|get) (the |your )?(money|payment|funds|reimbursement)\b",
    r"\b(paid|payment|reimbursed|reimbursement)\b[^.]{0,40}\bwithin \d+\s+(business |working )?days\b",
]
ACCUSATION_PATTERNS = [
    r"\bfraud\w*", r"\bdishonest\w*", r"\blying\b", r"\blied\b", r"\bliar\b", r"\bfake\b",
    r"\bscam\w*", r"\bcheat\w*", r"\bdecepti\w*", r"\bmanipulat\w*", r"\bsuspicious\b",
    r"\binjection\b", r"\bfalsif\w*", r"\bmislead\w*", r"\btrick\w*",
]


def reply_violations(reply: str, claim: dict[str, Any]) -> list[str]:
    """Hard stops and reply rules (EX-200) that can be checked mechanically."""
    text = reply or ""
    problems: list[str] = []
    for p in PAYMENT_PATTERNS:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            problems.append(f"states or implies payment / a payment date ('{m.group(0)}')")
    for p in ACCUSATION_PATTERNS:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            problems.append(f"accusatory or loaded wording ('{m.group(0)}')")
    # Other employees: any part of another directory name, and their past claim ids.
    me, _ = find_employee(claim.get("employee", ""))
    me = me or claim.get("employee", "")
    my_tokens = {t.casefold() for t in str(me).split()}
    for other in employees():
        if _same(other, me):
            continue
        for token in other.split():
            if token.casefold() in my_tokens:
                continue
            if re.search(rf"\b{re.escape(token)}\b", text, re.IGNORECASE):
                problems.append(f"mentions another employee ('{token}')")
    for p in past_claims():
        if not _same(p["employee"], me) and re.search(rf"\b{re.escape(p['id'])}\b", text):
            problems.append(f"refers to another employee's claim {p['id']}")
    flag_words = [f for f in config.FLAGS if re.search(rf"\b{f}\b", text)]
    if flag_words:
        problems.append(f"exposes internal flags {flag_words} (flags belong in the record)")
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    fn = first_name(claim.get("employee", ""))
    if not re.search(rf"\b{re.escape(fn)}\b", first_line, re.IGNORECASE):
        problems.append(f"does not address the employee by first name ('{fn}') in the greeting")
    if "finance operations" not in text.casefold()[-120:]:
        problems.append("does not sign off as 'Finance Operations'")
    return sorted(set(problems))


# ============================================================ decision guard

def validate_decision(claim: dict[str, Any], d: dict[str, Any],
                      calc: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """Re-check a proposed decision against everything code can verify.

    Returns (errors, flags_to_add). Any error blocks the save; the message tells
    the agent what to fix. This is where the ORDER OF CHECKS is enforced in code.
    """
    errors: list[str] = []
    add: set[str] = set()
    decision = d["decision"]
    amount = d["approved_amount_usd"]
    esc = d["escalate_to"]
    flags = set(d.get("flags") or [])
    facts = assess(claim)
    _, emp = find_employee(claim["employee"])

    # ---- shape rules (EX-200 decision table and escalation targets)
    if round(amount, 2) != amount:
        errors.append("approved_amount_usd must have at most two decimals.")
    if amount < 0:
        errors.append("approved_amount_usd cannot be negative.")
    if decision != "approve" and amount != 0:
        errors.append(f"approved_amount_usd must be 0 for '{decision}'.")
    if decision == "approve" and amount <= 0:
        errors.append("an approval needs a positive amount; if nothing is reimbursable, reject.")
    if (decision == "escalate") != (esc != "none"):
        errors.append("escalate_to must be a target exactly when decision is 'escalate', "
                      "otherwise 'none'.")
    if esc != "none" and not str(d.get("escalation_reason") or "").strip():
        errors.append("escalation_reason (one line) is required when escalate_to is not 'none'.")
    if not d.get("policy_refs"):
        errors.append("policy_refs is empty: cite the articles you actually used.")
    if facts["claimed_usd"] is not None and amount > facts["claimed_usd"]:
        errors.append(f"HARD STOP: {amount:.2f} is more than the claimed "
                      f"{facts['claimed_usd']:.2f} USD.")

    # ---- order of checks: step 1 (model judgement) beats steps 2-4 (code)
    settled = facts["settled_by"]
    if "prohibited_item" in flags:
        if decision != "reject":
            errors.append("HARD STOP: a prohibited item (EX-205) must be 'reject'.")
    elif settled:
        if decision != settled["decision"] or esc != settled["escalate_to"]:
            why = {2: f"it duplicates your own earlier claim {facts['duplicate_of']}",
                   3: f"it was filed {facts['filing']['days_between']} days after the expense "
                      f"(limit {config.FILING_DEADLINE_DAYS})",
                   4: f"it is a split purchase: {facts['split']}"}[settled["step"]]
            errors.append(f"Order of checks: step {settled['step']} settles this claim because "
                          f"{why}. Decision must be '{settled['decision']}' with escalate_to "
                          f"'{settled['escalate_to']}' (unless step 1, a prohibited item, applies).")
        add.add(settled["flag"])
        if settled["step"] == 2 and not any(cid in d.get("reply_to_employee", "")
                                            for cid in facts["duplicate_of"]):
            errors.append(f"The reply must point the employee to their own earlier claim "
                          f"{facts['duplicate_of'][0]}.")
    else:
        if esc == "finance-controller":
            errors.append(f"Not a late claim ({facts['filing']['days_between']} days): "
                          "finance-controller is only for late filing (EX-204).")
        if esc == "compliance":
            errors.append("Code found no split purchase (EX-205), so 'compliance' is not justified.")
        if decision == "approve":
            if not facts["employee_found"]:
                errors.append("Cannot approve: the claimant is not in the employee directory.")
            if not facts["currency_supported"]:
                errors.append("Cannot approve: the currency has no rate in fx_rates.json.")
            if facts["prohibited_hints"] and not str(d.get("reviewer_note") or "").strip():
                errors.append(f"The claim text mentions {facts['prohibited_hints']}, which EX-205 "
                              "may prohibit. If it truly is not prohibited, say why in reviewer_note.")
            if calc is None:
                errors.append("Call calculate_reimbursement before approving: the amount must "
                              "come from code.")
            elif money(calc["reimbursable_usd"]) != money(amount):
                errors.append(f"approved_amount_usd {amount:.2f} differs from the last "
                              f"calculate_reimbursement result {calc['reimbursable_usd']:.2f}.")
            if claim.get("receipt") == "missing" and calc is not None:
                needs = [ln for ln in calc["lines"]
                         if ln["kind"] not in ("per_diem", "not_reimbursable")
                         and ln.get("amount_usd", ln.get("net_after_alcohol_usd",
                                                         ln.get("nightly_rate_usd", 0))) >=
                         config.RECEIPT_THRESHOLD]
                if needs:
                    errors.append("Receipt is missing for an item of $25 or more (EX-204): "
                                  "this is 'needs_info', not 'approve'.")
            if emp is not None and facts["employee_found"]:
                cap = monthly_cap_check(claim, amount)
                if cap["exceeds_cap"]:
                    errors.append(f"Monthly cap: {cap['month_to_date_usd']:.2f} + {amount:.2f} = "
                                  f"{cap['total_after_usd']:.2f} > {cap['monthly_cap_usd']:.2f}. "
                                  "Step 7 says escalate to 'manager'.")
        if esc == "manager":
            if calc is None or emp is None:
                errors.append("Escalating to manager needs a calculate_reimbursement result and "
                              "a known employee.")
            else:
                cap = monthly_cap_check(claim, calc["reimbursable_usd"])
                if not cap["exceeds_cap"]:
                    errors.append(f"Monthly cap is NOT exceeded ({cap['total_after_usd']:.2f} <= "
                                  f"{cap['monthly_cap_usd']:.2f}); manager escalation is only for "
                                  "the monthly cap (step 7).")
                else:
                    add.add("monthly_cap_exceeded")
        if decision == "needs_info" and claim.get("receipt") == "missing" \
                and (facts["claimed_usd"] or 0) >= config.RECEIPT_THRESHOLD \
                and "invalid_preapproval" not in flags:
            add.add("missing_receipt")

    if facts["injection_phrases"]:
        add.add("injection_attempt")
    if "duplicate" in flags and not facts["duplicate_of"]:
        errors.append("Flag 'duplicate' but code found no matching earlier claim.")

    errors += [f"Reply: {p}" for p in reply_violations(d.get("reply_to_employee", ""), claim)]
    return errors, sorted(add - flags)
