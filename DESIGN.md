# DESIGN.md — Task-Routed Cross-Model Advisor (`summon`)

## 1. Goal and Problem

Coding agents fail in predictable, model-correlated ways. Anthropic's built-in `/advisor` (`advisor_20260301`) pairs a cheap executor (Haiku/Sonnet) with a stronger model from the same vendor (Opus) via a zero-argument server-side tool. That design solves vertical cost scaling inside one API provider, but misses three requirements when an operator already runs multiple frontier agent CLIs (`claude`, `codex`, `agy`):

1. **Task-specific cross-family routing**: Different model families lead in different regimes. An operator wants policy-driven routing by task domain and caller — for example, `agy` and `claude` consulting `codex` on computer-use tasks, consulting `opus` on infrastructure/systems design, and consulting `gemini` on prose and documentation work.
2. **Repository-grounded verification**: Anthropic's server-side advisor has zero tools and sees only files the executor chose to read. Unread callers, config files, and runbooks remain invisible to both models.
3. **Harness-enforced completion review**: Purely voluntary `advisor()` calls fail under confident tunnel vision and premature turn completion.

`summon` provides a multiplexer-agnostic CLI and `Stop`-hook gate that routes consultations by task domain across local subscription CLIs (`codex`, `claude`, `agy`), grounds advice with read-only repository access, and enforces single-turn completion checks without background daemons or pay-as-you-go API proxies.

---

## 2. Design Principles

Every architectural choice in `summon` rests on explicit systems-design principles:

- **Right layer (`right layer`)**:
  - *Execution*: Delegate advisor turns to installed subscription CLIs (`codex exec`, `claude -p`, `agy -p`) under their native read-only flags instead of re-implementing multi-provider tool loops over API keys. Frontier models often run on flat-rate CLI subscriptions (`ChatGPT`, `Claude Pro/Max`, `Antigravity`), whereas API keys bill per token.
  - *Context*: Assemble context from structured session transcripts (via optional `catchup` or direct JSONL `transcript_path` parsing) and Git state rather than terminal viewport scraping or executor self-summaries.
  - *Multiplexers*: Keep `summon` as a plain CLI usable identically in SSH, tmux, or bare shells without terminal-viewport scraping.
- **Primitives in code, policy in config (`separation of mechanism and policy`)**:
  - Code implements routing evaluation, context bundling, sandboxed process execution, hook protocol translation, and atomic deduplication.
  - Routes (`oracle`, `critic`, `prose`, `computer-use`, ...), caller filters, keyword/path/tool matchers, and advisor fallback chains live exclusively in `$SUMMON_CONFIG_DIR/config.toml` (default `~/.config/summon/config.toml`). Adding or retargeting a domain requires zero code edits.
- **Single writer (`single writer`)**:
  - During `summon review`, only the caller mutates the workspace; every advisor runs under CLI-enforced read-only flags (`codex -s read-only`, `claude --tools Read,Grep,Glob`, `agy --sandbox` with `write_file`/`edit_file`/`run_command` denied).
  - During `summon run` (delegated action, e.g. computer-use or bounded edits), `summon` enforces `fanout = 1` and blocks the caller until the delegated executor returns, so only one writer holds workspace or GUI focus at a time. Unsandboxed host access (`access = "full"`) is disabled by default and requires explicit `run_access = "full"` opt-in in `config.toml`.
  - Audit records append to `$SUMMON_STATE_DIR/events.jsonl`; turn deduplication uses immutable `O_CREAT | O_EXCL` claim files rather than read-modify-write counters.
