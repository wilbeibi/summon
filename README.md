# summon

Task-routed cross-model advisor for coding agents (`agy`, `claude`, `codex`), usable across Herdr (`hc`), Rex, SSH, and plain shells.

`summon` combines three ideas in ~700 lines of stdlib Python:

1. **Task & cognitive-phase routing (`~/.config/summon/config.toml`)**:
   - `plan` / `experiment` (`fanout = 2`): sends upfront plans or ML/RL experiment designs to **`fable` + `carbon` in parallel** while `Neon` or `Codex` handles execution and hill-climbing.
   - `computer-use`: routes `agy` and `claude` GUI/browser problems to **`codex`** (`gpt-6.2-astra`).
   - `infra`: routes systems/state-machine work to **`fable`** (falling back to `codex`).
   - `prose`: routes writing and documentation polish to **`carbon`** (falling back to `opus`).
2. **Propose -> Confirm training loop (`approval.mode = "propose"`)**:
   - Agent summons spend **0 tokens** upfront: `summon` logs a `proposal` with turn features and prints `summon confirm <id>` / `summon skip <id>`. Your one-word confirmation (`y` / `only carbon` / `skip`) logs clean supervised training labels (`approved` / `redirected` / `rejected`) in `~/.local/state/summon/events.jsonl`. A review that runs immediately (`-y`, or typed at your shell prompt) logs the same proposal with an implicit `approved` decision.
3. **Strict subscription & quota discipline**:
   - Uses local subscription CLIs (`codex exec`, `claude -p` with `ANTHROPIC_API_KEY` stripped and nested `/advisor` disabled, `agy -p --sandbox`).
   - `--plan <file>` defaults to single-pass `--no-tools` mode (~3-5k input tokens, zero multi-turn repo crawling).
   - Rolling `1h` global and `5h` per-advisor call caps (`summon budget`) prevent runaway quota burn.

## Quickstart

Run these commands from the checkout:

```bash
mkdir -p ~/.local/bin
ln -s "$PWD/bin/summon" ~/.local/bin/summon

summon doctor
summon routes
summon budget
```

To customize routing, copy `config.example.toml` to
`~/.config/summon/config.toml`. Existing Advise
config and event history are picked up when the corresponding Summon files
are absent.

## Use in an agent

A direct `/summon` or `$summon` request authorizes the review. The skill asks for confirmation when the agent suggests a consultation. Typed at an interactive shell prompt, `summon review "…"` calls the advisor immediately. Use `--propose` to preview the choice. Reviews started any other way (piped or redirected input, a script, `sh -c`, another program) default to a proposal and accept `-y` to run immediately.

Link this checkout's `skills/summon` directory into your agent's skill directory:

| Agent | Link destination | Example |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/summon` | `/summon Ask Fable and Carbon to review DESIGN.md` |
| Antigravity | `~/.gemini/config/skills/summon` | `/summon Ask Fable and Carbon to review DESIGN.md` |
| Codex | `~/.agents/skills/summon` | `$summon Ask Fable and Carbon to review DESIGN.md` |

## Single & Parallel Multi-Advisor Usage

```bash
# 1. Obsidian requirements / design note -> automatically routes to `plan` (Fable + Carbon in parallel)
summon review --propose --plan "$HOME/Vault/Meta-Obsidian/FreshRSS 与 Obsidian 剪藏阅读需求.md" \
  "检查问题定义、状态单写者归属与更简方案"

# 2. Confirm as-is, narrow to one advisor to save quota, or skip
summon confirm prop_20261201T173500Z_a1b2c3
summon confirm prop_20261201T173500Z_a1b2c3 --to carbon
summon skip prop_20261201T173500Z_a1b2c3 --reason "small local edit"

# 3. Direct immediate parallel panel (-y skips proposal when you invoke it yourself)
summon review -y --to fable,carbon --with-tools --cwd ~/Vault \
  --plan "$HOME/Vault/Meta-Obsidian/FreshRSS 与 Obsidian 剪藏阅读需求.md" \
  "结合 AGENTS.md 评审状态与标签归属"
```

## Architecture and Specification

- [DESIGN.md](DESIGN.md) — Principles, invariants, propose-confirm training loop, and cost controls.
- [SPEC.md](SPEC.md) — Config schema, multi-advisor routing, panel synthesis lattice, and CLI contract.
