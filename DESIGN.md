# DESIGN.md — Cross-Model Second Opinion (`summon`)

## 1. Goal and Problem

Coding agents fail in predictable, model-correlated ways. Anthropic's built-in `/advisor` (`advisor_20260301`) pairs a cheap executor (Haiku/Sonnet) with a stronger model from the same vendor (Opus) via a zero-argument server-side tool. That design solves vertical cost scaling inside one API provider, but misses three requirements when an operator already runs multiple frontier agent CLIs (`claude`, `codex`, `agy`):

1. **Cross-family second opinions**: A reviewer from the same model family shares the executor's blind spots. An operator wants the reviewer chosen from another family, by task: `opus` or `fable` on systems design, `codex` on computer-use work, `gemini` on prose.
2. **Repository-grounded verification**: Anthropic's server-side advisor has zero tools and sees only files the executor chose to read. Unread callers, config files, and runbooks remain invisible to both models.
3. **Learning from failures**: Knowing which advice did not help, and which mistakes no review was asked to catch, tells the operator when a second opinion is worth its latency and quota.

`summon` is a CLI that a person triggers. It routes each review by topic to local subscription CLIs (`codex`, `claude`, `agy`), grounds advice with read-only repository access, and appends every consultation, rating, and missed consultation to one ledger. A record-only Stop hook flags turns that might have needed a review. Nothing runs as a daemon, and no consultation goes through a pay-as-you-go API proxy.

---

## 2. Design Principles

Every architectural choice in `summon` rests on explicit systems-design principles:

- **Right layer (`right layer`)**:
  - *Execution*: Delegate advisor turns to installed subscription CLIs (`codex exec`, `claude -p`, `agy -p`) under their native read-only flags instead of re-implementing multi-provider tool loops over API keys. Frontier models often run on flat-rate CLI subscriptions (`ChatGPT`, `Claude Pro/Max`, `Antigravity`), whereas API keys bill per token.
  - *Context*: Send only the question, evidence, and file the caller names. The advisor reads the repository itself, so it does not inherit the executor's framing, and session content leaves the machine only on request. `--context summary` adds context from structured session transcripts (via optional `catchup` or direct JSONL `transcript_path` parsing) and Git state, never from terminal viewport scraping.
  - *Multiplexers*: Keep `summon` as a plain CLI usable identically in SSH, tmux, or bare shells without terminal-viewport scraping.
  - *Delegated edits*: Handing work to another agent belongs to the agent's own subagents or an orchestrator. `summon` only reviews.
- **Primitives in code, policy in config (`separation of mechanism and policy`)**:
  - Code implements topic routing, context bundling, sandboxed process execution, hook protocol translation, and the ledger.
  - Routes (`oracle`, `critic`, `prose`, `computer-use`, ...), aliases, advisor fallback chains, and Stop-hook thresholds live exclusively in `$SUMMON_CONFIG_DIR/config.toml` (default `~/.config/summon/config.toml`). Adding or retargeting a domain requires zero code edits.
- **Single writer (`single writer`)**:
  - Only the caller mutates the workspace; every advisor runs under CLI-enforced read-only flags (`codex -s read-only`, `claude --tools Read,Grep,Glob`, `agy --sandbox` with `write_file`/`command` denied). No adapter accepts a write mode.
  - `events.jsonl` is append-only (`O_APPEND`); no row is rewritten.
