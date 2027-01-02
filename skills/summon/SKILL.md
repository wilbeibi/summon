---
name: summon
description: Ask another model family for a read-only review when the user asks for one (`/summon`, `$summon`, "ask fable", "get a second opinion"). Also records whether advice helped and consultations that should have happened. Do not start a review on your own; suggest one in chat instead.
---

# summon

Treat the text after `/summon` or `$summon` as the review request: pass named reviewers via `--to`, files via `--plan`, and the rest as the question. Wait for all reviewers and report any failure alongside completed advice.

## When to Run

- Run `summon review ...` immediately when asked. Never start a review unasked — suggest it in one sentence (advisor + open question) and wait for agreement.
- Check local evidence first; make the question self-contained (observation, settled constraints, unresolved choice).
- Run `summon routes` for configured routes and advisors, and `summon review --help` for all flags.

## Commands

Pass `--model-hint <active-model>` (REQUIRED from multi-model CLIs like Claude Code) so `skip_models` excludes your own model family.

```bash
summon review --topic oracle --model-hint <active-model> --plan PLAN.md "Check invariants and edge cases"
git diff origin/main...HEAD > /tmp/change.diff
summon review --topic review --model-hint <active-model> --plan /tmp/change.diff --with-tools "Which callers break?"
summon review --topic critic --model-hint <active-model> --stream "Stress-test failure paths"
```

- `--plan` turns repo tools off; add `--with-tools` to let the advisor read the repository. Claude and Antigravity advisors cannot run `git`, so pass diffs via `--plan`.
- `summon` never cuts a prompt. If it exits because the input is too large, nothing was sent: split by path and state what was reviewed separately.
- A review can run for up to 30 minutes. Do not pass `--timeout` to fit a shell limit. Start a long review in the background, or let your shell tool move it there. Then wait for it; do not stop it. With a panel, add `--stream` so finished answers print while a slow advisor runs.

## Failures & Weighing Advice

- On failure, timeout, or rate limit, report it with any completed answers. Do not retry, sign in, edit config, or switch advisors without approval.
- For auth, model, or unexplained CLI errors (including `verdict=none` containing a CLI error), run `summon doctor` and report the failed check.
- Compare cited `path:line` evidence across panels instead of averaging verdicts; read `NOT_CHECKED` before trusting `PROCEED`; verify `[blocks]` against the code; a self-written unit test does not refute an architectural finding.
- Advisors are stateless: a follow-up must repeat the question, finding, and contradicting evidence.

## Rating & Misses

Rating and recording misses are local appends (zero model calls) — run directly without asking, prefixing notes with `user:` or `agent:`.

```bash
summon rate <advice_id> useful --note "user: acted on the stale-lock finding"
summon rate <advice_id> noise --note "user: dismissed, already handled"
summon miss "agent: deploy failed on stale lock; no review ran before change"
```

- Get `<advice_id>` from stderr (`ids=adv_...`, matching `[n/N]` order) or `summon log`. Rate `useful` only when a finding changed what was done; leave unrated when unclear.
- Inspect history with `summon log --stats`, `summon log --errors`, and `summon log --failures`.
