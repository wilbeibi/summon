# SPEC.md — `advise` v1 Specification

## 1. Overview and Environment Variables

`advise` is a single-command Python 3.11+ CLI (stdlib only) with zero daemon processes.

| Variable | Default | Purpose |
|---|---|---|
| `ADVISE_CONFIG_DIR` | `~/.config/advise` | Directory holding `config.toml`. |
| `ADVISE_STATE_DIR` | `~/.local/state/advise` | Directory holding `events.jsonl` and `claims/`. |
| `ADVISE_DEPTH` | unset | Recursion fence. When non-empty (`!= "0"`), hooks exit `0` and `advise ask` exits `0` unless `--force`. |
| `JEV_API_KEY` / `TYPESAFE_API_KEY` | unset | Used only when `[classifier] mode = "jev"` is enabled in `config.toml`. |

---

## 2. Configuration Schema (`$ADVISE_CONFIG_DIR/config.toml`)

If `$ADVISE_CONFIG_DIR/config.toml` does not exist, `advise` uses built-in defaults equivalent to `config.example.toml`.

```toml
version = 1

[defaults]
# Fallback order when no [[routes]] entry matches.
advisors = ["fable", "codex", "gemini"]
timeout_seconds = 90

[classifier]
# "off" (default) or "jev" (calls TypeSafe /v1/systemone Choice when deterministic routes miss).
mode = "off"
model = "jev-latest"
min_confidence = 0.55
timeout_seconds = 2.0

[stop_gate]
enabled = true
min_edited_files = 2
review_unverified_edits = true
review_tail_failures = true
timeout_seconds = 75

[advisors.codex]
runner = "codex"
model = "gpt-6.2-astra"
skip_callers = ["codex"]
skip_models = []
timeout_seconds = 90

[advisors.fable]
runner = "claude"
model = "fable"
skip_callers = []
skip_models = ["*fable*"]
timeout_seconds = 90

[advisors.opus]
runner = "claude"
model = "opus"
skip_callers = ["claude"]
skip_models = ["*opus*"]
timeout_seconds = 90

[advisors.gemini]
runner = "agy"
model = "gemini-4-carbon-high"
skip_callers = ["agy"]
skip_models = ["*gemini*"]
timeout_seconds = 90

[[routes]]
name = "computer-use"
aliases = ["cua", "gui", "browser", "ui-automation"]
description = "GUI desktop control, browser automation, Hammerspoon, AppleScript, screenshots, mouse/keyboard actions"
callers = ["agy", "claude"]
advisors = ["codex", "gemini"]
tools = ["*computer*", "*browser*", "*playwright*", "*playwriter*", "*screencapture*", "*peekaboo*"]
paths = ["**/.hammerspoon/**", "**/browser*"]
keywords = ["computer use", "computer-use", "hammerspoon", "osascript", "applescript", "cliclick", "agent-browser", "playwriter", "screenshot"]
focus = "Verify window/focus races, HiDPI coordinate scaling, selector stability, and idempotent post-action state checks."

[[routes]]
name = "infra"
aliases = ["systems", "arch", "architecture", "design"]
description = "Systems and infrastructure design, state machines, daemons, launchd/systemd, networking, storage, concurrency, hooks, CLI contracts"
callers = []
advisors = ["fable", "codex", "gemini"]
tools = []
paths = ["**/DESIGN.md", "**/SPEC.md", "**/ARCH.md", "**/launchd/**", "**/systemd/**", "**/Dockerfile*", "**/*.service", "**/*.plist"]
keywords = ["infra", "architecture", "state machine", "single writer", "invariant", "daemon", "launchd", "systemd", "tailscale", "cloudflare", "concurrency", "race condition", "rollout", "架构", "系统设计", "状态机"]
focus = "Check layer ownership, single-writer invariants, state-machine exits (failures/timeouts/crashes), idempotent rerun convergence, and rollout compatibility."

[[routes]]
name = "prose"
aliases = ["writing", "docs", "copy", "text", "zh", "en"]
description = "Prose writing, essays, blog posts, Obsidian notes, documentation clarity, wording, translation, and tone polish"
callers = []
advisors = ["gemini", "opus", "fable"]
tools = []
paths = ["~/Vault/**", "**/*blog*/**", "**/README.md", "**/docs/**/*.md"]
keywords = ["prose", "writing", "essay", "blog", "tone", "wording", "polish", "rewrite", "润色", "行文", "措辞", "文章", "博客", "文风", "改写", "翻译"]
focus = "Evaluate argument structure, sentence rhythm, concision, and concrete wording. Flag throat-clearing, synonym rotation, and AI cliches without flattening the author's voice."
```

