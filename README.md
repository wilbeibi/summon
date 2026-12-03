# summon

Ask one coding agent CLI to get a read-only second opinion from another model family using your existing CLI subscriptions.

`summon` routes consultations across installed local CLIs (`claude`, `codex`, `agy`) by task domain and enforces read-only sandboxes. It runs multi-model panels in parallel and gates agent calls behind a 0-token confirmation step. The package uses only the Python 3.11+ standard library and requires no background daemon.

**Not for** autonomous code editing or pay-as-you-go API proxying. Advisors only inspect and critique; your active agent stays the single writer.

```bash
$ summon review --plan DESIGN.md "Check state-machine failure modes and simpler alternatives"
[summon proposal prop_20261202T180512Z_9a4c1e] APPROVAL REQUIRED (0 tokens spent)
  route:    infra (path:**/DESIGN.md)
  summon:   opus (claude:opus, 0/10 used in 5h)
  cost:     single-pass (--no-tools), plan=/path/to/DESIGN.md
Ask the user to confirm before running:
  Approve as-is:    summon confirm prop_20261202T180512Z_9a4c1e
  Change advisor:   summon confirm prop_20261202T180512Z_9a4c1e --to <advisor[,advisor2]>
  Skip / decline:   summon skip prop_20261202T180512Z_9a4c1e --reason "not needed"
```

When you confirm a parallel panel (`--topic plan` or `--to opus,codex`), `summon` runs each advisor concurrently in its own process group and merges their verdicts deterministically:

```text
PANEL VERDICT: ADJUST (agreement: SPLIT — opus=ADJUST, codex=PROCEED)
NOTE: Advisors disagreed. Weigh concrete path:line evidence below before acting.

=== [1/2] opus (claude:opus · 14210 ms · verdict=ADJUST) ===
VERDICT: ADJUST
FINDINGS:
- [DESIGN.md:54] Timeout exit path leaves stale lock if parent receives SIGKILL.
NEXT: Replace lock file with atomic O_CREAT|O_EXCL claim file per turn.
IGNORE_IF: Claims are already written atomically with O_EXCL.
```

## Quickstart

**Requirements:** Python 3.11+, macOS or Linux (POSIX), and at least one supported CLI installed and signed in (`claude`, `codex`, or `agy`).

1. Install `summon` from this repository:

   ```bash
   # Option A: install with uv
   uv tool install .

   # Option B: editable install with pip
   pip install -e .

   # Option C: symlink the standalone entrypoint (no packaging needed)
   mkdir -p ~/.local/bin
   ln -s "$PWD/bin/summon" ~/.local/bin/summon
   ```

2. Create your config from the example and edit `[advisors.*]` to match the CLIs and models you have installed:

   ```bash
   mkdir -p ~/.config/summon
   cp config.example.toml ~/.config/summon/config.toml
   ```

3. Verify installed CLIs, subscription auth, and configured routes:

   ```bash
   summon doctor
   summon routes
   ```

## Common Usage

### Propose, then confirm or skip

With the default `approval.mode = "propose"`, typing `summon review` at an interactive shell prompt runs immediately and logs an implicit `approved` decision. Agent calls, scripts, and piped commands hold with a 0-token proposal (`prop_...`) showing the reason (`held:`) until you confirm or skip. Pass `--propose` to preview a proposal from your shell.

```bash
# Preview a proposal routed by file path and prompt keywords (0 tokens spent)
summon review --propose --plan PLAN.md "Check failure modes and missing tests"

# Execute as proposed, retarget to specific advisor(s), or decline
summon confirm prop_20261202T180512Z_9a4c1e
summon confirm prop_20261202T180512Z_9a4c1e --to codex
summon skip prop_20261202T180512Z_9a4c1e --reason "small local edit"
```

### Run immediately

Pass `-y` when invoking `summon` directly from your shell or when you explicitly ask an agent to run a review now:

```bash
# Single-pass plan review (--plan defaults to --no-tools for low token cost)
summon review -y --to opus,codex --plan DESIGN.md "Stress-test single-writer invariants"

# Allow advisors to inspect files in the repository using read-only tools
summon review -y --topic infra --with-tools --plan DESIGN.md "Verify callers match the spec"

# Dry-run routing and budget selection without calling any model
summon route --caller claude "Debug Playwright focus race on macOS"

# Check rolling 1h global and 5h per-advisor usage caps
summon budget
```

## Use Inside a Coding Agent

