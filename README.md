# summon

Let one coding agent CLI summon another model family — for a read-only second opinion (`summon review`) or a single-writer delegated task (`summon run`) — using your existing CLI subscriptions.

`summon` routes tasks across installed local CLIs (`claude`, `codex`, `agy`) by domain and enforces native sandbox flags. It runs multi-model review panels in parallel and gates agent calls behind a 0-token confirmation step. The package uses only the Python 3.11+ standard library and requires no background daemon.

**Not for** concurrent multi-agent editing or pay-as-you-go API proxying. Reviews stay strictly read-only, and `summon run` enforces a single blocking executor so only one agent holds write or GUI focus at a time.

```bash
$ summon review --topic oracle --plan DESIGN.md "Check state-machine failure modes and simpler alternatives"
[summon proposal prop_20261202T180512Z_9a4c1e] APPROVAL REQUIRED (0 tokens spent)
  action:   review
  route:    oracle (topic:oracle)
  summon:   fable (claude:fable, 0/10 used in 5h)
  mode:     single-pass (--no-tools), plan=/path/to/DESIGN.md
Ask the user to confirm before running:
  Approve as-is:    summon confirm prop_20261202T180512Z_9a4c1e
  Change target:    summon confirm prop_20261202T180512Z_9a4c1e --to <advisor>
  Skip / decline:   summon skip prop_20261202T180512Z_9a4c1e --reason "not needed"
```

When you confirm a parallel panel (`--topic critic` or `--to fable,codex-astra`), `summon` runs each advisor concurrently in its own process group and merges their verdicts deterministically:

```text
PANEL VERDICT: ADJUST (agreement: SPLIT — codex-astra=ADJUST, carbon=PROCEED)
NOTE: Advisors disagreed. Weigh concrete path:line evidence below before acting.

=== [1/2] codex-astra (codex:gpt-6.2-astra · 14210 ms · verdict=ADJUST) ===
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
# Preview a proposal (0 tokens spent)
summon review --propose --plan PLAN.md "Check failure modes and missing tests"

# Execute as proposed, retarget to specific advisor(s), or decline
summon confirm prop_20261202T180512Z_9a4c1e
summon confirm prop_20261202T180512Z_9a4c1e --to codex
summon skip prop_20261202T180512Z_9a4c1e --reason "small local edit"
```

### Delegate a task (`summon run`)

Use `summon run` when you want another CLI to perform an action instead of giving advice (for example, delegating macOS GUI or browser automation to `codex`). `summon run` always enforces a single executor (`fanout = 1`) and defaults to workspace-scoped writes (`access = "workspace"`):

```bash
# Propose delegating a bounded task (0 tokens spent until confirmed)
summon run --topic computer-use "Export the table in Safari to ~/Downloads/report.csv"

# Run immediately in workspace-write mode
summon run -y --to codex "Fix the failing Playwright selector in e2e/login.spec.ts"
```

To allow unsandboxed desktop or GUI actions (`access = "full"`), opt in explicitly by setting `run_access = "full"` on the route or advisor in `~/.config/summon/config.toml`.

### Run a review immediately

Pass `-y` when invoking `summon` directly from your shell or when you explicitly ask an agent to run a review now:

