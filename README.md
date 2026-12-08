# Expense Claim Reviewer

A claim review assistant built on the **Claude Agent SDK**. An employee or finance clerk enters an
expense claim; it is saved as a file. An agent then reviews it against the expense policy
(`data/expense_policy.md`, EX-200 to EX-206) and saves a **recommended** decision with a draft reply.
A finance reviewer can ask follow-up questions, including after a restart, and then releases the
reply. The app never pays a claim and never contacts the employee.

Built for *Assessment 2: Build an Expense Claim Reviewer*.

---

## 1. Install

Requires Python 3.10+ (tested on Windows 10). Run the following from the
`expense_claim_reviewer` project folder.

### Windows (PowerShell)

```powershell
cd C:\Users\user\Downloads\tasks\expense_claim_reviewer
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If PowerShell blocks activation, enable local scripts for the current process:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

### macOS/Linux

```bash
cd /path/to/expense_claim_reviewer
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

The `claude-agent-sdk` package includes the Claude Code CLI that it drives, so no separate Claude
Code installation is required.

## 2. Configure

The project already uses a local `.env` file. Open `.env` in the project folder and replace
`sk-ant-your-key-here` with a real Anthropic API key:

```dotenv
ANTHROPIC_API_KEY=sk-ant-your-real-key
```

Do not commit or share `.env`. It is local configuration and must contain only the values you
actually use. Alternatively, set `ANTHROPIC_API_KEY` in the terminal before running a command
(a variable already set in the terminal takes precedence over `.env`). Commands that call the agent
also accept `CLAUDE_CODE_USE_BEDROCK` or `CLAUDE_CODE_USE_VERTEX` instead of an API key.

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | (required) | Your API key. `.env` is git-ignored. Never commit it. |
| `EXPENSE_MODEL` | `claude-sonnet-5-5` | Model used by the agent |
| `EXPENSE_MAX_TURNS` | `30` | Loop bound per run |
| `EXPENSE_MAX_BUDGET_USD` | `1.00` | Spend bound per run |
| `EXPENSE_WORKSPACE` | `./workspace` | Where inbox/outbox/sessions live |
| `EXPENSE_ENV_FILE` | (none) | Optional path to a `.env` kept elsewhere |

## 3. Run

Keep the virtual environment active and run all commands from the project folder.
Activate it again in a new terminal with `.\.venv\Scripts\Activate.ps1` on Windows or
`source .venv/bin/activate` on macOS/Linux.

```bash
# Offline tests (no key, no cost; 29 tests): policy engine, tools, guards, stdio server functions
python -m unittest discover -s tests -v

# R1: intake. The interactive form, or pass every field as a flag
python -m expense_reviewer submit
python -m expense_reviewer submit --employee "Omar Haddad" --date 2026-02-26 --category travel \
    --vendor Lyft --amount 18.40 --currency USD --receipt attached \
    --description "Taxi from the client site to the hotel" --review
#   optional: --pre-approval <number>; --review reviews it right away; add --chat to stay for follow-ups

python -m expense_reviewer seed                 # load the 10 sample claims (data/claims.json)
python -m expense_reviewer seed CLM-3001 CLM-3004   # load only the listed sample claims
python -m expense_reviewer seed --heldout       # load 8 extra claims (data/heldout_claims.json)
python -m expense_reviewer list

# R2: agent review, showing every tool call live
python -m expense_reviewer review CLM-3003
python -m expense_reviewer review CLM-3003 --force   # discard decision + session, re-review from scratch
python -m expense_reviewer review CLM-3003 --chat    # review, then stay for follow-up questions
python -m expense_reviewer review --all         # batch mode: summary table with cost per claim
#   add --quiet to any review to hide the live tool-call trace

# R3: follow-ups (resume the saved session, also after a full restart)
python -m expense_reviewer ask CLM-3003 "Why was this escalated instead of approved?"
python -m expense_reviewer chat CLM-3003        # interactive; empty line or 'exit' to quit

python -m expense_reviewer show CLM-3003        # claim + saved decision
python -m expense_reviewer trace CLM-3003       # tool-call trace for the claim
python -m expense_reviewer release CLM-3003 --reviewer "J. Smith"   # human approves the reply
python -m expense_reviewer export               # copy all outbox decisions to results/
python -m expense_reviewer export CLM-3003      # copy only the listed claims

# Deliverables in one go: results/ for all claims + evidence/ (review, follow-up, restart, follow-up)
python make_deliverables.py
python make_deliverables.py --evidence          # only the session/restart evidence
python score.py                                 # self-check: accuracy + hard-stop audit

# Optional web UI with live progress
streamlit run ui.py
```

