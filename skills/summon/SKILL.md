---
name: summon
description: Consult configured cross-model advisors (opus, codex, gemini) for plan, infrastructure, computer-use, or prose review. Run explicit user requests immediately. Ask for approval when suggesting a review.
---

# summon — Task-Routed Cross-Model Advisor

Treat the text after `/summon` (Claude Code or Antigravity) or `$summon` (Codex) as the review request. Pass any named reviewers via `--to`, review files via `--plan`, and the remaining request as the review question. Wait for all named reviewers and report any failure or timeout alongside the returned advice.

When the user invokes this skill or explicitly asks you to consult an advisor, run `summon review -y ...` immediately. If the user asks only for a proposal, use `--propose`. When you initiate a consultation, including a follow-up, use `summon review --propose ...` and wait for the user's decision.

`summon` pairs the active coding agent with orthogonal advisors configured in `~/.config/summon/config.toml` (for example `opus`, `codex`, `gemini`).

## Cognitive Moments to Summon an Advisor

Choose a route based on the decision the user is making:

1. **Before approach or experiment design crystallizes (`--topic plan`)**:
   After quick orientation (reading files, seeing what exists) and *before* writing code or launching training/evals, summon the parallel panel (`--topic plan` / `--plan <path>`). Use it to stress-test problem framing, controls, and simpler architectures.
2. **Before multi-file systems or state changes (`--topic infra`)**:
   Summon an orthogonal advisor to check single-writer invariants, state-machine exits, and rollout safety.
3. **When stuck on GUI, browser, or shell mechanics (`--topic computer-use`)**:
   After >=2 failed attempts on coordinates, focus, or selectors, summon `--topic computer-use`.
4. **Before shipping prose or documentation (`--topic prose`)**:
   Summon `--topic prose` to check structure, rhythm, and concision.

## Propose -> User Confirm -> Execute Workflow

An agent-initiated proposal spends **0 tokens** and prints a `prop_...` ID:

```bash
# 1. Propose consulting the configured plan panel (0 tokens spent)
summon review --propose --topic plan --plan PLAN.md "Check controls, invariants, and edge cases"

# Or propose explicit parallel advisors
summon review --propose --to opus,codex --plan DESIGN.md "Stress-test invariants"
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