```bash
# Single-pass plan review (--plan defaults to --no-tools for low token cost)
summon review -y --to fable,codex-astra --plan DESIGN.md "Stress-test single-writer invariants"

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
| Claude Code | `~/.claude/skills/summon` | `/summon Ask fable and codex-astra to review DESIGN.md` |
| Antigravity | `~/.gemini/config/skills/summon` | `/summon Ask fable and codex-astra to review DESIGN.md` |
| Codex | `~/.agents/skills/summon` | `$summon Ask fable and codex-astra to review DESIGN.md` |

### CLI Surface

```text
summon review [flags] [question]         Propose or run a read-only single/parallel review (default)
summon run [flags] <task>                Propose or run a single-writer delegated task
summon confirm <prop_id> [--to a,b]      Approve or retarget a proposal and execute it
summon skip <prop_id> [--reason "..."]   Reject a proposal and record the decision
summon route [flags] [question]          Dry-run task routing and self-exclusion
summon routes [--json|--plain]           List configured routes, fanout, and advisor caps
summon budget [--json]                   Show rolling 1h global and 5h per-advisor usage
summon doctor [--json]                   Verify config, CLI binaries, and subscription auth; report commits behind upstream
summon log [-n N] [--gates] [--json]     Inspect recent proposals, decisions, reviews, runs, and ratings (--gates adds Stop-hook gate rows)
summon rate <advice_id> useful|noise     Record post-hoc rating for a completed review
summon hook stop [--harness <h>]         Run opt-in Stop-hook gate (read-only, fail-open)
summon gc [--days N]                     Remove stale Stop-hook claim files
```

Key flags: `-y/--yes` (skip proposal), `--topic <route>`, `--to <a[,b]>`, `--plan <file>`, `--no-tools` / `--with-tools` (`review`), `--access workspace|full` (`run`), `--reconcile "<evidence>"`, `--dry-run`, `--timeout <sec>`, `-f/--force`, `--json`, `--plain`.

## Configuration and Cost Controls

All advisor profiles, routes, and caps live in `~/.config/summon/config.toml` (see [config.example.toml](config.example.toml)). Adding or changing a route requires no code changes.

- **Task routing and fanout:** The built-in routes are roles, matched by `--topic` or alias: `oracle` (Fable), `critic` (`codex-astra` + `carbon`), `prose` (`neon`), `computer-use` (`codex`). A config file can also match by tool names, file path globs, and keywords. Set `fanout = 2` (or higher) on a route to consult multiple advisors in parallel.
- **Cross-family self-exclusion:** Advisors skip matching callers via `skip_callers` and `skip_models`, so an agent does not advise itself unless you pass `--to`. Set `skip_callers = []` on a profile to allow same-CLI cross-model reviews filtered only by `skip_models`.
- **Subscription auth and nested-call protection:** `claude` subprocesses strip ambient `ANTHROPIC_API_KEY` (avoiding accidental per-token API billing) and set `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1`. Every advisor subprocess receives `ADVISE_DEPTH=1` to prevent recursion.
- **Rolling quota caps:** `summon` computes `budget.max_calls_per_hour` and per-advisor `max_calls_per_5h` from `events.jsonl`. When a primary advisor hits its 5-hour cap, routing falls back to the next eligible advisor.
- **Plan mode:** `--plan <file>` sends the document (capped at 24,000 chars) and disables repository-crawling tools by default (`--no-tools`). Pass `--with-tools` when you want advisors to read other files.

## Limitations and Non-Goals

- **Single writer at all times:** `summon review` runs under native read-only flags (`codex exec -s read-only`, `claude --tools Read,Grep,Glob`, `agy --sandbox` with write/edit/shell tools denied). `summon run` enforces `fanout = 1` and blocks until completion; it never runs parallel writers or opens unsandboxed host access (`access = "full"`) unless you opt in via `config.toml`.
- **Local CLI subscriptions required:** `summon` shells out to installed `claude`, `codex`, and `agy` binaries. It does not talk directly to vendor HTTP APIs or manage API keys (except the optional `classifier.mode = "jev"` route fallback).
- **POSIX only:** Timeout enforcement terminates the child process group (`start_new_session=True` + `os.killpg`), which is not supported on native Windows.
- **Stop hook is opt-in and read-only:** Automatic turn-end reviews (`summon hook stop`) stay disabled until you set `stop_gate.enabled = true` and register the hook in your agent harness. Stop hooks honor rolling budget caps, never invoke `summon run`, and fail open (`exit 0`) on errors or timeouts. With the gate disabled, a registered hook only logs a `kind="gate"` row per turn.

## Architecture and License

- [DESIGN.md](DESIGN.md) — Systems-design principles, invariants, lifecycle model, and CLI boundary findings.
- [SPEC.md](SPEC.md) — Config schema, routing algorithm, panel verdict lattice, and CLI contract.
- [config.example.toml](config.example.toml) — Annotated starter configuration.
- Licensed under the [MIT License](LICENSE).
