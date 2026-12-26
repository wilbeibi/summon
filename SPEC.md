# SPEC.md — `summon` v0.3 Specification

## 1. Overview and Environment Variables

`summon` is a single-command Python 3.11+ CLI (stdlib only) with zero daemon processes. A person decides when it runs: the user types `/summon` or `$summon`, or agrees when the agent suggests a review.

| Variable | Default | Purpose |
|---|---|---|
| `SUMMON_CONFIG_DIR` | `~/.config/summon` | Directory holding `config.toml`. |
| `SUMMON_STATE_DIR` | `~/.local/state/summon` | Directory holding `events.jsonl`. |
| `ADVISE_DEPTH` | unset | Recursion fence. When non-empty (`!= "0"`), hooks exit `0` and `summon review` exits `0` unless `--force`. |
| `SUMMON_NO_UPDATE_CHECK` | unset | When set, `summon doctor` skips `git fetch` and the commits-behind-upstream report. |

---

## 2. Configuration Schema (`$SUMMON_CONFIG_DIR/config.toml`)

`config.example.toml` is the schema, spelled out with the built-in defaults; it must match `DEFAULT_CONFIG_TOML` in `summon/config.py` (a test enforces this). The defaults define roles, matched by `--topic` or alias only: `oracle` (Fable), `critic` (`codex-astra` + `carbon`, fanout 2), `prose` (`neon`), and `computer-use` (`codex`).

`[stop_hook]` holds the thresholds that flag a finished turn as a possible missed consultation: `min_edited_files`, `flag_unverified_edits`, and `flag_tail_failures`.

The loader ignores keys it does not know. Keys from v0.2 (`[approval]`, `[budget]`, `[classifier]`, `[stop_gate]`, `max_calls_per_5h`, `run_access`, and route `callers`, `tools`, `paths`, `keywords`) load without error and have no effect.

---

## 3. Routing

1. **Explicit target(s) (`--to a[,b,...]`)**: comma-separated or repeated `--to` selects an ordered advisor set (e.g., `--to fable,codex-astra`). Explicit targets bypass `skip_callers`/`skip_models`. Two targets with the same `runner:model` count once.
2. **Topic (`--topic <route or alias>`)**: `resolve_route` walks `route.advisors`, then `defaults.advisors`. It skips entries whose `skip_callers` or `skip_models` match the caller and collects up to `fanout` distinct `runner:model` targets.
3. **Neither**: the first eligible advisor from `defaults.advisors`, fanout 1.

An unknown topic or advisor exits `2` with the nearest names.

---

## 4. Ledger Rows (`$SUMMON_STATE_DIR/events.jsonl`)

Every row is appended once and never rewritten.

