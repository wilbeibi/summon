# SPEC.md — `summon` v0.2 Specification

## 1. Overview and Environment Variables

`summon` is a single-command Python 3.11+ CLI (stdlib only) with zero daemon processes.

| Variable | Default | Purpose |
|---|---|---|
| `SUMMON_CONFIG_DIR` | `~/.config/summon` | Directory holding `config.toml`. |
| `SUMMON_STATE_DIR` | `~/.local/state/summon` | Directory holding `events.jsonl` and `claims/`. |
| `ADVISE_DEPTH` | unset | Recursion fence. When non-empty (`!= "0"`), hooks exit `0` and `summon review` exits `0` unless `--force`. |
| `JEV_API_KEY` / `TYPESAFE_API_KEY` | unset | Used only when `[classifier] mode = "jev"` is enabled in `config.toml`. |

---

## 2. Configuration Schema (`$SUMMON_CONFIG_DIR/config.toml`)

```toml
version = 1

[defaults]
advisors = ["fable", "carbon", "codex"]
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

[advisors.codex]
runner = "codex"
model = "gpt-6.2-astra"
effort = "high"
skip_callers = ["codex"]
skip_models = []
timeout_seconds = 90
max_calls_per_5h = 15

[advisors.fable]
runner = "claude"
model = "fable"
effort = "high"
skip_callers = []
skip_models = ["*fable*"]
timeout_seconds = 90
max_calls_per_5h = 6

[advisors.opus]
runner = "claude"
model = "opus"
effort = "high"
skip_callers = ["claude"]
skip_models = ["*opus*"]
timeout_seconds = 90
max_calls_per_5h = 10

[advisors.carbon]
runner = "agy"
model = "gemini-4-carbon-high"
effort = "high"
# Empty skip_callers so Antigravity sessions running Neon can summon Carbon!
skip_callers = []
skip_models = ["*carbon*"]
timeout_seconds = 240
max_calls_per_5h = 15

# Alias kept for convenience (`--to gemini` resolves identically to carbon).
[advisors.gemini]
runner = "agy"
model = "gemini-4-carbon-high"
effort = "high"
skip_callers = []
skip_models = ["*carbon*"]
timeout_seconds = 240
max_calls_per_5h = 15

[[routes]]
name = "plan"
aliases = ["experiment", "exp", "proposal", "ablation", "research"]
description = "Upfront architecture plans, ML/RL experiment design, ablations, and eval methodology (Carbon + Fable panel advising Neon/Codex)"
callers = []
advisors = ["fable", "carbon", "codex"]
fanout = 2
tools = []
paths = ["**/PLAN.md", "**/implementation_plan.md", "**/rl_learn/**"]
keywords = ["experiment", "ablation", "curriculum", "hypothesis", "plan review", "实验设计", "方案评审", "对照实验"]
focus = "Challenge problem framing, propose higher-leverage experimental controls or simpler mechanisms, and name concrete falsifiable checks before implementation begins."

[[routes]]
name = "computer-use"
aliases = ["cua", "gui", "browser", "ui-automation"]
description = "GUI desktop control, browser automation, Hammerspoon, AppleScript, screenshots, mouse/keyboard actions"
callers = ["agy", "claude"]
advisors = ["codex", "carbon"]
fanout = 1
tools = ["*computer*", "*browser*", "*playwright*", "*playwriter*", "*screencapture*", "*peekaboo*"]
paths = ["**/.hammerspoon/**", "**/browser*"]
keywords = ["computer use", "computer-use", "hammerspoon", "osascript", "applescript", "cliclick", "agent-browser", "playwriter", "screenshot"]
focus = "Verify window/focus races, HiDPI coordinate scaling, selector stability, and idempotent post-action state checks."

[[routes]]
name = "infra"
aliases = ["systems", "arch", "architecture", "design"]
description = "Systems and infrastructure design, state machines, daemons, launchd/systemd, networking, storage, concurrency, hooks, CLI contracts"
callers = []
advisors = ["fable", "codex", "carbon"]
fanout = 1
tools = []
paths = ["**/DESIGN.md", "**/SPEC.md", "**/ARCH.md", "**/launchd/**", "**/systemd/**", "**/Dockerfile*", "**/*.service", "**/*.plist"]
keywords = ["infra", "architecture", "state machine", "single writer", "invariant", "daemon", "launchd", "systemd", "tailscale", "cloudflare", "concurrency", "race condition", "rollout", "架构", "系统设计", "状态机"]
focus = "Check layer ownership, single-writer invariants, state-machine exits (failures/timeouts/crashes), idempotent rerun convergence, and rollout compatibility."

[[routes]]
name = "prose"
aliases = ["writing", "docs", "copy", "text", "zh", "en"]
description = "Prose writing, essays, blog posts, Obsidian notes, documentation clarity, wording, translation, and tone polish"
callers = []
advisors = ["carbon", "opus", "fable"]
fanout = 1
tools = []
paths = ["~/Vault/**", "**/*blog*/**", "**/README.md", "**/docs/**/*.md"]
keywords = ["prose", "writing", "essay", "blog", "tone", "wording", "polish", "rewrite", "润色", "行文", "措辞", "文章", "博客", "文风", "改写", "翻译"]
focus = "Evaluate argument structure, sentence rhythm, concision, and concrete wording. Flag throat-clearing, synonym rotation, and AI cliches without flattening the author's voice."
```