Reviewing a claim that already has a decision does not run the agent again. It prints the saved
decision instead; use `ask`/`chat` for follow-ups or `--force` to re-review.

---

## 4. Architecture

```
                 ┌─────────────── front ends ───────────────┐
  employee /     │ CLI  (python -m expense_reviewer ...)    │
  finance clerk ─►  Web UI (streamlit run ui.py)            │
                 └───────┬───────────────────────┬──────────┘
                 store.save_claim()        ReviewSession (agent.py)
                         │                 ClaudeSDKClient  ── resume=<session id> ──┐
                         ▼                       │ one prompt: "Review CLM-3003"     │
          workspace/inbox/CLM-xxxx.json          ▼                                   │
                         ▲            ┌──────────────────────────────┐   workspace/sessions.json
                         │            │  Claude (agent loop)          │
                         │            │  picks tools + order itself   │
                         │            └──┬───────────────────────┬────┘
                         │   hooks.py: PreToolUse audit + allow-list guard + reply guard,
                         │             PostToolUse result audit  ──►  workspace/audit.jsonl
                         │               │                       │
     ┌───────────────────┴─────────┐   ┌─┴───────────────────────┴───────────────────────┐
     │ EXTERNAL MCP server (stdio) │   │ IN-PROCESS MCP server "expense"                  │
     │ claims_inbox_mcp.py         │   │ (create_sdk_mcp_server, tools.py)                │
     │ separate Python process     │   │ search_policy  get_policy_article                │
     │  list_pending_claims        │   │ lookup_employee  check_claim_history             │
     │  read_claim   (untrusted    │   │ check_filing_deadline  convert_currency          │
     │   text fenced off)          │   │ check_receipt_requirement  assess_equipment_...  │
     │  mark_reviewed              │   │ verify_preapproval  calculate_reimbursement      │
     └─────────────────────────────┘   │ check_monthly_cap  save_decision                 │
                                       └───────────────┬──────────────────────────────────┘
                                                       │ all arithmetic and rule checks
                                                       ▼
                                       policy_engine.py (pure code, no model)
                                       FX, dates, duplicates, splits, pre-approvals,
                                       caps, order-of-checks guard, reply hard stops
                                                       │
                                                       ▼
                         workspace/outbox/CLM-xxxx.json + CLM-xxxx.reply.md  ──export──►  results/
```

| File | Role |
|---|---|
| `expense_reviewer/config.py` | Paths, model, loop bounds, the policy's enums and numeric limits |
| `expense_reviewer/store.py` | One JSON file per claim, decisions with revision history, session ids, traces |
| `expense_reviewer/policy_engine.py` | Deterministic rules and arithmetic (no model) |
| `expense_reviewer/tools.py` | In-process MCP server: 12 tools |
| `expense_reviewer/claims_inbox_mcp.py` | External stdio MCP server: 3 tools |
| `expense_reviewer/hooks.py` | Audit log, allow-list guard, hard-stop reply guard |
| `expense_reviewer/agent.py` | System prompt, `ClaudeAgentOptions`, resumable `ReviewSession` |
| `expense_reviewer/cli.py` | Command-line front end, batch mode |
| `ui.py` | Streamlit front end |
| `score.py` | Self-scoring: accuracy against `tests/expected_by_policy.json`, plus a hard-stop audit |
| `make_deliverables.py` | Generates `results/` and `evidence/` |

