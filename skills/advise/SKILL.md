---
name: advise
description: Consult a task-routed cross-model advisor (Codex, Fable/Opus, Gemini Carbon) for architecture/infra design, computer-use debugging, prose/writing review, or second-opinion verification before committing to an approach or declaring work complete.
---

# advise — Task-Routed Cross-Model Advisor

`advise` routes your consultation to an orthogonal frontier model (`codex`, `fable`, `opus`, `gemini`) based on the task domain configured in `~/.config/advise/config.toml`, automatically forwarding your current session's structured tool ledger and Git diff so the advisor sees primary evidence rather than a self-summary.

## When to Call `advise`

1. **Before substantive work on non-trivial tasks**: Do brief orientation first (locate files, inspect types), then call `advise` *before* multi-file edits, state/schema changes, or committing to an approach.
2. **When stuck or pivoting**: After >=2 failed attempts, unexpected UI/browser behavior, or conflicting observations.
3. **Before declaring completion on high-stakes work**: Make your work durable on disk first, then call `advise` to verify missed callers or edge cases.

## Commands

Pass `--topic <domain>` so `~/.config/advise/config.toml` picks the right specialist model for your task:

```bash
# Inspect active task routes (`computer-use`, `infra`, `prose`, ...)
advise routes --plain

# Consult by task domain (recommended)
advise --topic infra "Check single-writer invariants and failure exits before I implement X"
advise --topic computer-use "Window focus race when clicking browser permission sheet"
advise --topic prose "Tighten opening paragraph without losing author voice"

# Deep multi-file check inside Herdr (`hc`)
advise --deep --topic infra "Verify all callers of X across the repository"
```

## Weighing and Reconciling Advice

- Give `FINDINGS` serious weight. A passing self-written unit test does not refute an architectural finding — it may mean the test does not exercise the boundary the advisor named.
- Honor `IGNORE_IF` when primary repository facts satisfy that condition.
- If primary-source evidence (actual file lines or command output) contradicts a specific advisor claim, do not silently ignore or blindly obey: run **one** reconcile call (`advise --topic <domain> --reconcile "File foo.py:42 shows X, whereas prior advice assumed Y — which constraint wins?"`) and resolve the tie on evidence.
