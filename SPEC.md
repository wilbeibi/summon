# SPEC.md — `summon` v0.8 Specification

## 1. Overview and Environment Variables

`summon` is a single-command Python 3.11+ CLI (stdlib only) with zero daemon processes. A person decides when it runs: the user types `/summon` or `$summon`, or agrees when the agent suggests a review.

| Variable | Default | Purpose |
|---|---|---|
| `SUMMON_CONFIG_DIR` | `~/.config/summon` | Directory holding `config.toml` (falls back to `~/.config/advise` if present). |
| `SUMMON_STATE_DIR` | `~/.local/state/summon` | Directory holding `events.jsonl` (falls back to `~/.local/state/advise` if present). |
| `ADVISE_DEPTH` | unset | Recursion fence. When non-empty (`!= "0"`), `summon review` exits `0` unless `--force`. |
| `SUMMON_NO_UPDATE_CHECK` | unset | When set, `summon doctor` skips `git fetch` and the commits-behind-upstream report. |
| `SUMMON_CALLER_MODEL` | unset | Caller model used for `skip_models` when `--model-hint` is omitted. Overrides harness ambient `ANTHROPIC_MODEL`. |
| `ANTHROPIC_MODEL` | unset | Ambient Claude Code model, used only when the detected caller is `claude` and neither `--model-hint` nor `SUMMON_CALLER_MODEL` is set. |

---

## 2. Configuration Schema (`$SUMMON_CONFIG_DIR/config.toml`)

`config.example.toml` is the schema, spelled out with the built-in defaults; it must match `DEFAULT_CONFIG_TOML` in `summon/config.py` (a test enforces this). The defaults define 5 roles matched by `--topic` or alias (`oracle`, `review`, `critic`, `prose`, `computer-use`), each with a multi-provider fallback chain; run `summon routes` or read `config.example.toml` for the current advisor roster and chains.

The loader ignores keys it does not know. Keys from older versions (`[stop_hook]`, `[approval]`, `[budget]`, `[classifier]`, `[stop_gate]`, `max_calls_per_5h`, `run_access`, and route `callers`, `tools`, `paths`, `keywords`) load without error and have no effect.

---

## 3. Routing

1. **Explicit target(s) (`--to a[,b,...]`)**: comma-separated or repeated `--to` selects an ordered advisor set (e.g., `--to opus,codex-astra`). Explicit targets bypass `skip_callers`/`skip_models`. Two targets with the same `runner:model` count once.
2. **Topic (`--topic <route or alias>`)**: `resolve_route` walks `route.advisors` first. It skips entries whose `skip_callers` or `skip_models` match the caller. Caller model precedence is `--model-hint`, then `SUMMON_CALLER_MODEL`, then ambient `ANTHROPIC_MODEL` when the detected caller is `claude`. When `fanout > 1`, it prefers distinct `runner` providers among the route's eligible advisors and fills any remaining slots from that same route list. It consults `defaults.advisors` only when the route itself has fewer than `fanout` eligible advisors. `skipped` lists only advisors evaluated before the panel was filled. If every candidate is self-excluded, it falls back to `route.advisors[0]` and warns on stderr.
3. **Neither**: the first eligible advisor from `defaults.advisors`, fanout 1.
4. **Timeout**: `--timeout` overrides the cap for one call. Otherwise an advisor uses its own `timeout_seconds`, then `[defaults].timeout_seconds`, then the built-in 1800 s. The built-in config sets neither.
5. **Effort**: `--effort` overrides `advisor.effort`. Each adapter then maps that value onto the efforts its CLI is allowed to receive; see `DESIGN.md` Section 5.

An unknown topic, advisor, or effort exits `2` with suggestions or valid choices.

---

## 4. Ledger Rows (`$SUMMON_STATE_DIR/events.jsonl`)

Every row is appended once and never rewritten.

| `kind` | Writer | Fields beyond `at` |
|---|---|---|
| `consult` | `summon review`, one row per advisor | `advice_id`, `panel_id`, `caller`, `caller_model`, `session_id`, `cwd`, `route`, `matched_by`, `panel_size`, `panel_status`, `advisor`, `runner`, `advisor_model`, `advisor_effort`, `no_tools`, `plan_path`, `question`, `status`, `verdict`, `duration_ms`, `exit_code`, `output` (capped at 8,000 chars), and `error_message` / `head_sha` when present. `head_sha` is the commit checked out in `cwd` when the review started. |
| `rating` | `summon rate <advice_id> useful\|noise [--note]` | `advice_id`, `label`, `note` |
| `miss` | `summon miss "<note>"` | `miss_id`, `caller`, `caller_model`, `session_id`, `cwd`, `note` |

Rows written by older versions (`proposal`, `decision`, `gate`, and older `consult` fields) stay in the file. `summon log` skips `gate` rows and prints other historical rows on a generic line.

`summon log --failures` derives two lists from the rows on every call and stores nothing:

- **noise**: advice ids whose newest `rating` is `noise`, joined with their `consult` row's `question` and `output`. A later `useful` rating removes an id.
- **misses**: every `miss` row.

Each list is sorted newest first and capped by `--limit` (default 20).