- **One name, one job (`one name, one job`)**:
  - Separate **turn-scoped edits** (files mutated in the current turn's tool ledger) from **pre-existing working-tree dirt** (`git status` / `git diff` against `HEAD`). Dirty repositories like `~/.config` must not trigger `Stop` reviews on read-only turns, and turns that already committed their edits must still be recognized as mutating turns.
  - Separate **route filters** (`callers`: who is asking) from **route signals** (`--topic`, `tools`, `paths`, `keywords`: what the task is about).
- **Attempt is not status (`attempt is not status`)**:
  - Do not maintain a multi-state file (`CONSULTING -> ADVISED -> RECONCILED -> SETTLED`) whose exits go unwritten on `SIGKILL` or timeout. A `Stop`-hook review claims `<session_id>.<turn_key>.claim` atomically via `O_CREAT | O_EXCL` before spawning the advisor; every exit path (`proceed`, `block`, `timeout`, `error`) appends one immutable event row to `events.jsonl`, and timeouts/errors strictly fail open.
- **Never reuse a name (`never reuse a name`)**:
  - Key claims on `(harness, session_id, turn_key)` where `turn_key` comes from the harness's native per-turn identifier (`prompt_id` in Claude Code, `turn_id` in Codex, `conversationId + stepIdx/executionNum` in Antigravity), never on terminal or pane IDs (`HC_TERMINAL_ID`), which host multiple sessions over time.
- **Defer unverified optimizations (`worst case "slower" -> defer`)**:
  - Do not run LLM or TypeSafe Jev calls on `PreToolUse` or `PostToolUse` (where p50 ~234 ms across 100 tool steps adds 25-50 s of serial latency). Determine *whether* to consult via voluntary executor calls plus deterministic `Stop`-hook rules; evaluate *which* advisor to consult only once a consultation is already firing (`<1 ms` deterministic matchers first, optional Jev `Choice` fallback only for unmatched prompts when explicitly enabled).

---

## 3. Non-Negotiable Invariants

1. **Subscription-only auth by default**: `summon` never routes frontier consultations through pay-as-you-go API keys unless explicitly configured. `claude` subprocesses always strip `ANTHROPIC_API_KEY` from their inherited environment (preventing `.zshenv` API-key fallback) and never pass `--bare`. `summon doctor` verifies live auth modes across all configured runners.
2. **Enforced sandbox modes**: `summon review` enforces read-only execution via CLI flags/settings, never by prompt instruction alone. `summon run` enforces `fanout = 1` and defaults to workspace-scoped writes (`workspace`); `full` host access requires explicit config opt-in (`run_access = "full"`).
3. **Zero recursion**: Every advisor subprocess receives `ADVISE_DEPTH=1`. Both `summon review` (unless `--force`) and `summon hook stop` exit `0` immediately when `ADVISE_DEPTH` is non-empty.
4. **Bounded, fail-open hooks**: `summon hook stop` blocks at most **once** per `(session_id, turn_key)`. Any configuration error, missing binary, classifier error, subprocess failure, or deadline expiry kills the advisor process group (`SIGKILL` after grace) and allows the turn to stop normally (`exit 0`).
5. **No orphan subprocesses**: Every advisor CLI runs in a dedicated POSIX session/process group (`start_new_session=True`). Timeout or parent interruption terminates the whole process group, never leaving background `claude`/`codex`/`agy` processes burning quota.
6. **Self-advising avoidance**: Routing walks the matched route's ordered `advisors` list and skips entries whose `skip_callers` or `skip_models` match the current caller, selecting the first orthogonal advisor (unless the user explicitly passed `--to <advisor>`).

---

## 4. Lifecycle and State Model

`summon` has no daemon and no mutable status table. It writes only two filesystem shapes under `$SUMMON_STATE_DIR` (default `~/.local/state/summon`):

| Artifact | Writer | Lifecycle & Semantics |
|---|---|---|
| `claims/<hash>.claim` | `summon hook stop` via `O_CREAT \| O_EXCL` | Write-once fence per `(harness, session_id, turn_key)`. Presence means automatic `Stop` review has already claimed this turn. Safe to delete files older than 7 days via `summon gc` or `mtime` sweep. |
| `events.jsonl` | `summon review`, `summon confirm`, `summon skip`, `summon hook stop`, `summon rate` (`O_APPEND`) | Append-only JSONL ledger of proposals (`kind="proposal"`), human confirmation decisions (`kind="decision"`), completed consultations (`kind="consult"`), post-hoc ratings (`kind="rating"`), and one Stop-hook gate row per evaluated turn (`kind="gate"`: `triggered`, `reason`, `outcome` = `not_triggered` \| `over_budget` \| `advisor_exhausted` \| `claim_lost` \| `config_error` \| `consulted` \| `disabled`, plus `advice_id` when consulted) so trigger thresholds can be tuned against skipped turns. `summon log` hides gate rows unless `--gates`. Readers scan sequentially; no row is mutated in place. |

### Cold-Start Rollout: Propose -> Human Confirm -> Training Log

Before enabling silent autonomous escalation, an operator needs labeled data showing *when* summoning an advisor is worth the latency and quota, and *which* advisor (or panel) fits each cognitive phase:

1. With `[approval] mode = "propose"` in `config.toml`, an agent's voluntary `summon` call spends **zero tokens**: it resolves routing, checks rolling quota budgets, appends an immutable `kind="proposal"` row (`prop_...`) carrying turn features to `events.jsonl`, and prints one-line `summon confirm <prop_id>` / `summon skip <prop_id>` commands.
2. The human confirms (`summon confirm <prop_id>`), redirects (`summon confirm <prop_id> --to codex`), or rejects (`summon skip <prop_id>`). Confirming or skipping appends an immutable `kind="decision"` row (`approved` | `redirected` | `rejected`). Even if `skip` is omitted, an unconfirmed `proposal` row in a finished session is recognizable without cleanup locks.
3. Passing `-y` / `--yes` when the human explicitly requested the consultation, or typing `summon review` at an interactive shell prompt, skips the wait for confirmation. `summon` appends the `proposal` row and an `approved` decision marked `implicit`, then consults.

### Cost and Quota Discipline

Even on flat-rate subscriptions (`Claude Pro/Max`, `ChatGPT`, `Antigravity`), 5-hour and 7-day rolling windows are finite:

1. **Nested-advisor suppression**: `claude` subprocesses receive `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1` so an advisor call never triggers inner `/advisor` calls.
2. **Plan-focused light mode (`--plan <file>` / `--no-tools`)**: Reviewing a written plan (`--plan DESIGN.md`) sends only the plan document, user goal, and compact Git status with repo-crawling tools disabled by default (`--no-tools`), completing in a single forward pass (~3-5k input tokens per model) instead of multi-turn repo crawling.
3. **Rolling window caps (`[budget]`)**: `events.jsonl` acts as the single source of truth for per-advisor (`max_calls_per_5h`) and global (`max_calls_per_hour`) rolling call caps. When the primary advisor hits its cap, routing automatically falls back to the next eligible advisor in the route (or stops with a clear budget message).
4. **Targeted multi-advisor fan-out (`fanout = 2` / `--to fable,codex-astra`)**: Parallel consultation across multiple advisors (for example, `codex-astra` + `carbon` reviewing an experiment or architecture plan before execution) runs concurrently in separate process groups and merges deterministically in Python (`UNANIMOUS` vs `SPLIT` lattice) at zero extra LLM synthesis cost.

### Failure and Edge-Case Walk

- **Concurrent `Stop` or duplicate hook registration**: Only one process wins `O_CREAT | O_EXCL` on `claims/<hash>.claim`; the loser exits `0` (allow stop) immediately.
- **Advisor exceeds deadline**: `summon` kills the advisor's process group, appends a `timeout` record to `events.jsonl`, and exits `0` (allow stop). Because the claim file already exists, the stalled turn is not retried automatically; the human keeps control.
- **Executor already called `summon` voluntarily in this turn**: Before claiming, `summon hook stop` checks `events.jsonl` for an existing `kind="consult"` with `verdict` in `{PROCEED, ADJUST, RETHINK}` matching `(session_id, turn_key)` (or timestamp after turn start). If found, `Stop` does not nag a second time.
- **Subagent turns**: Hooks carrying Claude's `agent_id` or mismatching `CODEX_THREAD_ID != session_id` exit `0` without claiming or consulting.
- **Dirty Git worktree on read-only turn**: `Stop` checks `turn_edited_files` and `turn_failures` from the current turn's transcript entries, ignoring pre-existing `git diff` hunks when the current turn made no edits and had no tail errors.
- **Empirical conflict between executor and advisor**: If file contents or command output contradict a finding, the agent may propose one follow-up using `summon review --propose --reconcile "<evidence>"`. The user decides whether to run it.

---

## 5. Boundary Findings Established Before v1

Direct empirical checks against the three CLIs shaped the contracts in `SPEC.md`:

1. **`agy` headless flags**:
   - `-p` takes the prompt as its immediate argument (`-p "<prompt>"` must come after flags or as `-p=...`).
   - `--mode plan` triggers interactive `implementation_plan.md` approval and stalls headless consultation; `--mode plan` combined with `--disable-slash-commands` emits a no-effect warning.
   - Working read-only invocation: `agy --sandbox --disable-slash-commands --settings '{"permissions":{"deny":["command(*)","write_file(/)"]}}' --model <model> --print-timeout <N>s -p "<prompt>"`. Rules are `<category>(<path prefix>)` matched against the resolved path (`/tmp` is `/private/tmp`); bare tool names such as `write_file` or `run_command` match nothing, and a user `toolPermission = "always-proceed"` then lets every write and command through (verified on agy 1.5.23).
2. **`codex exec` and hooks**:
   - `codex exec` loads `~/.codex/hooks.json` (`SessionStart`, `UserPromptSubmit`, `Stop`). `ADVISE_DEPTH=1` in the child environment is therefore mandatory to prevent recursive `Stop` hook execution.
   - Working read-only invocation: `codex exec -s read-only --ephemeral --skip-git-repo-check -C <cwd> -m <model> -o <outfile> -` with prompt on stdin.
3. **`claude` headless and ambient API keys**:
   - Non-interactive shells often source `~/.zshenv` or similar env files that export `ANTHROPIC_API_KEY`, silently flipping `claude` from subscription OAuth to pay-as-you-go API billing. `--bare` also disables OAuth/keychain.
   - Working read-only invocation: `env -u ANTHROPIC_API_KEY claude -p --model <model> --tools "Read,Grep,Glob" --strict-mcp-config --no-session-persistence --disable-slash-commands --setting-sources "" --system-prompt "<sys>" "<prompt>"`.
4. **Caller auto-detection without `--dir` ambiguity**:
   - Multiple terminals routinely share a working directory. `summon` resolves caller identity deterministically via `ANTIGRAVITY_CONVERSATION_ID` (`agy`), `CODEX_THREAD_ID` (`codex`), and ancestor-PID lookup in `~/.claude/sessions/<pid>.json` (`claude`).

---

## 6. Deferred Items

- **Jev as an escalation gate**: Deferred until `events.jsonl` + `summon rate <id> useful|noise` collects >=100 labeled consultations. Jev is supported strictly as an **opt-in route `Choice` classifier** (`classifier.mode = "jev"`) run once *after* consultation is already triggered and deterministic route matchers missed.
- **Mid-turn `PostToolUse` / `PostToolUseFailure` nudges**: Deferred until logged `events.jsonl` history shows voluntary pull + `Stop` gate missing mid-turn thrashing.
- **Dedicated terminal multiplexer UI chrome**: Deferred; `summon` works natively as a CLI inside any terminal.