A direct `/summon` or `$summon` request authorizes the review immediately (`-y`). For agent-initiated suggestions or follow-ups, the skill passes `--propose` and waits for your decision.

Symlink `skills/summon` into your agent's skills directory so the agent knows when to propose reviews and how to reconcile `SPLIT` panels:

| Agent | Skill link destination | Example prompt |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/summon` | `/summon Ask opus and codex to review DESIGN.md` |
| Antigravity | `~/.gemini/config/skills/summon` | `/summon Ask opus and codex to review DESIGN.md` |
| Codex | `~/.agents/skills/summon` | `$summon Ask opus and codex to review DESIGN.md` |

### CLI Surface

```text
summon review [flags] [question]         Propose or run a single/parallel review (default subcommand)
summon confirm <prop_id> [--to a,b]      Approve or retarget a proposal and execute it
summon skip <prop_id> [--reason "..."]   Reject a proposal and record the decision
summon route [flags] [question]          Dry-run task routing and self-exclusion
summon routes [--json|--plain]           List configured routes, fanout, and advisor caps
summon budget [--json]                   Show rolling 1h global and 5h per-advisor usage
summon doctor [--json]                   Verify config, CLI binaries, and subscription auth
summon log [-n N] [--json]               Inspect recent proposals, decisions, reviews, and ratings
summon rate <advice_id> useful|noise     Record post-hoc rating for a completed review
summon hook stop [--harness <h>]         Run opt-in Stop-hook gate (fail-open)
summon gc [--days N]                     Remove stale Stop-hook claim files
```

Key flags on `review`: `-y/--yes` (skip proposal), `--topic <route>`, `--to <a[,b]>`, `--plan <file>`, `--no-tools` / `--with-tools`, `--reconcile "<evidence>"`, `--dry-run`, `--timeout <sec>`, `-f/--force`, `--json`, `--plain`.

## Configuration and Cost Controls

All advisor profiles, routes, and caps live in `~/.config/summon/config.toml` (see [config.example.toml](config.example.toml)). Adding or changing a route requires no code changes.

- **Task routing and fanout:** Routes match by `--topic`, tool names, file path globs, and keywords. Set `fanout = 2` (or higher) on a route to consult multiple advisors in parallel.
- **Cross-family self-exclusion:** Advisors skip matching callers via `skip_callers` and `skip_models`, so an agent does not advise itself unless you pass `--to`. Set `skip_callers = []` on a profile to allow same-CLI cross-model reviews filtered only by `skip_models`.
- **Subscription auth and nested-call protection:** `claude` subprocesses strip ambient `ANTHROPIC_API_KEY` (avoiding accidental per-token API billing) and set `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1`. Every advisor subprocess receives `ADVISE_DEPTH=1` to prevent recursion.
- **Rolling quota caps:** `summon` computes `budget.max_calls_per_hour` and per-advisor `max_calls_per_5h` from `events.jsonl`. When a primary advisor hits its 5-hour cap, routing falls back to the next eligible advisor.
- **Plan mode:** `--plan <file>` sends the document (capped at 24,000 chars) and disables repository-crawling tools by default (`--no-tools`). Pass `--with-tools` when you want advisors to read other files.

## Limitations and Non-Goals

- **Read-only advice only:** Advisors run under native read-only flags (`codex exec -s read-only`, `claude --tools Read,Grep,Glob`, `agy --sandbox` with write/edit/shell tools denied). `summon run` exits with code 2 by design.
- **Local CLI subscriptions required:** `summon` shells out to installed `claude`, `codex`, and `agy` binaries. It does not talk directly to vendor HTTP APIs or manage API keys (except the optional `classifier.mode = "jev"` route fallback).
- **POSIX only:** Timeout enforcement terminates the child process group (`start_new_session=True` + `os.killpg`), which is not supported on native Windows.
- **Stop hook is opt-in:** Automatic turn-end reviews (`summon hook stop`) stay disabled until you set `stop_gate.enabled = true` and register the hook in your agent harness. Any hook error or timeout fails open (`exit 0`).

## Architecture and License

- [DESIGN.md](DESIGN.md) — Systems-design principles, invariants, lifecycle model, and CLI boundary findings.
- [SPEC.md](SPEC.md) — Config schema, routing algorithm, panel verdict lattice, and CLI contract.
- [config.example.toml](config.example.toml) — Annotated starter configuration.
- Licensed under the [MIT License](LICENSE).
