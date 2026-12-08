# SPEC.md — `summon` v0.2 Specification

## 1. Overview and Environment Variables

`summon` is a single-command Python 3.11+ CLI (stdlib only) with zero daemon processes.

| Variable | Default | Purpose |
|---|---|---|
| `SUMMON_CONFIG_DIR` | `~/.config/summon` | Directory holding `config.toml`. |
| `SUMMON_STATE_DIR` | `~/.local/state/summon` | Directory holding `events.jsonl` and `claims/`. |
| `ADVISE_DEPTH` | unset | Recursion fence. When non-empty (`!= "0"`), hooks exit `0` and `summon review` exits `0` unless `--force`. |
| `SUMMON_NO_UPDATE_CHECK` | unset | When set, `summon doctor` skips `git fetch` and the commits-behind-upstream report. |
| `JEV_API_KEY` / `TYPESAFE_API_KEY` | unset | Used only when `[classifier] mode = "jev"` is enabled in `config.toml`. |

---

## 2. Configuration Schema (`$SUMMON_CONFIG_DIR/config.toml`)

```toml
version = 1

[defaults]
advisors = ["opus", "codex", "gemini"]
timeout_seconds = 90

[approval]
# "propose" = agent summons emit a 0-token proposal for human confirmation (-y bypasses).
# "auto"    = execute consultations immediately without confirmation.
mode = "propose"

[budget]
max_calls_per_hour = 12

[classifier]
mode = "off"
model = "jev-latest"
min_confidence = 0.55
timeout_seconds = 2.0

[stop_gate]
enabled = false
min_edited_files = 2
review_unverified_edits = true
review_tail_failures = true
timeout_seconds = 75

[advisors.opus]
runner = "claude"
model = "opus"
effort = "high"
skip_callers = ["claude"]
skip_models = ["*opus*"]
timeout_seconds = 90
max_calls_per_5h = 10

[advisors.codex]
runner = "codex"
model = "gpt-5.4"
effort = "high"
skip_callers = ["codex"]
skip_models = []
timeout_seconds = 90
max_calls_per_5h = 15

[advisors.gemini]
runner = "agy"
model = "gemini-2.5-pro"
effort = "high"
skip_callers = ["agy"]
skip_models = ["*gemini-2.5-pro*"]
timeout_seconds = 180
max_calls_per_5h = 15

[[routes]]
name = "plan"
aliases = ["experiment", "exp", "proposal", "ablation", "research", "prd", "requirements", "rfc"]
description = "Upfront architecture plans, RFCs/PRDs, experiment design, ablations, and eval methodology (parallel panel)"
callers = []
advisors = ["opus", "codex", "gemini"]
fanout = 2
tools = []
paths = ["**/PLAN.md", "**/implementation_plan.md", "**/RFC*.md", "**/PRD*.md"]
keywords = ["experiment", "ablation", "hypothesis", "plan review", "tradeoff", "prd", "rfc"]
focus = "Challenge problem framing, single-writer state ownership, propose simpler mechanisms or stronger controls, and name concrete falsifiable checks before implementation begins."

[[routes]]
name = "computer-use"
aliases = ["cua", "gui", "browser", "ui-automation"]
description = "GUI desktop control, browser automation, AppleScript, screenshots, and mouse/keyboard actions"
callers = ["agy", "claude"]
advisors = ["codex", "gemini"]
fanout = 1
tools = ["*computer*", "*browser*", "*playwright*", "*screencapture*"]
paths = ["**/browser*", "**/e2e/**"]
keywords = ["computer use", "computer-use", "playwright", "osascript", "applescript", "screenshot", "ui automation"]
focus = "Verify window/focus races, HiDPI coordinate scaling, selector stability, and idempotent post-action state checks."

[[routes]]
name = "infra"
aliases = ["systems", "arch", "architecture", "design"]
description = "Systems and infrastructure design, state machines, daemons, launchd/systemd, networking, storage, concurrency, hooks, CLI contracts"
callers = []
advisors = ["opus", "codex", "gemini"]
fanout = 1
tools = []
paths = ["**/DESIGN.md", "**/SPEC.md", "**/ARCH.md", "**/launchd/**", "**/systemd/**", "**/Dockerfile*", "**/*.service", "**/*.plist"]
keywords = ["infra", "architecture", "state machine", "single writer", "invariant", "daemon", "launchd", "systemd", "concurrency", "race condition", "rollout"]
focus = "Check layer ownership, single-writer invariants, state-machine exits (failures/timeouts/crashes), idempotent rerun convergence, and rollout compatibility."

[[routes]]
name = "prose"
aliases = ["writing", "docs", "copy", "text"]
description = "Prose writing, essays, blog posts, documentation clarity, wording, and tone polish"
callers = []
advisors = ["gemini", "opus", "codex"]
fanout = 1
tools = []
paths = ["**/README.md", "**/docs/**/*.md", "**/blog/**"]
keywords = ["prose", "writing", "essay", "blog", "tone", "wording", "polish", "rewrite"]
focus = "Evaluate argument structure, sentence rhythm, concision, and concrete wording. Flag throat-clearing, synonym rotation, and generic filler without flattening the author's voice."
```

