<h1 align="center">summon</h1>

<h3 align="center">Claude's advisor, for every agent</h3>

<p align="center">
  <img src="assets/summon-banner.png" alt="A coding-agent operator pulls the rope of an overhead brass bell beside a drafting table to summon two advisor sprites from other models" width="760">
</p>

Any coding agent (`claude`, `codex`, `agy`) calls another model for a read-only review or a single-writer handoff on your existing CLI subscriptions. You never run `summon` by hand: type `/summon` or `$summon`, or approve your agent's 0-token proposal.

```text
You:   /summon Run critic on DESIGN.md before I implement the claim lock
Agent: (calls two providers in parallel, read-only)

PANEL VERDICT: ADJUST (agreement: SPLIT — codex-astra=ADJUST, carbon=PROCEED)
=== [1/2] codex-astra (codex:gpt-6.2-astra · 14210 ms · verdict=ADJUST) ===
FINDINGS:
- [DESIGN.md:54] Timeout exit path leaves stale lock if parent receives SIGKILL.
NEXT: Replace lock file with atomic O_CREAT|O_EXCL claim file per turn.
```

## Quickstart

Paste into your agent:

```text
Install summon from https://github.com/wilbeibi/summon, symlink skills/summon into my skills directory, create ~/.config/summon/config.toml from config.example.toml for my installed CLIs, and run summon doctor.
```

<details>
<summary>Manual install & skill paths</summary>

```bash
uv tool install . # or: pip install -e .
mkdir -p ~/.config/summon && cp config.example.toml ~/.config/summon/config.toml
summon doctor
```

| Agent | Skill path | Trigger |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/summon` | `/summon ...` |
| Antigravity | `~/.gemini/config/skills/summon` | `/summon ...` |
| Codex | `~/.agents/skills/summon` | `$summon ...` |

</details>

## Common Usage

| Role | Example | Result |
| --- | --- | --- |
| `oracle` | `/summon Check DESIGN.md for failure modes` | One reasoning model challenges your plan or debugging loop. |
| `critic` | `/summon Run critic on DESIGN.md` | Two providers review in parallel and cite `path:line`. |
| `prose` | `/summon Polish README.md` | Tightens structure and wording. |
| `summon run` | `/summon Use codex to fix e2e/login.spec.ts` | Hands one GUI or code task to a single blocking CLI. |

## Preset Config

High-ROI knobs from [config.example.toml](config.example.toml) (`~/.config/summon/config.toml` overrides defaults):

```toml
[approval]
mode = "propose"                  # agent calls cost 0 tokens until you confirm

[budget]
max_calls_per_hour = 12           # rolling cap; 5h advisor caps fall back automatically

[advisors.fable]
runner = "claude"
model = "fable"
skip_callers = []                 # let Claude (e.g. Opus) summon Fable
skip_models = ["*fable*"]         # never self-advise
max_calls_per_5h = 10

[[routes]]
name = "critic"
advisors = ["codex-astra", "carbon"]
fanout = 2                        # parallel two-provider panel
```

## Limitations

- **Single writer:** Reviews are read-only; `summon run` blocks on one executor (no parallel editing).
- **Subscriptions only:** Wraps local CLIs, strips `ANTHROPIC_API_KEY`, caps 1h/5h calls (no API proxy).
- **POSIX only:** macOS & Linux; Python 3.11+ stdlib, no daemon, no native Windows.
- **Auto-checker on roadmap (unverified):** The turn-end stop hook (`stop_gate`) is off by default and not yet verified in daily use; automatic escalation gating is deferred until enough rated logs exist ([#2](https://github.com/wilbeibi/summon/issues/2)).

## Details

[SKILL.md](skills/summon/SKILL.md) · [DESIGN.md](DESIGN.md) · [SPEC.md](SPEC.md) · [MIT](LICENSE)