- **One name, one job (`one name, one job`)**:
  - Separate **turn-scoped edits** (files mutated in the current turn's tool ledger) from **pre-existing working-tree dirt** (`git status` / `git diff` against `HEAD`). Dirty repositories like `~/.config` must not flag read-only turns, and turns that already committed their edits must still be recognized as mutating turns.
- **Attempt is not status (`attempt is not status`)**:
  - There is no status file. Each advisor call appends one `consult` row on every exit (`ok`, `timeout`, `error`). A rating or miss is a new row; the failure report derives the current label from the newest row.
- **Never reuse a name (`never reuse a name`)**:
  - Key Stop-hook rows on `(session_id, turn_key)` where `turn_key` comes from the harness's native per-turn identifier (`prompt_id` in Claude Code, `turn_id` in Codex, `conversationId + stepIdx/executionNum` in Antigravity), never on terminal or pane IDs (`HC_TERMINAL_ID`), which host multiple sessions over time.
- **Defer unverified optimizations (`worst case "slower" -> defer`)**:
  - Do not run LLM calls on `PreToolUse`, `PostToolUse`, or `Stop` (where p50 ~234 ms across 100 tool steps adds 25-50 s of serial latency). The person decides *whether* to consult; deterministic topic routing decides *which* advisor in under 1 ms.

---

## 3. Non-Negotiable Invariants

1. **Subscription-only auth by default**: `summon` never routes frontier consultations through pay-as-you-go API keys unless explicitly configured. `claude` subprocesses always strip `ANTHROPIC_API_KEY` from their inherited environment (preventing `.zshenv` API-key fallback) and never pass `--bare`. `summon doctor` verifies live auth modes across all configured runners.
2. **Read-only advisors**: Advisors run read-only, enforced by CLI flags and settings, never by prompt instruction alone. The adapters accept only `readonly` and `no_tools`. This covers accounts and the browser as well as files: reviewed text is untrusted, so an advisor must not reach MCP servers or connectors that act outside its sandbox.
3. **Zero recursion**: Every advisor subprocess receives `ADVISE_DEPTH=1`. Both `summon review` (unless `--force`) and `summon hook stop` exit `0` immediately when `ADVISE_DEPTH` is non-empty.
4. **Record-only hook**: `summon hook stop` appends at most one row per call and always allows the turn to stop (`exit 0`). It never blocks and never starts an advisor; any error is swallowed.
5. **No orphan subprocesses**: Every advisor CLI runs in a dedicated POSIX session/process group (`start_new_session=True`). A timeout or a Python exception in `summon` (including Ctrl-C) terminates the whole process group. Known gap: `SIGTERM` or `SIGHUP` sent to `summon` itself ends `summon` without that cleanup, so the advisor keeps running until it finishes (reproduced 2026-12-19). `SIGKILL` cannot be handled at all.
6. **Self-advising avoidance**: Routing walks the matched route's ordered `advisors` list and skips entries whose `skip_callers` or `skip_models` match the current caller, selecting the first orthogonal advisor (unless the user explicitly passed `--to <advisor>`).

---

## 4. Lifecycle and State Model

`summon` has no daemon and no mutable status table. It writes one file, `$SUMMON_STATE_DIR/events.jsonl` (default `~/.local/state/summon`). SPEC.md Section 4 lists each row's fields.

| Row | Writer | Meaning |
|---|---|---|
| `consult` | `summon review` | One advisor's answer to one question, including the question and the answer text. |
| `rating` | `summon rate` | Whether that advice changed what was done (`useful` / `noise`), and who decided (`user:` / `agent:` note). |
| `miss` | `summon miss` | A consultation that should have happened, in the user's or agent's words. |
| `gate` | `summon hook stop` | One finished turn; `triggered` marks edits without verification, many edited files, or a failing tail. |

### Human Trigger

A review is meant to run only when a person asks: the user types `/summon` or `$summon`, or agrees when the agent suggests one. Only the skill's wording enforces this. It tells agents to suggest a review in one sentence and wait; the CLI has no hold and no call cap, so an agent that ignores the skill can still run one. v0.2's propose-confirm loop, Jev classifier, and keyword routes existed to automate that decision; in 18 days of use they produced no rejected proposal and no rating, so v0.3 removed them.

### Failure Collection

The ledger exists to answer two questions: which advice did not help, and which mistakes no review was asked to catch. `summon log --failures` derives both from the rows on every call:

- advice whose newest rating is `noise`, with the question and the answer that missed;
- every recorded `miss`;
- sessions with flagged Stop-hook turns and no consultation, as candidate misses for the person to judge.

The agent writes ratings and misses itself when the outcome is clear (`agent:` notes), so collection does not depend on the person remembering to label. These cases become the evidence for any later automatic trigger (Section 6).

### Cost Discipline

Even on flat-rate subscriptions (`Claude Pro/Max`, `ChatGPT`, `Antigravity`), 5-hour and 7-day rolling windows are finite. The person who triggers each review is the budget; `summon` adds no call caps.

1. **Nested-advisor suppression**: `claude` subprocesses receive `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1` so an advisor call never triggers inner `/advisor` calls.
2. **Plan-focused light mode (`--plan <file>` / `--no-tools`)**: Reviewing a written plan (`--plan DESIGN.md`) sends only the plan document and the question with repo-crawling tools disabled by default (`--no-tools`), completing in a single forward pass (~3-5k input tokens per model) instead of multi-turn repo crawling.
3. **Targeted multi-advisor fan-out (`fanout = 2` / `--to fable,codex-astra`)**: Parallel consultation across multiple advisors runs concurrently in separate process groups and merges deterministically in Python (`UNANIMOUS` / `SPLIT` / `PARTIAL` lattice) at zero extra LLM synthesis cost.

### Failure and Edge-Case Walk

- **Advisor exceeds deadline**: `summon` kills the advisor's process group and appends a `consult` row with `status = "timeout"`. The panel reports the timeout alongside any other advisor's answer.
- **Duplicate hook registration or concurrent `Stop`**: Each call appends its own `gate` row. The failure report counts flagged turns per session, so a duplicate row inflates a count but cannot create or hide a candidate session.
- **Subagent turns**: Hooks carrying Claude's `agent_id` or mismatching `CODEX_THREAD_ID != session_id` exit `0` without recording.
- **Dirty Git worktree on read-only turn**: The hook flags from `turn_edited_files` and `turn_failures` in the current turn's transcript entries, ignoring pre-existing `git diff` hunks when the current turn made no edits and had no tail errors.
- **Empirical conflict between executor and advisor**: If file contents or command output contradict a finding, the agent tells the user and may suggest one follow-up with `summon review --reconcile "<evidence>"`. The advisor runs in a fresh session, so the follow-up carries the original question and finding.

---

## 5. Boundary Findings Established Before v1

Direct empirical checks against the three CLIs shaped the contracts in `SPEC.md`:

1. **`agy` headless flags**:
   - `-p` takes the prompt as its immediate argument (`-p "<prompt>"` must come after flags or as `-p=...`).
   - `--mode plan` triggers interactive `implementation_plan.md` approval and stalls headless consultation; `--mode plan` combined with `--disable-slash-commands` emits a no-effect warning.
   - Working read-only invocation: `agy --sandbox --disable-slash-commands --settings '{"permissions":{"deny":["command(*)","write_file(/)"]}}' --model <model> --print-timeout <N>s -p "<prompt>"`. Rules are `<category>(<path prefix>)` matched against the resolved path (`/tmp` is `/private/tmp`); bare tool names such as `write_file` or `run_command` match nothing, and a user `toolPermission = "always-proceed"` then lets every write and command through (verified on agy 1.5.23).
   - `agy usage --output-format json` reports quota without spending tokens and exits `1` with "Please sign in" when signed out, so `summon doctor` uses it as the sign-in check (verified on agy 1.6.4). Orca's source adds that the subcommand needs agy 1.5.22, that a brief token-refresh failure prints the same text, and that a signed-in account without a quota summary also exits `1`; doctor reports that last case as "could not check".
2. **`codex exec` and hooks**:
   - `codex exec` loads `~/.codex/hooks.json` (`SessionStart`, `UserPromptSubmit`, `Stop`) unless `--ignore-user-config` is set. `ADVISE_DEPTH=1` in the child environment stays mandatory as the recursion fence for every runner.
   - `-s read-only` limits local files and shell commands only. With the user's config loaded, the advisor also saw Chrome DevTools, Gmail, Google Drive, and Dropbox tools, and an MCP call ran without approval. `--ignore-user-config --disable plugins --disable apps` leaves no MCP server, connector, or hook, keeps the ChatGPT login, and ignores MCP servers in the reviewed repository's `.codex/config.toml`; an unknown `--disable` name is an error, so a renamed feature fails the review instead of reopening access (verified on codex 0.180.0).
   - An execpolicy rule with `decision="allow"` in `~/.codex/rules` runs its command outside the sandbox even under `-s read-only`: an allowed `touch` created a file, and `--ignore-rules` blocked it (verified on codex 0.180.0).
   - Known gap: system-level configuration (`/etc/codex/config.toml` or managed settings) still loads, so an administrator can add MCP servers or hooks to a review (not tested).
   - Working read-only invocation: `codex exec -s read-only --ephemeral --skip-git-repo-check --ignore-user-config --ignore-rules --disable plugins --disable apps -c approval_policy="never" --effort <effort> -C <cwd> -m <model> -o <outfile> -` with prompt on stdin.
3. **`claude` headless and ambient API keys**:
   - Non-interactive shells often source `~/.zshenv` or similar env files that export `ANTHROPIC_API_KEY`, silently flipping `claude` from subscription OAuth to pay-as-you-go API billing. `--bare` also disables OAuth/keychain.
   - Working read-only invocation: `env -u ANTHROPIC_API_KEY claude -p --model <model> --tools "Read,Grep,Glob" --strict-mcp-config --no-session-persistence --disable-slash-commands --setting-sources "" --system-prompt "<sys>" "<prompt>"`.
4. **Caller auto-detection without `--dir` ambiguity**:
   - Multiple terminals routinely share a working directory. `summon` resolves caller identity deterministically via `ANTIGRAVITY_CONVERSATION_ID` (`agy`), `CODEX_THREAD_ID` (`codex`), and ancestor-PID lookup in `~/.claude/sessions/<pid>.json` (`claude`).

---

## 6. Deferred and Removed

- **Automatic triggers** (a blocking Stop gate or an agent-initiated review): deferred until `summon log --failures` shows misses that a Stop-hook flag would have caught. The `gate` rows already record what such a trigger would have seen.
- **Mid-turn `PostToolUse` / `PostToolUseFailure` nudges**: deferred for the same reason.
- **Removed in v0.3**: `summon run` (delegated edits), `summon confirm` / `skip` (the propose loop), `summon budget` and call caps, the Jev classifier, keyword/path/tool route matchers, and Stop-hook claim files with `summon gc`.