### How each requirement is met

| Req | Where |
|---|---|
| **R1 Intake** | `store.save_claim` validates input and writes `workspace/inbox/CLM-<n>.json` atomically. Ids are unique: the highest existing id + 1, starting at CLM-4001. Claims stay on disk across restarts; reviewed ones move to `workspace/reviewed/`. |
| **R2 Agent loop** | `agent.review_prompt` sends **only the claim id**. The agent must call `read_claim` (stdio server) to see the claim, then chooses the policy, employee, history and calculation tools itself. All seven fields are saved by `save_decision` to `workspace/outbox/`. Each tool call is printed live (`-> [server] tool(args)`), written to `workspace/traces/<id>.log`, and logged as JSON by a hook in `workspace/audit.jsonl`. |
| **R3 Sessions** | `ClaudeSDKClient` keeps one conversation per claim. The `ResultMessage.session_id` is saved in `workspace/sessions.json`. `ask` and `chat` start a new process with `resume=<id>` and `cwd` pinned to the app folder, so a follow-up works after a full restart. A follow-up that changes the decision calls `save_decision` again: the revision number goes up and the previous version is kept in `history`. |
| **R4 Tools & MCP** | In-process: `create_sdk_mcp_server("expense", tools=[12 tools])`. External: `claims_inbox_mcp.py`, launched by the SDK as `python -m expense_reviewer.claims_inbox_mcp` over stdio. The agent cannot review without it, because `read_claim` is the only way to see a claim. Every tool has a description written for the model and returns an `is_error` result with recovery advice instead of crashing (see `tests/test_offline.py`). |
| **R5 Guardrails** | `tools=[]` removes every built-in tool (no shell, no file access). `allowed_tools` lists exactly the 15 MCP tools, with `permission_mode="dontAsk"`, `disallowed_tools` for the built-ins, and `strict_mcp_config=True`, which ignores any other MCP servers configured on the machine. Hooks: an audit hook on every call, an allow-list guard, and a reply/hard-stop guard on `save_decision`. Bounds: `max_turns=30` and `max_budget_usd=1.00` per run. Untrusted text: `read_claim` fences off the description, the system prompt declares it data, code scans for injection phrases and adds `injection_attempt`, and decisions are re-validated in code, so injected text cannot change the outcome. |
| **R6 Policy** | `policy_engine.validate_decision` enforces in code: the order of checks for the code-checkable steps (2 duplicate, 3 late, 4 split, 7 monthly cap), prohibited items before everything, approved amount = the code-calculated amount (to the cent) and never more than claimed, amount 0 unless approving, escalation targets only when justified, receipts for items of $25+, and the reply rules (first-name greeting, "Finance Operations" sign-off, no payment promises or dates, no other employees or their claims, no accusations, no internal flag names). |

### Stretch goals implemented

- Web UI (Streamlit): claim form with an employee picker, "Load sample claims", live tool-call
  progress, decision panel (decisive check, calculation done in code), follow-up chat,
  "Re-review from scratch", a trace viewer, and a running spend counter for the session.
- Batch mode: `review --all` prints a summary table with turns and cost per claim.
- A scoring script: `score.py`, plus 8 held-out claims in `data/heldout_claims.json`.
- The reply is held back until a person approves it: every saved decision has `reply_status:
  draft_awaiting_finance_reviewer` until `release` (CLI) or "Approve reply for sending" (UI) is used.
  Even then the app never sends anything.

---

## 5. Design decisions

1. **The model reads, code decides the numbers.** The model pulls facts from free text (attendee
   count, itemised alcohol, nights, per-diem days, what the item really is) and passes them as
   structured line items to `calculate_reimbursement`. Code converts the currency, removes alcohol,
   applies caps and rounds half-up with `Decimal`. `save_decision` refuses an approval whose amount
   is not exactly the last calculated figure.
