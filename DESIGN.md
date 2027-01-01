# DESIGN.md — Cross-Model Second Opinion (`summon`)

## 1. Goal and Problem

Coding agents fail in predictable, model-correlated ways. Anthropic's built-in `/advisor` (`advisor_20260301`) pairs a cheap executor (Haiku/Sonnet) with a stronger model from the same vendor (Opus) via a zero-argument server-side tool. That design solves vertical cost scaling inside one API provider, but misses three requirements when an operator already runs multiple frontier agent CLIs (`claude`, `codex`, `agy`):

1. **Cross-family second opinions**: A reviewer from the same model family shares the executor's blind spots. An operator wants the reviewer chosen from another family, by task: `opus` on design, `neon` on pre-commit code review, `codex-astra` on adversarial panels, `carbon` on prose.
2. **Repository-grounded verification**: Anthropic's server-side advisor has zero tools and sees only files the executor chose to read. Unread callers, config files, and runbooks remain invisible to both models.
3. **Audit trail**: Recording each consultation (question, advisor response, `head_sha`) plus explicit ratings and misses lets the operator inspect where advice helped or missed.

`summon` is a strictly one-way, human-triggered CLI. It routes each review by `--topic` or `--to` to local subscription CLIs (`codex`, `claude`, `agy`), enforces CLI-native read-only isolation, runs panels concurrently, and appends consultations, ratings, and misses to one ledger. It does not inspect host-agent transcripts, run a daemon, register lifecycle hooks, or route through a pay-as-you-go API proxy.

---

## 2. Design Principles

- **Right layer (`right layer`)**:
  - *Execution*: Delegate advisor turns to installed subscription CLIs (`codex exec`, `claude -p`, `agy -p`) under their native read-only flags instead of re-implementing multi-provider tool loops over API keys.
  - *Context*: Send the question and optional `--plan` file. When `agy` has file access, its adapter includes the starting commit ID so it can avoid reading `.git`. The advisor reads the repository itself with fresh eyes instead of inheriting the executor's session transcript or working-tree noise.
  - *Whole input or none*: A prompt over an advisor's size limit is refused before any call. Cutting it, or telling the advisor to read the rest, is not reliable: `claude` was denied a file outside its workspace, and `codex` skipped the rest and still answered `PROCEED` (one probe each, 2026-12-30).
  - *One-way boundary*: `summon` wraps downstream advisor CLIs; it does not crawl host-agent PID trees, scrape `catchup` output, parse transcript JSONL, or sit on host Stop hooks.
  - *Delegated edits*: Handing work to another agent belongs to the agent's own subagents or an orchestrator. `summon` only reviews.
- **Primitives in code, policy in config (`separation of mechanism and policy`)**:
  - Code implements topic/target routing, bundle framing, sandboxed subprocess execution, doctor checks, and the append-only ledger.
  - Routes (`oracle`, `review`, `critic`, `prose`, `computer-use`), aliases, and advisor profiles live exclusively in `$SUMMON_CONFIG_DIR/config.toml` (default `~/.config/summon/config.toml`).
- **Single writer (`single writer`)**:
  - Only the caller mutates the workspace; every advisor runs under CLI-enforced read-only flags (`codex -s read-only`, `claude --tools Read,Grep,Glob`, `agy --sandbox` with `write_file`/`command` denied). No adapter accepts a write mode.
  - The main thread appends each result to `events.jsonl` once. With `--stream` it records each answer before printing it, even while other advisors run.
- **Attempt is not status (`attempt is not status`)**:
  - There is no status file. Each advisor call appends one `consult` row on every exit (`ok`, `timeout`, `error`). A rating or miss is a new row; `summon log --failures` derives the current view from the newest rows.

---

## 3. Non-Negotiable Invariants