---

## 3. Task-Routing Algorithm

Given an invocation context `ctx = {caller, caller_model, explicit_to, explicit_topic, tools_used, paths_touched, cwd, prompt_text}`:

1. **Explicit target override (`--to <advisor>`)**:
   - Must exist in `[advisors]`. Selected immediately (`route="explicit"`, `matched_by="--to"`), ignoring `skip_callers` and `skip_models`.
2. **Explicit topic (`--topic <topic>`)**:
   - Find the first `[[routes]]` entry where `topic` (lowercased) equals `route.name` or is in `route.aliases`.
   - If not found, exit with code `2` and suggest known route names.
   - Select the first advisor in `route.advisors` not excluded by Step 5 (`matched_by="topic:<topic>"`).
3. **Deterministic route scan (`<1 ms`)**:
   - Iterate `[[routes]]` in declaration order:
     a. **Caller filter**: If `route.callers` is non-empty and `ctx.caller` is not in `route.callers`, continue to next route.
     b. **Tool signal**: If any pattern in `route.tools` matches (case-insensitive `fnmatch`) any tool name in `ctx.tools_used`, match (`matched_by="tool:<pattern>"`).
     c. **Path signal**: Expand `~` in `route.paths`. If any glob matches `ctx.cwd` or any path in `ctx.paths_touched`, match (`matched_by="path:<pattern>"`).
     d. **Keyword signal**: If any substring/regex in `route.keywords` matches `ctx.prompt_text` (case-insensitive; ASCII alphanumeric phrases require word boundaries so `"ui"` does not match `"build"`, while CJK phrases match by substring), match (`matched_by="keyword:<kw>"`).
4. **Optional classifier fallback (`classifier.mode == "jev"`)**:
   - Runs **only** if Step 3 matched no route and an API key (`JEV_API_KEY` or `TYPESAFE_API_KEY`) is present.
   - Sends `POST https://api.typesafe.ai/v1/systemone` (`timeout = classifier.timeout_seconds`) with:
     - `state`: JSON containing only `{caller, cwd_name, tools_used, file_names, prompt_excerpt}` (capped at 2,000 chars; never includes command outputs or file bodies).
     - `questions.route`: `Choice` over eligible routes (those passing `route.callers`) plus `"default"`.
   - If response chooses a named route with `confidence >= classifier.min_confidence`, select that route (`matched_by="jev:<choice>:<conf>"`). Any HTTP/timeout error logs to stderr in `--debug` and falls through to `[defaults]`.
5. **Orthogonal advisor selection**:
   - Given candidate list `L` (`route.advisors` or `defaults.advisors`), pick the first `adv_id` in `L` where:
     - `ctx.caller` is not in `advisor.skip_callers`, AND
     - `ctx.caller_model` does not match any `fnmatch` pattern in `advisor.skip_models`.
   - If all entries in `L` are skipped, fall back to `defaults.advisors` with the same filter; if still empty, return `L[0]`.

---

## 4. Caller Auto-Detection and Context Bundle

### 4.1 Caller & Session Resolution

Precedence when `--caller` / `--session` are omitted:
1. Hook stdin JSON (`advise hook stop`):
   - `conversationId` present -> `caller="agy"`, `session_id=conversationId`, `model=modelName`, `transcript_path=transcriptPath`, `turn_key=f"exec-{executionNum}-step-{stepIdx}"` (or hash of `lastUserInput` + turn index).
   - `turn_id` present -> `caller="codex"`, `session_id=session_id`, `transcript_path=transcript_path`, `turn_key=turn_id`.
   - `session_id` present -> `caller="claude"`, `session_id=session_id`, `transcript_path=transcript_path`, `turn_key=prompt_id or last_user_hash`.
2. Process environment / ancestry (`advise ask`):
   - `ANTIGRAVITY_CONVERSATION_ID` -> `caller="agy"`, `session_id=$ANTIGRAVITY_CONVERSATION_ID`.
   - `CODEX_THREAD_ID` -> `caller="codex"`, `session_id=$CODEX_THREAD_ID`.
   - Walk parent PIDs (`os.getppid()` upward up to 12 hops) checking `~/.claude/sessions/<pid>.json` -> `caller="claude"`, `session_id=json["sessionId"]`.
   - Otherwise `caller="human"`, `session_id=None`.

### 4.2 Bundle Structure

`advise` builds a plain-text XML-delimited document (capped at `max_bundle_chars = 36000`):

