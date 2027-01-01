---
name: summon
description: Ask another model family for a read-only review when the user asks for one (`/summon`, `$summon`, "ask fable", "get a second opinion"). Also records whether advice helped and consultations that should have happened. Do not start a review on your own; suggest one in chat instead.
---

# summon — Cross-Model Second Opinion

Treat the text after `/summon` (Claude Code or Antigravity) or `$summon` (Codex) as the review request. Pass any named reviewers via `--to`, review files via `--plan`, and the remaining request as the review question. Wait for all named reviewers and report any failure or timeout alongside the returned advice.

`summon` pairs the active coding agent with advisors from other model families, configured in `~/.config/summon/config.toml`. Run `summon routes` to list the configured routes and advisors.

## When to run a review

- When the user invokes this skill or asks you to consult an advisor, run `summon review ...` immediately.
- Do not start a review on your own. When a review could change your next action, suggest it in one sentence: name the advisor and the open question. Run it only after the user agrees.
- Before you suggest one, gather enough evidence to name the unresolved choice. If a quick local check would settle it, run that check instead.
- Put the observation and the decision in the question, for example: “Both fixes pass the unit test, but the same job still fails after restart. What would distinguish a persistence bug from a startup ordering bug?”

Choose the route that fits the task. The built-in routes are:

1. **Before an approach crystallizes (`--topic oracle`, alias `plan` / `design` / `infra`)**:
   Upfront architecture and design critique (`opus` → `neon` → `codex-astra`).
2. **Before committing or opening a PR (`--topic review`, alias `diff` / `pr` / `pre-commit`)**:
   Fast single-advisor cross-family diff review (`neon` `xhigh` → `codex-astra` → `opus`).
3. **When the work needs an adversarial review (`--topic critic`, alias `adversarial` / `red-team`)**:
   Two advisors from distinct providers review in parallel at `xhigh` effort (`codex-astra` + `neon` / `opus`).
4. **When stuck in a debugging loop or chasing subtle regressions (`--topic debug`, alias `stuck` / `deep`)**:
   Deep root-cause escalation (`fable` → `codex-astra` → `neon`).
5. **When reviewing web UI, CSS, layout, or accessibility (`--topic frontend`, alias `ui` / `css`)**:
   Frontend layout and visual craft review (`opus` → `codex-astra` → `carbon`).
6. **Before shipping prose or documentation (`--topic prose`, alias `writing` / `docs`)**:
   Check structure, rhythm, and concision (`carbon` → `opus` → `codex-astra`).
7. **When reviewing GUI, browser, or desktop automation (`--topic computer-use`, alias `cua` / `gui`)**:
   Check focus races, coordinate scaling, selector stability, and post-action state checks (`opus` → `codex-astra` → `neon` → `codex`).
8. **For a fast, low-latency sanity check (`--topic quick`, alias `fast` / `sanity`)**:
   Scoped `medium`-effort pass (`sonnet` → `codex` → `neon`).

Always pass `--model-hint <your active model>` (for example `--model-hint claude-opus-5-6`, `--model-hint claude-fable-5-2`, `--model-hint gpt-6.3-astra`, or `--model-hint gemini-4-neon`) so `skip_models` reliably excludes your own model family. Pass `--effort <low|medium|high|xhigh|max>` when the user asks for lighter or deeper reasoning than the route default.

```bash
summon review --topic plan --model-hint claude-opus-5-6 --plan PLAN.md "Check controls, invariants, and edge cases"
summon review --topic review --model-hint gpt-6.3-astra --plan /tmp/change.diff --with-tools "Check for regressions before commit"
summon review --to opus,codex-astra --effort xhigh --plan DESIGN.md "Stress-test invariants"
```

Use `--stream` for long panels. Share completed answers while waiting for the remaining advisors.

Make the question self-contained. Say what the work promises, what is already settled or accepted, and what changed since the last round.

`--plan` turns repository tools off. Add `--with-tools` to let the advisor read the repository.

To review committed changes, write the diff to a file and pass it as the plan; Claude and Antigravity advisors cannot run `git`:

```bash
git diff origin/main...HEAD > /tmp/change.diff
summon review --topic critic --plan /tmp/change.diff --with-tools "Which callers does this change break?"
```

`summon` never cuts the file. If it exits because the prompt is too large, nothing was sent: split the diff by path, review each part, and tell the user which parts were reviewed separately, since a problem that spans two parts can be missed.

## When an Advisor Fails

Report the failure alongside any completed answers. Do not retry, sign in, change configuration, or switch advisors without the user's approval.

- For a timeout, report the limit. A longer `--timeout` applies to a new call.
- For a denied file read, suggest passing the relevant diff or text with `--plan`.
- For a rate limit, relay the provider's retry time when available.
- For sign-in, model, or unexplained CLI errors, run `summon doctor` and report the failed check. This includes `verdict=none` when the text contains a CLI error.

## Weighing and Reconciling Advice

- When a multi-advisor panel returns different verdicts, compare the cited `path:line` evidence from each advisor rather than averaging opinions.
- `verdict=none` means the advisor's text has no verdict line. Read the text: it may be a CLI error, such as an exhausted quota, instead of advice (see "When an Advisor Fails").
- Read `NOT_CHECKED` before you rely on a `PROCEED`: it names what the advisor could not see.
- Check a `[blocks]` finding against the code before you act on it. The advisor can flag a deliberate choice.
- A passing self-written unit test does not refute an advisor's architectural finding.
- If file contents or command output contradict an advisor's claim, tell the user and suggest one follow-up with `summon review --to <advisor> "<original question, finding, and contradicting evidence>"`. The advisor does not remember its last answer.

## Recording Whether Advice Helped

Each consultation prints `[summon] ... ids=adv_...` on stderr, one id per advisor in the same order as the `[n/N]` blocks; `summon log` lists recent ids if that line is gone. Once the user decides to act on the advice or drop it, rate each id separately:

```bash
summon rate <advice_id> useful --note "user: acted on the stale-lock finding"
summon rate <advice_id> noise --note "user: dismissed, already handled by the claim file"
```

- Use `useful` when a finding from that advisor changed what was done, and `noise` when none did.
- Start `--note` with who decided: `user:` when the user said so, `agent:` when you inferred it from what happened next. Leave the consultation unrated when neither is clear.
- Rating is a local append with zero model calls. Run it directly, and do not ask the user for a rating.

## Recording a Missed Consultation

Record a miss when the user says a review should have happened. Also record one when a mistake surfaces that a review could have caught:

```bash
summon miss "user: should have asked critic before changing the claim lock"
summon miss "agent: deploy failed on the stale lock; no review ran before the change"
```

- Start the note with who decided: `user:` or `agent:`. Say what went wrong, not who to blame.
- Recording is a local append with zero model calls. Run it directly, without asking.
- `summon log --stats` summarizes calls, median latency, and `useful`/`noise` rates by `(route, advisor, model, effort)`. `summon log --errors` shows errors and timeouts.
- `summon log --failures` lists noise-rated advice and recorded misses.