| `kind` | Writer | Fields beyond `at` |
|---|---|---|
| `consult` | `summon review`, one row per advisor | `advice_id`, `panel_id`, `trigger`, `caller`, `caller_model`, `session_id`, `turn_key`, `cwd`, `route`, `matched_by`, `panel_size`, `panel_agreement`, `advisor`, `runner`, `advisor_model`, `access`, `no_tools`, `plan_path`, `question`, `status`, `verdict`, `duration_ms`, `exit_code`, `output` (the advisor's text, capped at 8,000 chars), and `reconcile` / `error_message` / `head_sha` when present. `head_sha` is the commit checked out in `cwd` when the review started |
| `rating` | `summon rate <advice_id> useful\|noise [--note]` | `advice_id`, `label`, `note` |
| `miss` | `summon miss "<note>"` | `miss_id`, `caller`, `caller_model`, `session_id`, `cwd`, `transcript_path`, `note` |
| `gate` | `summon hook stop`, one row per finished turn | `caller`, `caller_model`, `session_id`, `turn_key`, `cwd`, `triggered`, `reason`, `tools_used`, `edited_files`, `ran_verification`, `tail_failures` |

Rows written by v0.2 (`proposal`, `decision`, `consult` rows with `action = "run"`, and `gate` rows with `outcome`) stay in the file. `summon log` prints them on a generic line; no reader depends on their fields.

`summon log --failures` derives three lists from the rows on every call and stores nothing:

- **noise**: advice ids whose newest `rating` is `noise`, joined with their `consult` row's `question` and `output`. A later `useful` rating removes an id.
- **misses**: every `miss` row.
- **unconsulted_sessions**: sessions with at least one `gate` row where `triggered = true` and no `consult` row for the same `session_id`, with the count of flagged turns and their reasons.

Each list is sorted newest first and capped by `--limit` (default 20).

---

## 5. Cost Controls & Parallel Panel Execution

### 5.1 Context
- **`--context fresh`** (default) sends the question, `--reconcile` evidence, and the `--plan` file. `summon` still reads the session for the caller's model, which `skip_models` needs, and records the session id in the ledger; it sends no other session or Git content. A request with none of the three inputs exits `2`.
- **`--context summary`** adds a bounded session summary and Git status. With `--plan`, it adds only the latest user request. `--session`, `--tool`, and `--path` describe the session, so they require this mode.
- `--context` does not change the advisor's tools or the instruction files its CLI loads. Stop hooks call no advisor and always read the full turn.

### 5.2 Cost Controls
- `claude` subprocesses strip `ANTHROPIC_API_KEY`, pass `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1` (disabling nested internal `/advisor` calls), and pass `--effort <advisor.effort>`.
- `codex` subprocesses pass `--effort <advisor.effort>`, and load no user config, execpolicy rule, MCP server, plugin, account connector, or hook (DESIGN.md Section 5, item 2).
- `agy` subprocesses pass `--effort <advisor.effort>`.
- **`--plan <file>`**: Reads `<file>` (capped at 24,000 chars; a longer file prints a warning) into `<plan_document>`, omits multi-turn session tool-call chatter to save input quota, and defaults to **`--no-tools`** (single-pass critique, zero repo-crawling turns) unless `--with-tools` is explicitly passed.
- **`--no-tools`**: Disables read-only repo tools (`claude --tools ""`, `agy` denying `read_file(/)`, `codex` prompt-only check) for fast, predictable single-turn cost.

### 5.3 Parallel Panel Synthesis
When `len(selected_advisors) > 1`:
- Advisors execute concurrently in a thread pool (`max_workers = len(selected_advisors)`), each in its own POSIX process group.
- Verdict lattice: `RETHINK (3) > ADJUST (2) > PROCEED (1)`.
- Agreement classification:
  - `UNANIMOUS` when every advisor returns the same `VERDICT`.
  - `SPLIT` when every advisor returns a `VERDICT` and they differ.
  - `PARTIAL` when at least one advisor failed, timed out, or answered without a `VERDICT` line.
- An answer without a `VERDICT` line has `verdict = null` (shown as `none`) and keeps `status = "ok"`; its text is still printed, because it may be a CLI error rather than advice. `summon` never fills in a verdict. This also holds for a single advisor.
- Output header:
  `PANEL VERDICT: <worst_verdict> (agreement: UNANIMOUS|SPLIT|PARTIAL — codex-astra=..., carbon=...)` followed by each advisor's full structured response.

---

## 6. CLI Surface

```text
summon review [options] [question]          Run a read-only single or multi-advisor review
summon route [options] [question]           Show which advisors a review would call, without calling them
summon routes [--json|--plain]              List configured task routes, fanout, and advisor profiles
summon hook stop [--harness <h>]            Record one row for the finished turn; never blocks
summon doctor [--json]                      Verify auth modes, binaries, and config; report agy quota and commits behind upstream
summon log [--limit N] [--gates] [--json]   Inspect consultations, ratings, and misses (--gates adds Stop-hook rows)
summon log --failures [--limit N] [--json]  Report noise-rated advice, misses, and unconsulted flagged sessions
summon rate <advice_id> <useful|noise>      Record whether advice changed what was done
summon miss "<note>"                        Record a consultation that should have happened
```

Key flags on `review`:
- `--topic <name>`: Route by role name or alias (`oracle`, `critic`, `prose`, `computer-use`; aliases such as `plan`, `infra`, `adversarial`).
- `--to <a[,b]>`: Target one or more advisors.
- `--plan <path>`: Review a plan, diff, or other text file in low-cost single-pass mode.
- `--context fresh|summary`: Send only the request (default), or add a session and Git summary.
- `--no-tools` / `--with-tools`: Explicitly disable or enable advisor repo-reading tools.
- `--reconcile <evidence>`: Send primary evidence that contradicts earlier advice.
- `--dry-run`: Print the route, contract, and bundle without calling an advisor.
- `-f, --force`: Run even when `ADVISE_DEPTH` marks a nested call.