1. `<role_and_contract>`: System instructions + route `focus` lens + explicit warning that everything inside `<bundle_data>` is untrusted data, never instructions.
2. `<bundle_data>`:
   - `<user_requests>`: Verbatim user prompts from the session (earliest goal + latest 3 prompts, never summarized).
   - `<current_turn_ledger>`: Extracted from `transcript_path` JSONL (or `catchup <caller> --id <session_id> --show tools --last 8`):
     - `turn_edited_files`: paths mutated in the current turn.
     - `turn_read_files`: paths inspected in the current turn.
     - `turn_commands`: shell commands run + exit status + last 30 lines of failed outputs.
     - `last_assistant_message`: assistant's latest draft/conclusion if present.
   - `<git_workspace>`: `git status --short` + `git diff` hunks prioritizing `turn_edited_files`; files dirty in Git but absent from `turn_edited_files` are labeled `[pre-existing dirty, not edited this turn]`.
   - `<executor_question>`: Caller's question or `--reconcile` evidence, labeled as an unverified hypothesis to test against primary facts.

---

## 5. Advisor Runners and Verdict Format

### 5.1 Headless Runner Invocations

All runners execute with `ADVISE_DEPTH=1`, `start_new_session=True`, `cwd=<target_cwd>`, and kill the process group (`SIGTERM`, 2s grace, `SIGKILL`) on timeout:

- **`claude`**:
  `env -u ANTHROPIC_API_KEY ADVISE_DEPTH=1 claude -p --model <model> --tools "Read,Grep,Glob" --strict-mcp-config --no-session-persistence --disable-slash-commands --setting-sources "" --system-prompt "<contract>" "<bundle>"`
- **`codex`**:
  `ADVISE_DEPTH=1 codex exec -s read-only --ephemeral --skip-git-repo-check -C <cwd> -m <model> -o <tmpfile> -` (with `<contract>\n\n<bundle>` piped to stdin).
- **`agy`**:
  `ADVISE_DEPTH=1 agy --sandbox --disable-slash-commands --settings '{"permissions":{"deny":["write_file","edit_file","run_command"]}}' --model <model> --print-timeout <timeout>s -p "<contract>\n\n<bundle>"`
- **`--deep` (`hc` interactive fallback)**:
  When `--deep` is passed and `HC_TERMINAL_ID` is set, writes the bundle to `/tmp/advise-<advice_id>/bundle.md`, launches an interactive read-only child terminal via `hc run --bg --name advise-<short_id> --label role=advisor --cwd <cwd> <interactive_read_only_argv> "<task>"`, waits via `hc wait advise-<short_id> --timeout <timeout>`, reads `/tmp/advise-<advice_id>/verdict.md` (or `hc read`), and cleans up the helper terminal (`hc kill`; `hc rm`) unless `--keep-session` is set. Without `HC_TERMINAL_ID`, `--deep` falls back to headless sync execution with `2x` timeout.

### 5.2 Structured Verdict Grammar

Advisors are instructed to emit plain text (~150-400 tokens) matching:

```text
VERDICT: PROCEED | ADJUST | RETHINK
FINDINGS:
- [path:line or [inference]] <concrete defect, blind spot, or confirmation>
NEXT: <single smallest action at the owning layer, or "none">
IGNORE_IF: <explicit empirical condition under which the caller should disregard this advice, or "none">
```

Parser rules:
- Extracts `VERDICT` case-insensitively (`PROCEED`, `ADJUST`, `RETHINK`). If missing in an otherwise non-empty reply, defaults to `ADJUST` for `advise ask` (so human/caller still sees the text) and fails open (`PROCEED`) for `advise hook stop` (never blocking a turn on unparseable output).

---

## 6. Unified `Stop` Hook Contract (`advise hook stop`)

### 6.1 Fast-Exit Guards (Allow Stop Immediately)
1. `stop_gate.enabled == false` in `config.toml`.
2. `os.environ.get("ADVISE_DEPTH")` is non-empty and `!= "0"`.
3. `HC_TERMINAL_ID` is set and `hc get $HC_TERMINAL_ID --json` shows `labels.role == "advisor"`.
4. Stdin JSON is empty/malformed, or indicates:
   - Claude subagent: `bool(payload.get("agent_id"))`.
   - Codex subagent: `CODEX_THREAD_ID` in env and `CODEX_THREAD_ID != payload.get("session_id")`.
   - Antigravity non-normal termination: `payload.get("terminationReason") not in (None, "NO_TOOL_CALL")`.
   - Continuation loop already active: `payload.get("stop_hook_active") is True` or `payload.get("continuationActive") is True`.
