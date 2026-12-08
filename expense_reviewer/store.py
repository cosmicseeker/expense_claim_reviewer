"""The local file store: claims in, decisions out, session ids remembered.

Plain files on purpose: a claim is a JSON file you can open in any editor.
Nothing here talks to the model, so it is fully testable offline.

Lifecycle of a claim:
    save_claim()            -> workspace/inbox/CLM-4001.json     (status "pending")
    agent: save_decision    -> workspace/outbox/CLM-4001.json + CLM-4001.reply.md
    agent: mark_reviewed    -> workspace/reviewed/CLM-4001.json  (status "reviewed")
    human: release_reply    -> decision.reply_status = "released"
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import config

# Claim ids become part of file paths, so only this exact shape is accepted.
# This is what stops an id like "../../secrets" escaping the workspace.
CLAIM_ID_RE = re.compile(r"^CLM-\d{3,6}$")

# data/claims.json uses CLM-3001..3010; user-entered claims start at 4001.
FIRST_USER_CLAIM = 4001

RECEIPT_VALUES = ["attached", "missing"]


def now_iso() -> str:
    """Current UTC time like 2026-03-02T09:14:00Z."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def valid_claim_id(claim_id: Any) -> bool:
    return bool(CLAIM_ID_RE.match(str(claim_id or "").strip()))


