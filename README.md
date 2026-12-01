# advise

Task-routed cross-model advisor for coding agents (`agy`, `claude`, `codex`), usable across Herdr (`hc`), Rex, SSH, and plain shells.

`advise` combines three ideas in ~700 lines of stdlib Python:

1. **Task & cognitive-phase routing (`~/.config/advise/config.toml`)**:
   - `plan` / `experiment` (`fanout = 2`): sends upfront plans or ML/RL experiment designs to **`fable` + `carbon` in parallel** while `Neon` or `Codex` handles execution and hill-climbing.
   - `computer-use`: routes `agy` and `claude` GUI/browser problems to **`codex`** (`gpt-6.2-astra`).
   - `infra`: routes systems/state-machine work to **`fable`** (falling back to `codex`).
   - `prose`: routes writing and documentation polish to **`carbon`** (falling back to `opus`).
2. **Propose -> Confirm training loop (`approval.mode = "propose"`)**:
   - Agent summons spend **0 tokens** upfront: `advise` logs a `proposal` with turn features and prints `advise confirm <id>` / `advise skip <id>`. Your one-word confirmation (`y` / `only carbon` / `skip`) logs clean supervised training labels (`approved` / `redirected` / `rejected`) in `~/.local/state/advise/events.jsonl`.
3. **Strict subscription & quota discipline**:
   - Uses local subscription CLIs (`codex exec`, `claude -p` with `ANTHROPIC_API_KEY` stripped and nested `/advisor` disabled, `agy -p --sandbox`).
   - `--plan <file>` defaults to single-pass `--no-tools` mode (~3-5k input tokens, zero multi-turn repo crawling).
   - Rolling `1h` global and `5h` per-advisor call caps (`advise budget`) prevent runaway quota burn.

## Quickstart

```bash
ln -sf ~/src/advise/bin/advise ~/.local/bin/advise
cp ~/src/advise/config.example.toml ~/.config/advise/config.toml

advise doctor
advise routes
advise budget
```

## Single & Parallel Multi-Advisor Usage

```bash
# 1. Obsidian requirements / design note -> automatically routes to `plan` (Fable + Carbon in parallel)
advise --plan "$HOME/Vault/Meta-Obsidian/FreshRSS 与 Obsidian 剪藏阅读需求.md" \
  "检查问题定义、状态单写者归属与更简方案"

# 2. Confirm as-is, narrow to one advisor to save quota, or skip
advise confirm prop_20261201T173500Z_a1b2c3
advise confirm prop_20261201T173500Z_a1b2c3 --to carbon
advise skip prop_20261201T173500Z_a1b2c3 --reason "small local edit"

# 3. Direct immediate parallel panel (-y skips proposal when you invoke it yourself)
advise -y --to fable,carbon --with-tools --cwd ~/Vault \
  --plan "$HOME/Vault/Meta-Obsidian/FreshRSS 与 Obsidian 剪藏阅读需求.md" \
  "结合 AGENTS.md 评审状态与标签归属"
```

## Architecture and Specification

- [DESIGN.md](DESIGN.md) — Principles, invariants, propose-confirm training loop, and cost controls.
- [SPEC.md](SPEC.md) — Config schema, multi-advisor routing, panel synthesis lattice, and CLI contract.