---

## 3. Multi-Advisor Routing & Budget Selection

1. **Explicit target(s) (`--to a[,b,...]`)**:
   - Comma-separated or repeated `--to` selects an explicit ordered advisor set (e.g., `--to opus,codex`).
   - Explicit `--to` bypasses `skip_callers`/`skip_models`, while still checking rolling `[budget]` caps unless `--force` is passed.
2. **Route `fanout` (`fanout >= 1`)**:
   - When a route matches (by `--topic`, `tools`, `paths`, `keywords`, or optional Jev `Choice`), `resolve_route` walks `route.advisors` (falling back to `defaults.advisors`), skipping entries excluded by:
     - `skip_callers` / `skip_models` (self-exclusion), OR
     - `max_calls_per_5h` rolling budget exhaustion (recorded in `budget_skipped`).
   - Collects up to `fanout` distinct `runner:model` targets (`selected_advisors`).
   - If global `budget.max_calls_per_hour` is exhausted and `--force` is not set, exits `1` with a budget diagnostic showing remaining cooldown time.

---

## 4. Propose-Confirm Training Loop

With the default `approval.mode = "propose"`, `summon review` runs immediately in two cases: the caller passes `-y`, or a person typed the command at a shell prompt. `summon` accepts that a person typed it only when all of these hold:

- no agent harness is detected, and `--caller` names no agent;
- stdin is a terminal;
- the parent process is an interactive shell, not `sh -c`, a script, or another program.

Every other call gets a proposal that names the missing evidence, on its `held` line or under the `held` key with `--json`. A routing override such as `--caller human` cannot authorize an agent call. An agent that types into a persistent interactive shell looks the same as a person and runs immediately. The skill passes `-y` for an explicit user request and `--propose` for an agent suggestion. An explicit `--propose` always requests confirmation.

An immediate run appends the `kind="proposal"` row from step 1, a `kind="decision"` row with `decision = "approved"` and `implicit = true`, and the `kind="consult"` row(s), all with the same `proposal_id`. `approval.mode = "auto"` appends only the `kind="consult"` row(s).

When a call gets a proposal:

1. `summon` resolves the route and `selected_advisors`, snapshots turn features (`caller`, `caller_model`, `session_id`, `cwd`, `tools_used`, `turn_edited_files`, `prompt_excerpt`, `question`, `plan_path`, `no_tools`), appends `kind="proposal"` (`proposal_id="prop_<UTC>_<hex>"`) to `events.jsonl`, prints confirmation commands to stdout, and exits `0` with **zero model calls**.
2. `summon confirm <proposal_id> [--to a,b] [--no-tools] [--timeout S]`:
   - Looks up `<proposal_id>` in `events.jsonl`.
   - Appends `kind="decision"` with `decision = "redirected"` (if `--to` changed the advisor list) or `"approved"`, then runs the consultation immediately and appends `kind="consult"` row(s).
