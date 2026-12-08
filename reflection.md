# Reflection

> Draft. Update the bracketed parts with what you observed in your own run (`evidence/batch_run.txt`, `python score.py`).

## Which results am I least sure of, and why?

- **CLM-3010 (per diem plus hotel dinner).** The right amount ($300.00) depends on the model reading
  from free text that the 17 February dinner falls inside the per-diem days, and passing it as
  `not_reimbursable / per_diem_overlap`. Code can do the arithmetic, but it can't check the reading.
  If the agent had treated the dinner as a separate business meal, the calculator would have
  returned $349.50 and the guard would have accepted it.
- **CLM-3004 (someone else's pre-approval).** The decision (`needs_info`) is enforced well, but the
  reply has to explain why without revealing whose PA-5002 is. The guard blocks names and other
  people's claim ids, but a vague phrase such as "that number belongs to a colleague" would get
  through.
- **Held-out CLM-3106 (unknown employee).** The policy doesn't cover this. `needs_info` is my
  interpretation; another reader could say `escalate`.
- [Add any claim where your run disagreed with `score.py`, and why.]

## One thing I enforce in code that I first tried to enforce in the prompt

**The order of checks.** The system prompt lists the eight steps and says "the first check that
settles the claim wins". That works most of the time, but it is exactly the kind of instruction a
model drops when a later problem is more visible. CLM-3007 has a missing receipt, which looks like an
obvious `needs_info`, but it is also a duplicate of C-9004, and the duplicate check comes first. So
`policy_engine.validate_decision` now independently works out whether step 2, 3 or 4 settles the
claim, from the data files alone. `save_decision` refuses any other decision and explains which step
applies. The model then corrects itself on the next turn.
[Note what you saw in `workspace/audit.jsonl`: how many `save_decision` calls were refused and for
what reason.]

The amount works the same way. The prompt says "never do the arithmetic yourself", but the real
control is that an approval must equal the last `calculate_reimbursement` result to the cent.

## What I would change before letting this tell employees about their claims directly

1. **Keep a person in the loop for anything except clean approvals.** Today every reply waits for
   `release`. I would allow auto-release only for `approve` decisions with no flags, and keep sampling
   those for audit.
2. **Use a semantic reply check as well as the regexes.** The regexes catch forbidden words, not tone
   or paraphrase ("a colleague's approval"). I would add a second, independent model pass (a reviewer
   subagent) that only checks the reply against the EX-200 reply rules, then keep the code guard as
   the final gate.
3. **Use structured intake instead of free text.** Attendees, itemised alcohol, nights and per-diem
   days should be form fields with receipt OCR, so the decisive facts aren't left to the model reading
   a story.
4. **Load real data and keep it current.** Month-to-date spend must be live, not a file snapshot.
   Pre-approvals and past claims should come from the system of record over an authenticated MCP
   server, with access scoped to the claimant.
5. **Evaluation before rollout.** Build a larger held-out set (this repo has 8) covering every rule
   combination, and run it in CI so a prompt or model change can't quietly lower accuracy.
