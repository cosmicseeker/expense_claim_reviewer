"""Hooks: code that runs around every tool call, outside the model's control.

A prompt asks the model to behave; a hook makes it.

PreToolUse
  1. audit_hook        - appends every tool call (name + input) to workspace/audit.jsonl
  2. allowlist_guard   - denies any tool not on the explicit allow-list (defence in depth:
                         built-in tools are already removed with tools=[])
  3. reply_guard       - on save_decision, denies a draft reply that breaks an EX-200 hard
                         stop or reply rule, and denies the forbidden decisions (approving a
                         prohibited item, an amount above the claim). The model is told why
                         and rewrites.
PostToolUse
  4. result_audit_hook - records whether each call succeeded, so the audit trail shows the
                         guard's rejections as well as the calls.
"""
from __future__ import annotations

import json
from typing import Any

from claude_agent_sdk import HookMatcher

from . import config, policy_engine as pe, store
from .tools import ALLOWED_TOOLS


def _log(entry: dict[str, Any]) -> None:
    config.ensure_dirs()
    with config.AUDIT_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")


def _deny(reason: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


async def audit_hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    tool_input = input_data.get("tool_input") or {}
    _log({"at": store.now_iso(), "event": "PreToolUse",
          "session_id": input_data.get("session_id"), "tool_use_id": tool_use_id,
          "tool": input_data.get("tool_name"),
          "claim_id": tool_input.get("claim_id") if isinstance(tool_input, dict) else None,
          "input": json.dumps(tool_input, default=str)[:1500]})
    return {}


async def allowlist_guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    name = input_data.get("tool_name")
    if name not in ALLOWED_TOOLS:
        _log({"at": store.now_iso(), "event": "denied", "tool": name, "why": "not allow-listed"})
        return _deny(f"Tool {name!r} is not allowed for the expense reviewer. "
                     f"Use only: {', '.join(t.split('__')[-1] for t in ALLOWED_TOOLS)}.")
    return {}


async def reply_guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    """Block save_decision when the reply or decision breaks a hard stop."""
    args = input_data.get("tool_input") or {}
    claim = store.load_claim(str(args.get("claim_id", "")).strip().upper())
    if claim is None:
        return {}   # the tool itself will return a helpful "no such claim" error
    problems = pe.reply_violations(str(args.get("reply_to_employee", "")), claim)
    decision = args.get("decision")
    if decision == "approve" and "prohibited_item" in (args.get("flags") or []):
        problems.append("HARD STOP: approving an item flagged as prohibited (EX-205)")
    try:
        claimed = pe.to_usd(claim["amount"], claim["currency"])
        if float(args.get("approved_amount_usd") or 0) > claimed:
            problems.append(f"HARD STOP: recommends more than the claimed {claimed:.2f} USD")
    except (pe.PolicyError, TypeError, ValueError):
        pass
    if not problems:
        return {}
    _log({"at": store.now_iso(), "event": "denied", "tool": input_data.get("tool_name"),
          "claim_id": claim["id"], "why": problems})
    return _deny("Blocked by the hard-stop guard: " + "; ".join(problems) +
                 ". Rewrite the reply (address the employee by first name, give the reason and "
                 "next step, no payment promises or dates, no other employees, no accusations, "
                 "no internal flag names, sign off 'Finance Operations') and call save_decision again.")


async def result_audit_hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    resp = input_data.get("tool_response")
    text = json.dumps(resp, default=str)
    _log({"at": store.now_iso(), "event": "PostToolUse", "tool_use_id": tool_use_id,
          "tool": input_data.get("tool_name"),
          "is_error": '"is_error": true' in text or "ERROR" in text[:200],
          "response": text[:600]})
    return {}


def build_hooks() -> dict[str, list[HookMatcher]]:
    return {
        "PreToolUse": [
            HookMatcher(hooks=[audit_hook, allowlist_guard]),          # every tool call
            HookMatcher(matcher="mcp__expense__save_decision", hooks=[reply_guard]),
        ],
        "PostToolUse": [HookMatcher(hooks=[result_audit_hook])],
    }
