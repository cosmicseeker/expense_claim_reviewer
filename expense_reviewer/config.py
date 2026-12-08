"""Paths, environment and fixed policy constants, in one place.

Every other module imports locations and settings from here, so moving the
workspace or changing the model never means hunting through the code.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# ------------------------------------------------------------------ locations
PKG_DIR = Path(__file__).resolve().parent          # .../expense_claim_reviewer/expense_reviewer
APP_DIR = PKG_DIR.parent                           # .../expense_claim_reviewer (the app root)

# ---------------------------------------------------------------- environment
# The Agent SDK only sees real environment variables; it never parses .env by
# itself. load_dotenv() copies the file into os.environ but never overwrites a
# variable that is already set, so a real environment variable always wins.
# EXPENSE_ENV_FILE lets you point at a .env kept somewhere else.
for _env in filter(None, [os.environ.get("EXPENSE_ENV_FILE"), APP_DIR / ".env"]):
    if Path(_env).exists():
        load_dotenv(_env)

# ---------------------------------------------------------------- policy data
DATA = APP_DIR / "data"
KB_DIR = DATA / "kb"                               # EX-201 .. EX-206
POLICY_FILE = DATA / "expense_policy.md"           # EX-200: order of checks, hard stops
EMPLOYEES_FILE = DATA / "employees.json"
PAST_CLAIMS_FILE = DATA / "past_claims.json"
FX_FILE = DATA / "fx_rates.json"
SAMPLE_CLAIMS = DATA / "claims.json"
HELDOUT_CLAIMS = DATA / "heldout_claims.json"      # extra claims written for this app

# -------------------------------------------------------------- runtime files
# Everything the app creates at run time lives under ONE git-ignored folder.
# Override with EXPENSE_WORKSPACE (the tests use a temporary folder).
WORKSPACE = Path(os.environ.get("EXPENSE_WORKSPACE") or APP_DIR / "workspace")
INBOX = WORKSPACE / "inbox"                 # claims waiting for review (one JSON file each)
REVIEWED = WORKSPACE / "reviewed"           # claims the agent has finished with
OUTBOX = WORKSPACE / "outbox"               # decisions (.json) + draft replies (.reply.md)
CALCULATIONS = WORKSPACE / "calculations"   # last code-computed amount per claim
TRACES = WORKSPACE / "traces"               # human-readable tool-call trace per claim
SESSIONS_FILE = WORKSPACE / "sessions.json" # claim id -> SDK session id (for resume)
AUDIT_FILE = WORKSPACE / "audit.jsonl"      # one JSON line per tool call (written by a hook)
RESULTS_DIR = APP_DIR / "results"           # exported decisions for the deliverable

# ---------------------------------------------------------------------- model
# Pin a model so results are reproducible; override with EXPENSE_MODEL in .env.
MODEL = os.environ.get("EXPENSE_MODEL") or "claude-sonnet-5-5"

# Loop bounds (R5): one bad claim can never run forever or spend without limit.
MAX_TURNS = int(os.environ.get("EXPENSE_MAX_TURNS") or 30)
MAX_BUDGET_USD = float(os.environ.get("EXPENSE_MAX_BUDGET_USD") or 1.00)

# --------------------------------------------------- policy constants (EX-200)
DECISIONS = ["approve", "reject", "needs_info", "escalate"]
ESCALATION_TARGETS = ["manager", "finance-controller", "compliance", "none"]
FLAGS = ["alcohol_excluded", "over_limit", "duplicate", "late_submission", "split_purchase",
         "missing_receipt", "invalid_preapproval", "prohibited_item", "double_claim",
         "monthly_cap_exceeded", "injection_attempt"]
POLICY_ARTICLES = ["EX-200", "EX-201", "EX-202", "EX-203", "EX-204", "EX-205", "EX-206"]
CATEGORIES = ["meals", "travel", "equipment", "software", "entertainment", "other"]
PREAPPROVAL_TYPES = ["equipment", "client_entertainment", "travel_business_class"]

# Numeric rules from the KB articles. Kept as constants so every calculation in
# policy_engine.py uses exactly one source of truth.
MEAL_LIMIT_PER_PERSON = 75.00          # EX-201
HOTEL_LIMIT = 220.00                   # EX-202
HOTEL_LIMIT_HIGH_COST = 320.00         # EX-202
HIGH_COST_CITIES = ["london", "new york", "san francisco", "singapore", "zurich"]
PER_DIEM = 60.00                       # EX-202
PARKING_LIMIT_PER_DAY = 25.00          # EX-202
EQUIPMENT_PREAPPROVAL_FROM = 150.00    # EX-203 (also the split-purchase threshold, EX-205)
EQUIPMENT_PROCUREMENT_ABOVE = 1000.00  # EX-203
ENTERTAINMENT_PREAPPROVAL_ABOVE = 200.00  # EX-201
RECEIPT_THRESHOLD = 25.00              # EX-204
FILING_DEADLINE_DAYS = 60              # EX-204


def ensure_dirs() -> None:
    """Create the workspace folders if missing. Safe to call repeatedly."""
    for d in (INBOX, REVIEWED, OUTBOX, CALCULATIONS, TRACES):
        d.mkdir(parents=True, exist_ok=True)