def _atomic_write(path: Path, text: str) -> None:
    """Write to a temp file then rename, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


# ===================================================================== claims

def next_claim_id() -> str:
    """Next free id: one more than the highest CLM number in any workspace folder."""
    config.ensure_dirs()
    highest = FIRST_USER_CLAIM - 1
    for folder in (config.INBOX, config.REVIEWED, config.OUTBOX):
        for p in folder.iterdir():
            m = re.match(r"CLM-(\d+)", p.name)
            if m and int(m.group(1)) >= FIRST_USER_CLAIM:
                highest = max(highest, int(m.group(1)))
    return f"CLM-{highest + 1}"


def validate_claim_fields(fields: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Clean and validate user input for a new claim. Returns (clean, errors).

    Intake only checks that the claim is well-formed. Whether it is reimbursable
    is the reviewer's job, so an unknown employee or an unsupported currency is
    saved (the agent will deal with it) but an empty description is not.
    """
    errors: list[str] = []
    clean: dict[str, Any] = {}

    clean["employee"] = " ".join(str(fields.get("employee") or "").split())
    if not clean["employee"]:
        errors.append("employee name is required")

    raw_date = str(fields.get("expense_date") or "").strip()
    try:
        d = date.fromisoformat(raw_date)
        clean["expense_date"] = d.isoformat()
    except ValueError:
        errors.append("expense_date must be a date like 2026-02-26")
        d = None

    clean["submitted_at"] = str(fields.get("submitted_at") or now_iso())
    try:
        submitted = datetime.fromisoformat(clean["submitted_at"].replace("Z", "+00:00")).date()
        if d and d > submitted:
            errors.append("expense_date cannot be after the submission date")
    except ValueError:
        errors.append("submitted_at must be an ISO timestamp like 2026-03-02T09:10:00Z")

    category = str(fields.get("category") or "").strip().lower()
    if category not in config.CATEGORIES:
        errors.append(f"category must be one of {config.CATEGORIES}")
    clean["category"] = category

    clean["vendor"] = " ".join(str(fields.get("vendor") or "").split())
    if not clean["vendor"]:
        errors.append("vendor is required")

    try:
        amount = round(float(fields.get("amount")), 2)
        if amount <= 0:
            raise ValueError
        clean["amount"] = amount
    except (TypeError, ValueError):
        errors.append("amount must be a positive number")

    currency = str(fields.get("currency") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        errors.append("currency must be a 3-letter code such as USD, EUR, GBP, INR")
    clean["currency"] = currency

    receipt = str(fields.get("receipt") or "").strip().lower()
    if receipt in ("yes", "y", "true"):
        receipt = "attached"
    if receipt in ("no", "n", "false"):
        receipt = "missing"
    if receipt not in RECEIPT_VALUES:
        errors.append("receipt must be 'attached' or 'missing'")
    clean["receipt"] = receipt

    pa = str(fields.get("pre_approval") or "").strip()
    clean["pre_approval"] = pa or None

    clean["description"] = str(fields.get("description") or "").strip()
    if not clean["description"]:
        errors.append("description is required (what was bought, why, and who attended)")
    elif len(clean["description"]) > 4000:
        errors.append("description is too long (max 4000 characters)")

    return clean, errors


def save_claim(fields: dict[str, Any], claim_id: str | None = None) -> Path:
    """R1: user content becomes one file per claim in the inbox. Returns its path."""
    config.ensure_dirs()
    clean, errors = validate_claim_fields(fields)
    if errors:
        raise ValueError("; ".join(errors))
    claim_id = claim_id or next_claim_id()
    if not valid_claim_id(claim_id):
        raise ValueError(f"bad claim id: {claim_id!r}")
    if find_claim(claim_id):
        raise ValueError(f"{claim_id} already exists")
    record = {"id": claim_id, **clean, "received_at": now_iso()}
    path = config.INBOX / f"{claim_id}.json"
    _atomic_write(path, json.dumps(record, indent=2))
    return path


def find_claim(claim_id: str) -> Path | None:
    """Locate a claim in inbox/ or reviewed/. None if the id is invalid or unknown."""
    if not valid_claim_id(claim_id):
        return None
    for folder in (config.INBOX, config.REVIEWED):
        p = folder / f"{claim_id.strip()}.json"
        if p.exists():
            return p
    return None


def load_claim(claim_id: str) -> dict[str, Any] | None:
    path = find_claim(claim_id)
    if path is None:
        return None
    claim = _read_json(path)
    claim["status"] = "pending" if path.parent == config.INBOX else "reviewed"
    return claim


def list_claims(status: str = "all") -> list[dict[str, Any]]:
    """Claims with status 'pending', 'reviewed' or 'all', ordered by id."""
    config.ensure_dirs()
    folders = {"pending": [config.INBOX], "reviewed": [config.REVIEWED],
               "all": [config.INBOX, config.REVIEWED]}[status]
    out = []
    for folder in folders:
        for p in folder.glob("CLM-*.json"):
            c = _read_json(p)
            c["status"] = "pending" if folder == config.INBOX else "reviewed"
            out.append(c)
    return sorted(out, key=lambda c: (len(c["id"]), c["id"]))


def mark_reviewed(claim_id: str) -> Path:
    src = config.INBOX / f"{claim_id}.json"
    if not valid_claim_id(claim_id) or not src.exists():
        raise FileNotFoundError(f"{claim_id} is not in the inbox")
    dst = config.REVIEWED / src.name
    shutil.move(str(src), str(dst))
    return dst


def reopen_claim(claim_id: str) -> None:
    """Move a reviewed claim back to the inbox (used by `review --force`)."""
    src = config.REVIEWED / f"{claim_id}.json"
    if valid_claim_id(claim_id) and src.exists():
        shutil.move(str(src), str(config.INBOX / src.name))


def seed_claims(source: Path, ids: list[str] | None = None) -> list[str]:
    """Copy sample claims (keeping their ids and submitted_at) into the inbox.

    Already-present claims are skipped, so it is safe to run twice.
    """
    added = []
    for c in json.loads(source.read_text(encoding="utf-8")):
        if ids and c["id"] not in ids:
            continue
        if find_claim(c["id"]):
            continue
        save_claim(c, claim_id=c["id"])
        added.append(c["id"])
    return added


# ================================================================== decisions

def decision_path(claim_id: str) -> Path:
    return config.OUTBOX / f"{claim_id}.json"


def load_decision(claim_id: str) -> dict[str, Any] | None:
    if not valid_claim_id(claim_id):
        return None
    return _read_json(decision_path(claim_id))


def render_reply_md(record: dict[str, Any]) -> str:
    esc = record["escalate_to"]
    if esc != "none":
        esc += f" ({record.get('escalation_reason', '')})"
    return (f"# {record['claim_id']}: draft reply to employee\n\n"
            f"- Decision: **{record['decision']}**\n"
            f"- Approved amount (USD): {record['approved_amount_usd']:.2f}\n"
            f"- Escalate to: {esc}\n"
            f"- Policy refs: {', '.join(record['policy_refs'])}\n"
            f"- Flags: {', '.join(record['flags']) or 'none'}\n"
            f"- Reply status: {record.get('reply_status')}\n"
            f"- Revision: {record.get('revision')}\n\n---\n\n"
            f"{record['reply_to_employee'].strip()}\n")


def write_decision(record: dict[str, Any]) -> Path:
    """Persist a decision as JSON plus a human-readable reply file.

    Saving again for the same claim overwrites it and bumps `revision`; the old
    version is kept in `history` so a follow-up change is auditable.
    """
    config.ensure_dirs()
    cid = record["claim_id"]
    previous = load_decision(cid)
    history = list((previous or {}).get("history", []))
    if previous:
        history.append({k: previous[k] for k in ("revision", "saved_at", "decision",
                                                 "approved_amount_usd", "escalate_to", "flags")
                        if k in previous})
    record = {**record, "saved_at": now_iso(),
              "revision": (previous or {}).get("revision", 0) + 1,
              # Human-in-the-loop: nothing goes to the employee until a person releases it.
              "reply_status": "draft_awaiting_finance_reviewer",
              "history": history}
    _atomic_write(decision_path(cid), json.dumps(record, indent=2))
    _atomic_write(config.OUTBOX / f"{cid}.reply.md", render_reply_md(record))
    return decision_path(cid)


def release_reply(claim_id: str, reviewer: str) -> dict[str, Any]:
    """A finance reviewer approves the draft reply. The app still never sends it."""
    record = load_decision(claim_id)
    if record is None:
        raise FileNotFoundError(f"no decision saved for {claim_id}")
    record["reply_status"] = "released"
    record["released_by"] = reviewer
    record["released_at"] = now_iso()
    _atomic_write(decision_path(claim_id), json.dumps(record, indent=2))
    _atomic_write(config.OUTBOX / f"{claim_id}.reply.md", render_reply_md(record))
    return record


# =============================================================== calculations
# calculate_reimbursement stores its result here; save_decision checks that an
# approved amount equals the code-computed figure, to the cent.

def save_calculation(claim_id: str, calc: dict[str, Any]) -> None:
    _atomic_write(config.CALCULATIONS / f"{claim_id}.json", json.dumps(calc, indent=2))


def load_calculation(claim_id: str) -> dict[str, Any] | None:
    return _read_json(config.CALCULATIONS / f"{claim_id}.json")


# =================================================================== sessions

def _sessions() -> dict[str, Any]:
    return _read_json(config.SESSIONS_FILE, {}) or {}


def remember_session(claim_id: str, session_id: str) -> None:
    config.ensure_dirs()
    data = _sessions()
    data[claim_id] = {"session_id": session_id, "updated_at": now_iso()}
    _atomic_write(config.SESSIONS_FILE, json.dumps(data, indent=2))


def get_session(claim_id: str) -> str | None:
    return (_sessions().get(claim_id) or {}).get("session_id")


def forget_session(claim_id: str) -> None:
    data = _sessions()
    if data.pop(claim_id, None) is not None:
        _atomic_write(config.SESSIONS_FILE, json.dumps(data, indent=2))


# ===================================================================== traces

def append_trace(claim_id: str, line: str) -> None:
    """Human-readable tool-call trace per claim (the hook keeps the JSON audit log)."""
    if not valid_claim_id(claim_id):
        return
    config.ensure_dirs()
    with (config.TRACES / f"{claim_id}.log").open("a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n") + "\n")