1. **Subscription-only auth by default**: `summon` never routes frontier consultations through pay-as-you-go API keys unless explicitly configured. `claude` subprocesses always strip `ANTHROPIC_API_KEY` from their inherited environment and never pass `--bare`. `summon doctor` verifies live auth modes across all configured runners.
2. **Read-only advisors**: Advisors run read-only, enforced by CLI flags and settings, never by prompt instruction alone. This covers accounts and the browser as well as files: reviewed text is untrusted, so an advisor must not reach MCP servers or connectors that act outside its sandbox. Under `--no-tools`, `claude` receives `--tools ""`, `agy` denies `read_file(/)` and runs in an empty scratch directory, and `codex` runs in an empty scratch directory (`-C <scratch>`).
3. **Zero recursion**: Every advisor subprocess receives `ADVISE_DEPTH=1`. `summon review` exits `0` immediately when `ADVISE_DEPTH` is non-empty (unless `--force`).
4. **No orphan subprocesses**: Every advisor CLI runs in a dedicated POSIX session/process group (`start_new_session=True`). A timeout, Python exception, Ctrl-C (`SIGINT`), `SIGTERM`, or `SIGHUP` to `summon` terminates every active advisor process group: `SIGTERM`, then `SIGKILL` if any member is left. The signal handler only sets a flag, and the call that started an advisor kills it, so each process has one owner and results are recorded before `summon` exits. A signal that was already ignored at startup (`nohup`, a shell background job) stays ignored. Only `SIGKILL` to `summon` itself cannot be handled.
5. **Self-advising avoidance**: Routing walks the matched route's ordered `advisors` list and skips entries whose `skip_callers` or `skip_models` match the caller, selecting the first orthogonal advisor (unless the user explicitly passed `--to <advisor>`).

---

## 4. Lifecycle and State Model

`summon` has no daemon and no mutable status table. It writes one file, `$SUMMON_STATE_DIR/events.jsonl` (default `~/.local/state/summon`, falling back to `~/.local/state/advise` when that file already exists). SPEC.md Section 4 lists each row's fields.

| Row | Writer | Meaning |
|---|---|---|
| `consult` | `summon review` | One advisor's answer to one question, including the question, answer text, and reviewed `head_sha`. |
| `rating` | `summon rate` | Whether that advice changed what was done (`useful` / `noise`), and who decided (`user:` / `agent:` note). |
| `miss` | `summon miss` | A consultation that should have happened, in the user's or agent's words. |

### Human Trigger

A review is meant to run only when a person asks: the user types `/summon` or `$summon`, or agrees when the agent suggests one. Only the skill's wording enforces this; the CLI adds no hold and no call caps.

### Cost Discipline

1. **Nested-advisor suppression**: `claude` subprocesses receive `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1` so an advisor call never triggers inner `/advisor` calls.
2. **Plan-focused light mode (`--plan <file>` / `--no-tools`)**: Reviewing a written plan or diff (`--plan DESIGN.md`) sends only the file and the question with repo-crawling tools disabled by default (`--no-tools`), completing in a single pass unless `--with-tools` is passed.
3. **Parallel multi-advisor fan-out (`fanout = 2` / `--to fable,codex-astra`)**: Advisors run concurrently in separate process groups and are printed side by side without a second synthesis model or a worst-verdict voting layer.

---

## 5. Boundary Findings Established Empirically

1. **`agy` headless flags**:
   - `-p` takes the prompt as its immediate argument (`-p "<prompt>"` must come after flags or as `-p=...`).
   - `--mode plan` triggers interactive `implementation_plan.md` approval and stalls headless consultation.
   - Working read-only invocation: `agy --disable-slash-commands --sandbox --settings '{"permissions":{"deny":["command(*)","write_file(/)"]}}' --model <model> --effort <effort> --print-timeout <N>s -p "<prompt>"`. Rules are `<category>(<path prefix>)` matched against the resolved path; bare tool names match nothing (verified on agy 1.5.23).
   - `agy` drops everything past about 191,000 bytes of one message and still exits `0`; 119,885 bytes arrived whole. Plain `-p` does not read stdin, and `--input-format stream-json`, which does, cuts at the same size (verified on agy 1.6.6). Linux also rejects any single argument of 128 KiB or more. Hence the lower `agy` limit.
   - `agy usage --output-format json` reports quota without spending tokens and exits `1` with "Please sign in" when signed out, so `summon doctor` uses it as the sign-in check (verified on agy 1.6.4).
