# advise

Task-routed cross-model advisor for coding agents (`agy`, `claude`, `codex`), usable across Herdr (`hc`), Rex, SSH, and plain shells.

Instead of locking every consultation to one vendor's vertical hierarchy, `advise` routes each consultation by **task domain** and **caller** using `~/.config/advise/config.toml` — for example:

- `agy` or `claude` doing **computer use / browser automation** -> consults **`codex`** (`gpt-6.2-astra`)
- any agent doing **infrastructure / state-machine design** -> consults **`fable`** (falls back to `codex` if `fable` is the caller)
- any agent doing **prose / documentation / Chinese or English polish** -> consults **`gemini`** (`gemini-4-carbon-high`, falls back to `opus` if `agy` is the caller)

Every advisor runs over your existing local **subscription CLIs** (`codex exec`, `claude -p`, `agy -p`) under CLI-enforced read-only flags, grounded with structured session history (`catchup`) and turn-scoped Git state.

## Quickstart

```bash
ln -sf ~/src/advise/bin/advise ~/.local/bin/advise
mkdir -p ~/.config/advise
cp ~/src/advise/config.example.toml ~/.config/advise/config.toml

advise doctor
advise routes
```

Dry-run how a task routes without calling a model:

```bash
advise route --caller agy "Click the confirm dialog via Hammerspoon"
advise route --caller codex --topic infra "Check crash recovery in daemon"
advise route --caller claude --cwd ~/Vault "润色这段博客开头"
```

Consult an advisor:

```bash
advise --topic infra "Verify single-writer ownership before I split the state file"
advise --topic computer-use "Retina screenshot coordinates are off by 2x"
advise --topic prose "Cut throat-clearing without flattening voice"
advise --deep --topic infra "Audit all callers of try_claim_turn across the repo"
```

## Optional `Stop`-Hook Completion Gate

`advise hook stop` provides a single fail-open completion gate across all three harnesses. It skips read-only turns, subagents, recursive advisor calls, and turns already consulted, and blocks at most once per turn via an atomic `O_CREAT | O_EXCL` claim file.

- **Claude Code (`~/.claude/settings.json`)**:
  ```json
  {
    "hooks": {
      "Stop": [
        {
          "hooks": [
            {
              "type": "command",
              "command": "/Users/hongyis/.local/bin/advise hook stop --harness claude",
              "timeout": 90
            }
          ]
        }
      ]
    }
  }
  ```
- **Codex (`~/.codex/hooks.json`, append at end of `Stop` array)**:
  ```json
  {
    "hooks": [
      {
        "type": "command",
        "command": "/Users/hongyis/.local/bin/advise hook stop --harness codex",
        "timeout": 90
      }
    ]
  }
  ```
- **Antigravity (`~/.gemini/config/hooks.json`)**:
  ```json
  {
    "advise-stop-gate": {
      "Stop": [
        {
          "type": "command",
          "command": "/Users/hongyis/.local/bin/advise hook stop --harness agy",
          "timeout": 90
        }
      ]
    }
  }
  ```

## Architecture and Specification

- [DESIGN.md](DESIGN.md) — Principles, invariants, boundary findings, and lifecycle model.
- [SPEC.md](SPEC.md) — Config schema, routing rules, bundle layout, runner flags, and hook I/O matrix.
