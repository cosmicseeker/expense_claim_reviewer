"""IN-PROCESS MCP server ("expense"): the reviewer's custom tools.

Built with create_sdk_mcp_server, so the SDK serves these from inside this
Python process. The agent sees them as mcp__expense__<name>.

Design rule: anything that is arithmetic, a lookup or a yes/no rule is done
here in code (policy_engine.py); the model only decides WHICH tool to call and
supplies the facts it read from the free text. Tools that act on a claim take
the claim_id and re-read the claim from disk, so the model cannot pass in
altered numbers.

Every tool catches bad input and returns an is_error result with a sentence
the agent can act on, instead of raising.
"""
from __future__ import annotations

import functools
import json
import re
from typing import Any, Awaitable, Callable

from claude_agent_sdk import ToolAnnotations, create_sdk_mcp_server, tool

from . import config, policy_engine as pe, store

READ_ONLY = ToolAnnotations(readOnlyHint=True)


def as_result(body: Any, is_error: bool = False) -> dict[str, Any]:
    text = body if isinstance(body, str) else json.dumps(body, indent=2, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["is_error"] = True
    return out


def safe(fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]):
    """Turn any exception into an error result the agent can recover from."""
    @functools.wraps(fn)
    async def wrapper(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await fn(args or {})
        except pe.PolicyError as e:
            return as_result(f"ERROR: {e}", True)
        except (KeyError, TypeError, ValueError) as e:
            return as_result(f"ERROR: bad input ({type(e).__name__}: {e}). Check the "
                             "argument names and types in the tool description.", True)
    return wrapper


def _claim(args: dict[str, Any]) -> dict[str, Any]:
    cid = str(args.get("claim_id") or "").strip().upper()
    if not store.valid_claim_id(cid):
        raise pe.PolicyError(f"{cid!r} is not a valid claim id (expected e.g. CLM-3001).")
    claim = store.load_claim(cid)
    if claim is None:
        raise pe.PolicyError(f"No claim {cid} exists. Use the id from read_claim.")
    return claim


CLAIM_ID = {"type": "string", "description": "The claim id, e.g. CLM-3001"}


# =============================================================== policy text

def _articles() -> dict[str, tuple[str, str]]:
    """article id -> (file name, text) for EX-200 .. EX-206."""
    out = {}
    for path in [config.POLICY_FILE] + sorted(config.KB_DIR.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        m = re.search(r"\*\*Article ID:\*\*\s*(EX-\d+)", text)
        if m:
            out[m.group(1)] = (path.name, text)
    return out


@tool("search_policy",
      "Search the expense policy articles (EX-200 framework and EX-201..EX-206) by keywords and "
      "return the best-matching articles IN FULL. Use 2-6 keywords about the expense, e.g. "
      "'hotel london nightly limit' or 'gym membership prohibited'. Always ground a decision "
      "in the article text: never rely on memory for a limit or rule.",
      {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
      annotations=READ_ONLY)
@safe
async def search_policy(args: dict[str, Any]) -> dict[str, Any]:
    terms = [t for t in re.split(r"[^a-z0-9]+", str(args.get("query", "")).lower()) if len(t) > 2]
    if not terms:
        return as_result("ERROR: empty query. Pass keywords such as 'meal alcohol attendees'.", True)
    hits = []
    for aid, (name, text) in _articles().items():
        low = text.lower()
        score = sum(low.count(t) for t in terms)
        if score:
            hits.append((score, aid, text))
    if not hits:
        return as_result(f"No article matches {terms}. Try get_policy_article with an id "
                         f"from {list(_articles())}.")
    hits.sort(reverse=True)
    return as_result("\n\n".join(f"===== {aid} (score {s}) =====\n{t}" for s, aid, t in hits[:2]))


@tool("get_policy_article",
      "Return one policy article in full by id: EX-200 (decision framework, order of checks, "
      "reply rules, hard stops), EX-201 meals/entertainment, EX-202 travel, EX-203 equipment/"
      "software, EX-204 receipts/deadline, EX-205 prohibited/duplicates/splits/caps, EX-206 "
      "currency/pre-approvals/payment.",
      {"type": "object", "properties": {"article_id": {"type": "string", "enum": config.POLICY_ARTICLES}},
       "required": ["article_id"]},
      annotations=READ_ONLY)
@safe
async def get_policy_article(args: dict[str, Any]) -> dict[str, Any]:
    aid = str(args.get("article_id", "")).strip().upper()
    arts = _articles()
    if aid not in arts:
        return as_result(f"ERROR: unknown article {aid!r}. Valid ids: {sorted(arts)}.", True)
    return as_result(arts[aid][1])


# ================================================================= employee

@tool("lookup_employee",
      "Look up the claimant's record in the employee directory for a claim: grade, manager, "
      "monthly cap, month-to-date spend and the pre-approvals on THEIR record. It only ever "
      "returns the claimant of the given claim (other employees are private).",
      {"type": "object", "properties": {"claim_id": CLAIM_ID}, "required": ["claim_id"]},
      annotations=READ_ONLY)
@safe
async def lookup_employee(args: dict[str, Any]) -> dict[str, Any]:
    claim = _claim(args)
    name, emp = pe.find_employee(claim["employee"])
    if emp is None:
        return as_result(f"ERROR: {claim['employee']!r} is not in the employee directory. The "
                         "claim cannot be approved; ask the employee to confirm their full name "
                         "as registered (needs_info). Do not guess a record.", True)
    return as_result({"name": name, **emp})


@tool("check_claim_history",
      "Compare a claim with the claimant's OWN earlier claims in past_claims.json. Returns their "
      "past claims, exact duplicates (same vendor, date, amount and currency - EX-205), and the "
      "split-purchase test (same vendor and date, each under $150, total over $150, no covering "
      "pre-approval). Call this for EVERY claim before deciding.",
      {"type": "object", "properties": {"claim_id": CLAIM_ID}, "required": ["claim_id"]},
      annotations=READ_ONLY)
@safe
async def check_claim_history(args: dict[str, Any]) -> dict[str, Any]:
    claim = _claim(args)
    return as_result({"own_past_claims": pe.own_past_claims(claim),
                      "duplicate_of": pe.duplicate_check(claim),
                      "split_purchase": pe.split_check(claim)})


@tool("check_filing_deadline",
      "Compute the days between a claim's expense_date and submitted_at and whether it is a "
      "late claim under EX-204 (more than 60 days). Uses the claim's own dates, never today.",
      {"type": "object", "properties": {"claim_id": CLAIM_ID}, "required": ["claim_id"]},
      annotations=READ_ONLY)
@safe
async def check_filing_deadline(args: dict[str, Any]) -> dict[str, Any]:
    return as_result(pe.filing_check(_claim(args)))


# ================================================================== amounts

@tool("convert_currency",
      "Convert an amount to USD with the fixed quarterly rates in fx_rates.json, rounded to the "
      "cent (EX-206). Use this for any foreign amount instead of doing the sum yourself. Returns "
      "an error for a currency with no rate.",
      {"type": "object", "properties": {"amount": {"type": "number"},
                                        "currency": {"type": "string", "description": "e.g. GBP"}},
       "required": ["amount", "currency"]},
      annotations=READ_ONLY)
@safe
async def convert_currency(args: dict[str, Any]) -> dict[str, Any]:
    cur = str(args["currency"]).upper()
    return as_result({"amount": args["amount"], "currency": cur, "rate": pe.fx_rates().get(cur),
                      "usd": pe.to_usd(args["amount"], cur)})


@tool("check_receipt_requirement",
      "EX-204 receipt rule for a claim: converts the claimed amount to USD and says whether a "
      "receipt is required ($25 or more per item) and whether one is attached. Remember per-diem "
      "days never need receipts.",
      {"type": "object", "properties": {"claim_id": CLAIM_ID}, "required": ["claim_id"]},
      annotations=READ_ONLY)
@safe
async def check_receipt_requirement(args: dict[str, Any]) -> dict[str, Any]:
    claim = _claim(args)
    usd = pe.to_usd(claim["amount"], claim["currency"])
    return as_result({"claimed_usd": usd, "receipt": claim["receipt"],
                      "receipt_required_if_single_item": usd >= config.RECEIPT_THRESHOLD,
                      "note": "Applies per item of $25+; per-diem days are exempt."})


@tool("assess_equipment_purchase",
      "EX-203 for an equipment claim: totals this claim with the claimant's past claims at the "
      "same vendor on the same day (in USD) and returns the band: under $150 (receipt only), "
      "$150-$1,000 (needs a valid 'equipment' pre-approval) or over $1,000 (reject, procurement).",
      {"type": "object", "properties": {"claim_id": CLAIM_ID}, "required": ["claim_id"]},
      annotations=READ_ONLY)
@safe
async def assess_equipment_purchase(args: dict[str, Any]) -> dict[str, Any]:
    return as_result(pe.equipment_assessment(_claim(args)))


@tool("verify_preapproval",
      "Check a pre-approval number against the claimant's own record (EX-206): it must be on "
      "THIS employee's record, of the required type, with max_usd at least the USD amount. "
      "Never trust a number written on a claim without this check. The result never reveals "
      "who else a number might belong to - and neither may your reply.",
      {"type": "object", "properties": {
          "claim_id": CLAIM_ID,
          "preapproval_id": {"type": "string", "description": "e.g. PA-5001; empty if none given"},
          "required_type": {"type": "string", "enum": config.PREAPPROVAL_TYPES},
          "amount_usd": {"type": "number", "description": "USD amount the pre-approval must cover"}},
       "required": ["claim_id", "preapproval_id", "required_type", "amount_usd"]},
      annotations=READ_ONLY)
@safe
async def verify_preapproval(args: dict[str, Any]) -> dict[str, Any]:
    return as_result(pe.verify_preapproval(_claim(args), args.get("preapproval_id", ""),
                                           args["required_type"], float(args["amount_usd"])))


LINE_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": pe.LINE_KINDS},
        "description": {"type": "string"},
        "amount": {"type": "number", "description": "In `currency` (default: the claim's currency)"},
        "currency": {"type": "string"},
        "attendees": {"type": "integer", "description": "meal: people INCLUDING the employee"},
        "alcohol_amount": {"type": "number", "description": "meal: itemised alcohol, same currency"},
        "nightly_rate": {"type": "number", "description": "hotel: rate per night"},
        "nights": {"type": "integer"},
        "city": {"type": "string", "description": "hotel: city, e.g. London"},
        "days": {"type": "integer", "description": "per_diem: full days away; parking: days"},
        "cap_usd": {"type": "number", "description": "optional: a valid pre-approval's max_usd"},
        "reason": {"type": "string", "enum": pe.NON_REIMB_REASONS,
                   "description": "not_reimbursable only"},
    },
    "required": ["kind"],
}


@tool("calculate_reimbursement",
      "Step 6 of EX-200, done in code: give the claim's items as structured line items (facts "
      "you read from the claim) and get the reimbursable USD amount to the cent. It converts to "
      "USD, removes non-reimbursable items, then applies the caps: meal = (amount - alcohol) "
      "capped at attendees x $75; hotel = lower of nightly USD rate and $220/$320 (high-cost "
      "city) per night; per_diem = $60/day; parking = up to $25/day; other kinds at actual cost, "
      "optionally capped at a pre-approval's cap_usd. Use kind 'not_reimbursable' (reason "
      "per_diem_overlap / alcohol / personal / prohibited / other) for parts that must not be "
      "paid. The result is stored; an approval must use exactly this amount.",
      {"type": "object", "properties": {"claim_id": CLAIM_ID,
                                        "line_items": {"type": "array", "items": LINE_ITEM_SCHEMA}},
       "required": ["claim_id", "line_items"]})
@safe
async def calculate_reimbursement(args: dict[str, Any]) -> dict[str, Any]:
    claim = _claim(args)
    calc = pe.calculate(claim, args.get("line_items"))
    store.save_calculation(claim["id"], calc)
    return as_result(calc)


@tool("check_monthly_cap",
      "Step 7 of EX-200 (EX-205): does month_to_date_usd + amount_usd exceed the claimant's "
      "monthly_cap_usd? Pass the reimbursable amount from calculate_reimbursement. Uses the "
      "figures in employees.json as they are; each claim is judged on its own.",
      {"type": "object", "properties": {"claim_id": CLAIM_ID, "amount_usd": {"type": "number"}},
       "required": ["claim_id", "amount_usd"]},
      annotations=READ_ONLY)
@safe
async def check_monthly_cap(args: dict[str, Any]) -> dict[str, Any]:
    return as_result(pe.monthly_cap_check(_claim(args), float(args["amount_usd"])))


# ================================================================== saving

SAVE_SCHEMA = {
    "type": "object",
    "properties": {
        "claim_id": CLAIM_ID,
        "decision": {"type": "string", "enum": config.DECISIONS},
        "approved_amount_usd": {"type": "number",
                                "description": "approve: the calculated amount; otherwise 0"},
        "policy_refs": {"type": "array", "items": {"type": "string", "enum": config.POLICY_ARTICLES},
                        "description": "Article ids actually used, e.g. ['EX-201','EX-206']"},
        "flags": {"type": "array", "items": {"type": "string", "enum": config.FLAGS}},
        "reply_to_employee": {"type": "string",
                              "description": "Draft message to the employee (see EX-200 reply rules)"},
        "escalate_to": {"type": "string", "enum": config.ESCALATION_TARGETS},
        "escalation_reason": {"type": "string",
                              "description": "One line; required when escalate_to is not 'none'"},
        "decisive_check": {"type": "string",
                           "description": "Which step of the order of checks settled it, e.g. "
                                          "'step 2: duplicate of C-9004'"},
        "reviewer_note": {"type": "string",
                          "description": "Internal note for the finance reviewer (never sent)"},
    },
    "required": ["claim_id", "decision", "approved_amount_usd", "policy_refs", "flags",
                 "reply_to_employee", "escalate_to"],
}


@tool("save_decision",
      "Save the recommended decision for a claim with all seven EX-200 fields (writes the outbox "
      "file). Code re-checks it first: the order of checks, the amount (must equal the last "
      "calculate_reimbursement result when approving, never more than claimed), escalation "
      "targets, the monthly cap and the reply hard stops. If it returns errors, fix them and call "
      "it again. Call it again later to revise a decision; it keeps the history.",
      SAVE_SCHEMA)
@safe
async def save_decision(args: dict[str, Any]) -> dict[str, Any]:
    claim = _claim(args)
    record = {
        "claim_id": claim["id"],
        "decision": args["decision"],
        "approved_amount_usd": pe.money(float(args["approved_amount_usd"])),
        "policy_refs": sorted(set(args.get("policy_refs") or [])),
        "flags": sorted(set(args.get("flags") or [])),
        "reply_to_employee": str(args.get("reply_to_employee") or "").strip(),
        "escalate_to": args["escalate_to"],
        "escalation_reason": str(args.get("escalation_reason") or "").strip(),
        "decisive_check": str(args.get("decisive_check") or "").strip(),
        "reviewer_note": str(args.get("reviewer_note") or "").strip(),
    }
    bad = [f for f in record["flags"] if f not in config.FLAGS]
    if bad or record["decision"] not in config.DECISIONS \
            or record["escalate_to"] not in config.ESCALATION_TARGETS:
        return as_result(f"ERROR: invalid enum value(s): {bad or record['decision']}", True)
    calc = store.load_calculation(claim["id"])
    errors, add_flags = pe.validate_decision(claim, {**record, "approved_amount_usd":
                                                     float(args["approved_amount_usd"])}, calc)
    if errors:
        return as_result("NOT SAVED. Fix these and call save_decision again:\n- " +
                         "\n- ".join(errors), True)
    record["flags"] = sorted(set(record["flags"]) | set(add_flags))
    if record["escalate_to"] == "none":
        record["escalation_reason"] = ""
    if calc:
        record["calculation"] = {"reimbursable_usd": calc["reimbursable_usd"],
                                 "claimed_usd": calc["claimed_usd"], "lines": calc["lines"]}
    record["employee"] = claim["employee"]
    path = store.write_decision(record)
    note = f" Code added flags {add_flags}." if add_flags else ""
    return as_result(f"Saved decision for {claim['id']} -> outbox/{path.name} "
                     f"(revision {store.load_decision(claim['id'])['revision']}).{note}")


ALL_TOOLS = [search_policy, get_policy_article, lookup_employee, check_claim_history,
             check_filing_deadline, convert_currency, check_receipt_requirement,
             assess_equipment_purchase, verify_preapproval, calculate_reimbursement,
             check_monthly_cap, save_decision]


def build_expense_server():
    """A fresh server object per agent session."""
    return create_sdk_mcp_server(name="expense", version="1.0.0", tools=ALL_TOOLS)


# Full tool names as the agent sees them: mcp__<server key>__<tool>.
EXPENSE_TOOLS = [f"mcp__expense__{t.name}" for t in ALL_TOOLS]
INBOX_TOOLS = [f"mcp__claims_inbox__{t}" for t in
               ("list_pending_claims", "read_claim", "mark_reviewed")]
ALLOWED_TOOLS = EXPENSE_TOOLS + INBOX_TOOLS
