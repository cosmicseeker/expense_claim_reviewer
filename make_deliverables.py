"""Produce results/ and evidence/ in one go (needs ANTHROPIC_API_KEY).

    python make_deliverables.py            # everything
    python make_deliverables.py --evidence # only the session/restart evidence

Every step runs the CLI as a SEPARATE PROCESS, so "restart" really means the
first process exited completely and a new one resumed the saved session.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

APP = Path(__file__).resolve().parent
EVIDENCE = APP / "evidence"
CLI = [sys.executable, "-m", "expense_reviewer"]


def run(args: list[str], log: list[str]) -> str:
    cmd = " ".join(["python -m expense_reviewer"] + [f'"{a}"' if " " in a else a for a in args])
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"\n$ {cmd}", flush=True)
    p = subprocess.run(CLI + args, cwd=APP, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    out = p.stdout + (p.stderr if p.returncode else "")
    print(out)
    log.append(f"[{stamp} UTC] $ {cmd}   (new process, exit code {p.returncode})\n{out}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--evidence", action="store_true")
    a = ap.parse_args()
    EVIDENCE.mkdir(exist_ok=True)

    if not a.evidence:
        batch: list[str] = []
        run(["seed"], batch)
        run(["review", "--all", "--quiet"], batch)
        run(["export"], batch)
        (EVIDENCE / "batch_run.txt").write_text("\n".join(batch), encoding="utf-8")

    cid = "CLM-3002"
    log: list[str] = ["# Session evidence: review, follow-up, full restart, second follow-up\n"]
    run(["seed", cid], log)
    if "already has a decision" in run(["review", cid], log):
        run(["review", cid, "--force"], log)
    run(["ask", cid, "Why was the amount reduced from what the employee claimed?"], log)
    log.append("\n===== The process above has EXITED. Everything below is a brand-new process "
               "that only has the files on disk (sessions.json) to go on. =====\n")
    run(["ask", cid, "Which claim are we discussing, who submitted it, and what exactly did "
                     "you exclude? Answer from this conversation."], log)
    run(["show", cid], log)
    (EVIDENCE / "session_restart_transcript.txt").write_text("\n".join(log), encoding="utf-8")

    trace = APP / "workspace" / "traces" / f"{cid}.log"
    if trace.exists():
        shutil.copy2(trace, EVIDENCE / f"tool_trace_{cid}.log")
    audit = APP / "workspace" / "audit.jsonl"
    if audit.exists():
        lines = [ln for ln in audit.read_text(encoding="utf-8").splitlines()]
        (EVIDENCE / "audit_log.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nEvidence written to {EVIDENCE}")


if __name__ == "__main__":
    main()