3. `summon skip <proposal_id> [--reason <text>]`:
   - Appends `kind="decision"` with `decision = "rejected"` and exits `0`.

---

## 5. Cost Controls & Parallel Panel Execution

### 5.1 Cost Controls
- `claude` subprocesses strip `ANTHROPIC_API_KEY`, pass `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1` (disabling nested internal `/advisor` calls), and pass `--effort <advisor.effort>`.
- `codex` subprocesses pass `-c model_reasoning_effort="<advisor.effort>"`.
- `agy` subprocesses pass `--effort <advisor.effort>`.
- **`--plan <file>`**: Reads `<file>` (capped at 24,000 chars) into `<plan_document>`, omits multi-turn session tool-call chatter to save input quota, and defaults to **`--no-tools`** (single-pass critique, zero repo-crawling turns) unless `--with-tools` is explicitly passed.
- **`--no-tools`**: Disables read-only repo tools (`claude --tools ""`, `agy` denying `read_file(/)`, `codex` prompt-only check) for fast, predictable single-turn cost.

### 5.2 Parallel Panel Synthesis
When `len(selected_advisors) > 1`:
- Advisors execute concurrently in a thread pool (`max_workers = len(selected_advisors)`), each in its own POSIX process group.
- Verdict lattice: `RETHINK (3) > ADJUST (2) > PROCEED (1)`.
- Agreement classification:
  - `UNANIMOUS` when all succeeded advisors return the same `VERDICT`.
  - `SPLIT` when succeeded advisors return different `VERDICT` values.
- Output header:
  `PANEL VERDICT: <worst_verdict> (agreement: UNANIMOUS|SPLIT — opus=..., codex=...)` followed by each advisor's full structured response.

---

## 6. CLI Surface

```text
summon review [options] [question]          Propose or run read-only single/multi-advisor review
summon run [options] <task>                 Propose or run single-writer delegated task
summon confirm <proposal_id> [--to a,b]    Approve (or retarget) a pending proposal and run it
summon skip <proposal_id> [--reason "..."] Reject a pending proposal and log negative label
summon route [options] [question]          Dry-run task routing and budget checks
summon routes [--json|--plain]             List configured task routes, fanout, and budgets
summon budget [--json]                     Show rolling 1h / 5h advisor call usage vs caps
summon hook stop [--harness <h>]           Run unified Stop-hook gate (read-only, budget-enforced)
summon doctor [--json]                     Verify auth modes, binaries, and config; report commits behind upstream
summon log [--limit N] [--gates] [--json]  Inspect proposals, decisions, consultations, runs, and ratings (--gates adds Stop-hook gate rows)
summon rate <advice_id> <useful|noise>     Record post-hoc quality rating
summon gc [--days N]                       Remove stale Stop-hook claim files
```

Key flags on `review` / `run`:
- `-y, --yes`: Execute immediately, bypassing `approval.mode = "propose"`.
- `--propose`: Force proposal mode even if `approval.mode = "auto"`.
- `--topic <name>`: Route by task domain (`plan`, `experiment`, `computer-use`, `infra`, `prose`).
- `--to <a[,b]>`: Target one or multiple advisors (`review`) or a single executor (`run`).
- `--plan <path>`: Review a plan Markdown file in low-cost single-pass mode (`review`) or attach a reference doc (`run`).
- `--no-tools` / `--with-tools`: Explicitly disable or enable advisor repo-reading tools (`review`).
- `--access <workspace|full>`: Execution access level for `run` (`full` requires `run_access = "full"` in `config.toml` or `--force`).
- `-f, --force`: Bypass recursion, rolling budget caps, and `run_access` policy checks.