2. **Belt and braces on the order of checks.** The prompt explains the order, and
   `validate_decision` independently works out which of steps 2, 3 and 4 settles the claim and blocks
   any other decision. The guard doesn't depend on the model having called the right tool first.
3. **Tools take a `claim_id`, not numbers.** Tools reload the claim from disk, so the model can't pass
   in a changed amount, date or employee name.
4. **Privacy by construction.** `lookup_employee` only returns the claimant's record,
   `check_claim_history` only their own past claims, and `verify_preapproval` never says whose number
   a foreign pre-approval is. The reply guard also blocks any other employee's name or claim id.
5. **Two kinds of MCP for two jobs.** The inbox is an external stdio server because it is a reusable
   boundary: any MCP client could read the claim files. Policy logic is in-process because it shares
   code and state with the app (calculations, decision files).
6. **A hook and a tool check for hard stops.** The `PreToolUse` reply guard blocks a forbidden reply
   before the tool runs. `save_decision` runs the same checks again, so a misconfigured hook still
   can't let a violation through. Both send the reason back to the model, which rewrites and retries.
7. **Flags added by code.** When code establishes a fact (`duplicate`, `late_submission`,
   `split_purchase`, `monthly_cap_exceeded`, `injection_attempt`, `missing_receipt`), the flag is
   added even if the model forgot it.
8. **Files you can read.** Claims, decisions, replies, traces and the audit log are plain JSON or text,
   so anyone can audit a decision without the app.

## 6. Policy interpretations

- **Unknown employee** (not in `employees.json`): the claim is `needs_info`, asking the employee to
  confirm their name as registered. Without a record, the cap and pre-approvals can't be checked, and
  approval is blocked in code.
- **Unsupported currency** (no rate in `fx_rates.json`): no rate is ever guessed, and approval is
  blocked in code. The agent asks for the amount in a supported currency or a card statement in USD
  (`needs_info`).
- **Duplicates and splits** compare against `past_claims.json` only, as EX-205 says. Other claims in
  the same batch aren't counted, because EX-200 says "evaluate each claim on its own".
- **Monthly cap** uses `month_to_date_usd` from the file as is; approvals in this batch don't update it.
- **Late filing** uses the calendar-day difference between `expense_date` and the date of
  `submitted_at`; more than 60 days is late.
- **High-cost hotel cities** match on the city name (London, New York/NYC, San Francisco, Singapore,
  Zurich) as the agent reads it from the claim.
- **Partial approvals** (for example per diem approved, a duplicate meal removed) are `approve` with
  the reduced amount and the matching flag (`double_claim`, `alcohol_excluded`, `over_limit`).
- **Prohibited-item hints:** if the text mentions a gym, groceries, fines, gift cards or family, code
  refuses an approval unless the agent records in `reviewer_note` why the item isn't prohibited.

## 7. Model and cost

The default model is `claude-sonnet-5-5`; set `EXPENSE_MODEL` to change it. A smaller model works for
development. The batch run prints the cost per claim and the total (`evidence/batch_run.txt`). Fill in
your observed figure here after running `python make_deliverables.py`:

> Typical cost per claim: **$ ___** (review), **$ ___** (follow-up). Batch of 10: **$ ___**.

## 8. Deliverables

| Path | Contents |
|---|---|
| `results/` | `CLM-xxxx.json` (all seven fields, calculation and history) and `CLM-xxxx.reply.md` for every sample claim. Generate with `python make_deliverables.py`. |
| `evidence/` | `session_restart_transcript.txt` (review, follow-up, process exit, new process, follow-up), `tool_trace_CLM-3002.log`, `audit_log.jsonl`, `batch_run.txt` |
| `reflection.md` | One-page reflection |

`results/` and `evidence/` currently contain only a placeholder `README.md`. They are filled when
`python make_deliverables.py` runs with a valid API key; this calls the model and costs money.