`log --stats` counts `ok`, `error` (including interrupted calls), and `timeout` by advisor, with an additive `(route, model, effort)` `breakdown` list per advisor. Only successful calls count toward `useful`, `noise`, `unrated`, `useful_rate`, and `median_ms`. Each `advice_id`'s newest rating from the full log wins even with `--limit`. Missing durations or unrated buckets report `null` in JSON (`-` in text).

---

## 5. Bundle, Isolation, and Parallel Execution

### 5.1 Bundle
Every review sends the question and optional `--plan` file. When `agy` has repository access, its prompt also includes the starting HEAD or reports it unavailable. `summon` never reads session transcripts or runs `git diff` to build prompts. A review with neither a question (arg or stdin) nor `--plan` exits `2`.

- **`--plan <file>`**: Reads all of `<file>` into `<plan_document>` and defaults to **`--no-tools`** unless `--with-tools` is passed.
- **Size limit**: The whole prompt (contract, question, and file) may be at most 800,000 UTF-8 bytes for `claude` and `codex` advisors and 120,000 for `agy`. If it is over the limit of any selected advisor, `summon` names that advisor and exits `2` before calling any advisor or writing a ledger row. Input is never truncated. `--dry-run` applies the same check.
- **`--no-tools`**: Disables read-only repo tools (`claude --tools ""`, `agy` denying `read_file(/)` + empty scratch cwd, `codex` empty scratch cwd via `-C`).

### 5.2 Cost & Isolation Controls
- `claude` subprocesses strip `ANTHROPIC_API_KEY`, pass `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1`, and pass `--effort <advisor.effort>`.
- `codex` subprocesses pass `--effort <advisor.effort>` and load no user config, execpolicy rule, MCP server, plugin, account connector, or hook.
- `agy` subprocesses pass `--effort <advisor.effort>`, `--sandbox`, and path-prefix deny rules.
- Every advisor runs in its own POSIX process group; timeout, Ctrl-C, `SIGTERM`, and `SIGHUP` terminate all active advisor process groups. After a signal, `summon` still records one row per advisor (`error` for those it stopped), prints the answers that had finished, and exits `128 + signal`.

### 5.3 Parallel Panel Output
By default, text and JSON retain the configured advisor order. `review --stream` prints one complete result at a time in completion order and rejects `--json` before launching any advisor. The main thread records each result first. Early rows omit `panel_status`; the last row for that `panel_id` carries the final status. After each 120 seconds without a completion, stderr lists pending advisors unless `--quiet` is set. The per-advisor timeout still applies.

When `len(selected_advisors) > 1`:
- Advisors execute concurrently in a thread pool (`max_workers = len(selected_advisors)`).
- Each advisor's optional `VERDICT:` line is recorded verbatim (`PROCEED` / `ADJUST` / `RETHINK` / `null`); `summon` never fabricates a verdict and never aggregates verdicts into a panel vote.
- Panel status reflects execution health only: `ok` (all advisors returned output with exit 0), `partial` (some failed or timed out), or `error` (all failed or timed out).
- Default output header:
  `PANEL (<ok>/<total> ok — codex-astra=..., carbon=...)` followed by each advisor's full response.

---

## 6. CLI Surface

```text
summon review [options] [question]          Run a read-only single or multi-advisor review
summon routes [--json|--plain]              List configured task routes, fanout, and advisor profiles
summon doctor [--json]                      Verify auth modes, binaries, models, and config; report agy quota and commits behind upstream
summon log [--limit N] [--json]             Inspect consultations, ratings, and misses
summon log --errors [--limit N] [--json]    Show the last N consult errors and timeouts (default 20)
summon log --stats [--limit N] [--json]     Group the last N calls by advisor with useful/noise rates and (route, model, effort) breakdown
summon log --failures [--limit N] [--json]  Report noise-rated advice and recorded misses
summon rate <advice_id> <useful|noise>      Record whether advice changed what was done
summon miss "<note>"                        Record a consultation that should have happened
```

Global flags (`-c/--config`, `--json`, `--plain`, `-q/--quiet`, `-d/--debug`) work before or after the subcommand. `summon hook ...` remains a fail-open no-op stub (`exit 0`, printing `{"decision": "allow"}` for `agy`) so existing Stop-hook registrations do not block turns before they are removed.

Key flags on `review`:
- `--topic <name>`: Route by role name or alias (`oracle`, `review`, `critic`, `prose`, `computer-use`; run `summon routes` for aliases).
- `--to <a[,b]>`: Target one or more advisors.
- `--effort <level>`: Override reasoning effort (`low`, `medium`, `high`, `xhigh`, `max`) for all selected advisors.
- `--plan <path>`: Review a plan, diff, or other text file in low-cost single-pass mode.
- `--no-tools` / `--with-tools`: Explicitly disable or enable advisor repo-reading tools.
- `--caller <name>` / `--model-hint <model>`: Override auto-detected caller or supply caller model for `skip_models`.
- `--dry-run`: Print the resolved route, contract, and bundle without calling an advisor.
- `-f, --force`: Run even when `ADVISE_DEPTH` marks a nested call.
