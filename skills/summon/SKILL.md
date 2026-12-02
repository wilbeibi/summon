---
name: summon
description: Summon one or multiple cross-model advisors (Fable, Carbon, Codex, Opus) for upfront plan/experiment design, infrastructure invariants, computer-use debugging, or prose review. Emits a 0-token proposal first so the user can confirm, retarget, or skip.
---

# summon — Task-Routed Cross-Model Advisor

Treat the text after `/summon` (Claude Code or Antigravity) or `$summon` (Codex) as the review request. Pass any named reviewers via `--to`, review files via `--plan`, and the remaining request as the review question. Wait for all named reviewers and report any failure or timeout alongside the returned advice.

`summon` pairs fast execution/hill-climbing (`Neon`, `Codex`) with orthogonal high-creativity or domain-specialist advisors (`Fable`, `Carbon`, `Codex`, `Opus`) configured in `~/.config/summon/config.toml`.

## Cognitive Moments to Summon an Advisor

Choose a route based on the decision the user is making:

1. **Before approach or experiment design crystallizes (`--topic plan`)**:
   After quick orientation (reading files, seeing what exists) and *before* writing code or launching training/evals, summon the **`fable + carbon` panel** (`--topic plan` / `--plan <path>`). They excel at proposing higher-leverage experimental controls, ablations, and simpler architectures.
2. **Before multi-file systems or state changes (`--topic infra`)**:
   Summon `fable` (or `codex` when you are `fable`) to check single-writer invariants, state-machine exits, and rollout safety.
3. **When stuck on GUI, browser, or shell mechanics (`--topic computer-use`)**:
   After >=2 failed attempts on coordinates, focus, or selectors, summon `codex`.
4. **Before shipping prose or documentation (`--topic prose`)**:
   Summon `carbon` (or `opus` when you are `carbon`) to check structure, rhythm, and concision.

## Propose -> User Confirm -> Execute Workflow

By default (`approval.mode = "propose"`), running `summon` spends **0 tokens** and prints a `prop_...` ID:

```bash
# 1. Propose consulting the Fable + Carbon panel on a plan or Obsidian requirements note (0 tokens spent)
summon review --topic plan --plan PLAN.md "Check ablation controls and edge cases"
summon review --plan "$HOME/Vault/Meta-Obsidian/FreshRSS 与 Obsidian 剪藏阅读需求.md" "检查状态单写者归属与更简方案"

# Or propose explicit parallel advisors
summon review --to fable,carbon --plan DESIGN.md "Stress-test invariants"
```

When `summon` outputs `APPROVAL REQUIRED`:
1. **Stop and ask the user in one concise sentence**: state which advisor(s) will be called, why, and the cost mode (`single-pass` vs `repo tools`).
2. Based on the user's reply:
   - Approved as-is -> `summon confirm <prop_id>`
   - User picks a different advisor -> `summon confirm <prop_id> --to <advisor>`
   - User declines -> `summon skip <prop_id> --reason "<user reason>"` and proceed immediately.
3. Pass `-y` (`summon review -y ...`) **only** when the user explicitly asked you to call the advisor in their message.

## Weighing and Reconciling Advice

- When a multi-advisor panel returns `agreement: SPLIT`, compare the cited `path:line` evidence from each advisor rather than averaging opinions.
- A passing self-written unit test does not refute an advisor's architectural finding.
- If primary evidence (file contents or command output) contradicts an advisor claim, run **one** reconcile call (`summon review -y --to <advisor> --reconcile "foo.py:42 shows X, whereas advice assumed Y"`) to break the tie on evidence.