---

## 3. Multi-Advisor Routing & Budget Selection

1. **Explicit target(s) (`--to a[,b,...]`)**:
   - Comma-separated or repeated `--to` selects an explicit ordered advisor set (e.g., `--to fable,carbon`).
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
- **`--no-tools`**: Disables read-only repo tools (`claude --tools ""`, `agy` denying `read_file`/`grep_search`/`find_by_name`/`list_dir`, `codex` prompt-only check) for fast, predictable single-turn cost.

### 5.2 Parallel Panel Synthesis
When `len(selected_advisors) > 1`:
- Advisors execute concurrently in a thread pool (`max_workers = len(selected_advisors)`), each in its own POSIX process group.
- Verdict lattice: `RETHINK (3) > ADJUST (2) > PROCEED (1)`.
- Agreement classification:
  - `UNANIMOUS` when all succeeded advisors return the same `VERDICT`.
  - `SPLIT` when succeeded advisors return different `VERDICT` values.
- Output header:
  `PANEL VERDICT: <worst_verdict> (agreement: UNANIMOUS|SPLIT — fable=..., carbon=...)` followed by each advisor's full structured response.

---

## 6. CLI Surface

```text
summon review [options] [question]          Propose or run single/multi-advisor consultation
summon confirm <proposal_id> [--to a,b]    Approve (or retarget) a pending proposal and run it
summon skip <proposal_id> [--reason "..."] Reject a pending proposal and log negative label
summon route [options] [question]          Dry-run task routing and budget checks
summon routes [--json|--plain]             List configured task routes, fanout, and budgets
summon budget [--json]                     Show rolling 1h / 5h advisor call usage vs caps
summon hook stop [--harness <h>]           Run unified Stop-hook gate
summon doctor [--json]                     Verify auth modes, binaries, and config
summon log [--limit N] [--json]            Inspect proposals, decisions, consultations, ratings
summon rate <advice_id> <useful|noise>     Record post-hoc quality rating
summon gc [--days N]                       Remove stale Stop-hook claim files
```

Key flags on `review`:
- `-y, --yes`: Execute immediately, bypassing `approval.mode = "propose"`.
- `--propose`: Force proposal mode even if `approval.mode = "auto"`.
- `--topic <name>`: Route by task domain (`plan`, `experiment`, `computer-use`, `infra`, `prose`).
- `--to <a[,b]>`: Target one or multiple advisors in parallel (e.g. `--to fable,carbon`).
- `--plan <path>`: Review a plan Markdown file in low-cost single-pass mode.
- `--no-tools` / `--with-tools`: Explicitly disable or enable advisor repo-reading tools.
- `-f, --force`: Bypass recursion and rolling budget caps.