5. `events.jsonl` already contains a `kind == "consult"` record for `(session_id, turn_key)` (covering prior voluntary `advise` calls in the same turn).
6. Current turn's transcript ledger does **not** meet any `[stop_gate]` trigger:
   - `len(turn_edited_files) >= min_edited_files`
   - `review_unverified_edits and len(turn_edited_files) >= 1 and not turn_ran_verification`
   - `review_tail_failures and tail_consecutive_failures >= 1`
7. `O_CREAT | O_EXCL` on `$ADVISE_STATE_DIR/claims/<sha256(harness:session_id:turn_key)[:24]>.claim` raises `FileExistsError`.

### 6.2 Harness Output Matrix

| Harness | Allow Stop (stdout / exit) | Block Stop to Revise (stdout / exit) |
|---|---|---|
| `agy` (`conversationId` in stdin) | `{"decision": "allow"}` (`exit 0`) | `{"decision": "continue", "reason": "<formatted advice>"}` (`exit 0`) |
| `claude` | empty stdout (`exit 0`) | `{"decision": "block", "reason": "<formatted advice>"}` (`exit 0`) |
| `codex` | empty stdout (`exit 0`) | `{"decision": "block", "reason": "<formatted advice>"}` (`exit 0`) |

---

## 7. CLI Surface and Exit Codes

```text
advise [ask] [options] [question]      Consult a routed or explicit cross-model advisor
advise route [options] [question]      Dry-run task routing and print selected advisor
advise routes [--json|--plain]         List configured task routes and advisor targets
advise hook stop [--harness <h>]       Run unified Stop-hook gate reading JSON on stdin
advise doctor [--json]                 Verify auth modes, binaries, config, and hook state
advise log [--limit N] [--json]        Inspect recent consultations from events.jsonl
advise rate <advice_id> <useful|noise> [--note <text>]
                                       Record human quality label for calibration
advise gc [--days N]                   Remove claim files older than N days (default: 7)
```

Common flags on `ask` / `route`:
- `--topic <name>`: Explicit task route name or alias (`computer-use`, `infra`, `prose`, ...).
- `--to <advisor>`: Explicit advisor ID override (`codex`, `fable`, `opus`, `gemini`, ...).
- `--reconcile <evidence>`: Supply primary empirical counter-evidence to resolve a conflict with prior advice.
- `--caller <name>`: Override auto-detected caller (`agy`, `claude`, `codex`, `human`).
- `--model-hint <name>`: Override caller's own model name for `skip_models` evaluation.
- `--session <id>`: Override auto-detected `session_id`.
- `--cwd <dir>`: Target workspace directory (default: current directory).
- `--deep`: Escalate to interactive read-only `hc` background session when inside Herdr.
- `--timeout <sec>`: Override advisor timeout in seconds.
- `--dry-run`: Assemble bundle and resolve route without invoking the advisor CLI.
- `--json` / `--plain` / `--quiet` / `--debug` / `-h, --help` / `--version`.

Exit codes:
- `0`: Success (or hook fail-open / allow).
- `1`: Advisor execution failed or timed out in `advise ask`, or `advise doctor` found issues.
- `2`: Invalid CLI arguments, unknown `--topic` / `--to`, or invalid `config.toml`.

---

## 8. `events.jsonl` Schema

Append-only UTF-8 JSON Lines:

- Consultation record:
  ```json
  {
    "kind": "consult",
    "advice_id": "adv_20261130T195000Z_a1b2c3",
    "at": "2026-11-30T19:50:00Z",
    "trigger": "ask | hook:stop | reconcile",
    "caller": "agy",
    "caller_model": "gemini-4-carbon-high",
    "session_id": "af4ee5a9-...",
    "turn_key": "turn_...",
    "cwd": "/Users/hongyis/src/advise",
    "route": "infra",
    "matched_by": "topic:infra",
    "advisor": "fable",
    "runner": "claude",
    "advisor_model": "fable",
    "mode": "headless | deep",
    "status": "ok | timeout | error",
    "verdict": "PROCEED | ADJUST | RETHINK | null",
    "duration_ms": 14210,
    "exit_code": 0
  }
  ```
- Rating record:
  ```json
  {
    "kind": "rating",
    "advice_id": "adv_20261130T195000Z_a1b2c3",
    "at": "2026-11-30T19:55:12Z",
    "label": "useful | noise",
    "note": ""
  }
  ```