2. **`codex exec` and isolation**:
   - `-s read-only` limits local files and shell commands only. With the user's config loaded, the advisor also saw MCP servers, plugins, and account connectors, and `decision="allow"` execpolicy rules ran outside the sandbox. `--ignore-user-config --ignore-rules --disable plugins --disable apps` strips all of them while keeping the ChatGPT login (verified on codex 0.180.0).
   - Prompts of 800 KB, in English code and in Chinese, were read to the end by `codex` and `claude` (2026-12-30). Codex source caps a message at 1,048,576 characters (not tested).
   - Known gap: system-level configuration (`/etc/codex/config.toml` or managed settings) still loads (not tested).
   - Working read-only invocation: `codex exec -s read-only --ephemeral --skip-git-repo-check --ignore-user-config --ignore-rules --disable plugins --disable apps -c approval_policy="never" --effort <effort> -C <cwd> -m <model> -o <outfile> -` with prompt on stdin. Under `--no-tools`, `-C` points to an empty scratch directory.
3. **`claude` headless and ambient API keys**:
   - Non-interactive shells often export `ANTHROPIC_API_KEY`, silently flipping `claude` from subscription OAuth to pay-as-you-go API billing. `--bare` disables OAuth/keychain.
   - Working read-only invocation: `env -u ANTHROPIC_API_KEY claude -p --model <model> --effort <effort> --no-session-persistence --disable-slash-commands --tools "Read,Grep,Glob" --strict-mcp-config --setting-sources "" --system-prompt "<sys>"` with prompt on stdin.
4. **Caller auto-detection**:
   - Pure environment-variable check: `ANTIGRAVITY_CONVERSATION_ID` (`agy`), `CODEX_THREAD_ID` (`codex`), `CLAUDECODE` / `CLAUDE_CODE_SESSION_ID` (`claude`). No PID-tree crawling or transcript reads.
   - Caller model for `skip_models`: `--model-hint`, then `SUMMON_CALLER_MODEL`, then ambient `ANTHROPIC_MODEL` when Claude Code is detected. `SUMMON_CALLER_MODEL` still applies when `--caller` is set outside that harness.
5. **Effort flags** (verified on `claude 2.1.358`, `codex-cli 0.180.0`, and `agy`):
   - `claude -p --effort` and `codex exec --effort` both accept `low`, `medium`, `high`, `xhigh`, and `max` and pass them through unchanged.
   - `agy --effort` accepts `low`, `medium`, `high`, and `xhigh` on `gemini-4-neon` (no `max`), and `low`, `medium`, and `high` on `gemini-4-carbon`. `AgyAdapter` clamps `max` to `xhigh` so a panel-wide `--effort max` runs `neon` at its highest tier instead of failing. Route resolution applies the same effective effort up front so `--dry-run`, stderr, and `events.jsonl` always record the effort actually sent. `summon doctor` checks `agy models` for `model` or `model-effort`, and fails when the listing is effort-suffixed but the configured tier is absent.

---

## 6. Removed

- **Removed in v0.3**: `summon run` (delegated edits), `summon confirm`/`skip`, `summon budget`, the Jev classifier, keyword/path/tool route matchers, and blocking Stop-hook claim files with `summon gc`.
- **Removed in v0.5**: record-only Stop hook (`summon hook stop` kept only as a fail-open no-op stub while existing harness hook configs are cleaned up), `--context summary`, `catchup` Markdown scraping, JSONL transcript parsers, per-turn Git attribution, `summon route`, `--reconcile`, implicit default subcommand, and the panel worst-verdict voting lattice.
