---
name: summon
description: Consult another model for a read-only review or delegate a single-writer task. Propose a review when choosing between approaches before costly work, when evidence contradicts the plan, or when a different fix produces the same failure. Run explicit user requests directly and get approval for agent-initiated calls.
---

# summon — Task-Routed Cross-Model Advisor

Treat the text after `/summon` (Claude Code or Antigravity) or `$summon` (Codex) as the review request. Pass any named reviewers via `--to`, review files via `--plan`, and the remaining request as the review question. Wait for all named reviewers and report any failure or timeout alongside the returned advice.

When the user invokes this skill or explicitly asks you to consult an advisor, run `summon review -y ...` immediately. If the user asks only for a proposal, use `--propose`. When you initiate a consultation, including a follow-up, use `summon review --propose ...` and wait for the user's decision.

`summon` pairs the active coding agent with orthogonal advisors configured in `~/.config/summon/config.toml` (by default `fable` as the oracle, `codex-astra` + `carbon` as the critic panel, `neon` for prose).

## When to propose a review

Gather enough evidence to name the unresolved choice. If a quick local check would settle it, run that check first. Otherwise, propose a review when the answer could change your next action. Include the observation and the decision in the question, for example, “Both fixes pass the unit test, but the same job still fails after restart. What would distinguish a persistence bug from a startup ordering bug?”

Choose the route that fits the task:

1. **Before an approach crystallizes, when stuck, or before declaring done (`--topic oracle`, alias `plan` / `infra`)**:
   After quick orientation and *before* writing code or launching training/evals, ask the oracle (Fable by default) to stress-test problem framing, single-writer invariants, state-machine exits, and simpler mechanisms.
2. **When the work needs an adversarial review (`--topic critic`, alias `adversarial`)**:
   Two non-Claude advisors (`codex-astra` + `carbon` by default) review independently and the panel reports agreement.
3. **When delegating GUI, browser, or desktop actions (`summon run --topic computer-use`)**:
   Use `summon run` (single-writer execution) when you want a specialist CLI like `codex` to perform a computer-use or bounded action task instead of giving read-only advice. Wait for it to finish before touching the same files or UI.
4. **Before shipping prose or documentation (`summon review --topic prose`)**:
   Summon `--topic prose` to check structure, rhythm, and concision.

## Propose -> User Confirm -> Execute Workflow

An agent-initiated proposal spends **0 tokens** and prints a `prop_...` ID:

```bash
# 1. Propose consulting the configured plan panel (0 tokens spent)
summon review --propose --topic plan --plan PLAN.md "Check controls, invariants, and edge cases"

# 2. Propose delegating a single-writer action (e.g. computer-use to codex; 0 tokens spent)
summon run --propose --topic computer-use "Click Export in Safari and verify ~/Downloads/report.csv"

# Or propose explicit parallel review advisors
summon review --propose --to fable,codex-astra --plan DESIGN.md "Stress-test invariants"
```

When `summon` outputs `APPROVAL REQUIRED`:
1. **Stop and ask the user in one concise sentence**: state which advisor(s) will be called, why, and the cost mode (`single-pass` vs `repo tools`).
2. Based on the user's reply:
   - Approved as-is -> `summon confirm <prop_id>`
   - User picks a different advisor -> `summon confirm <prop_id> --to <advisor>`
   - User declines -> `summon skip <prop_id> --reason "<user reason>"` and proceed immediately.

## Weighing and Reconciling Advice

- When a multi-advisor panel returns `agreement: SPLIT`, compare the cited `path:line` evidence from each advisor rather than averaging opinions.
- A passing self-written unit test does not refute an advisor's architectural finding.
- If file contents or command output contradict an advisor's claim, propose one follow-up with `summon review --propose --to <advisor> --reconcile "<evidence>"`.
