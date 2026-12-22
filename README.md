<h1 align="center">summon</h1>

<h3 align="center">Claude's advisor, for every agent</h3>

<p align="center">
  <img src="assets/summon-banner.png" alt="A coding-agent operator pulls the rope of an overhead brass bell beside a drafting table to summon two advisor sprites from other models" width="760">
</p>

Any coding agent (`claude`, `codex`, `agy`) asks another model family for a read-only review on your existing CLI subscriptions. You decide when: type `/summon` or `$summon`, or say yes when your agent suggests a review. The skill tells agents to ask first.

```text
You:   /summon Run critic on DESIGN.md before I implement the claim lock
Agent: (calls two providers in parallel, read-only)

PANEL VERDICT: ADJUST (agreement: SPLIT — codex-astra=ADJUST, carbon=PROCEED)
=== [1/2] codex-astra (codex:gpt-6.2-astra · 14210 ms · verdict=ADJUST) ===
VERDICT: ADJUST. The claim lock can outlive its owner.
FINDINGS:
- [blocks] [DESIGN.md:54] The lock file stays behind when SIGKILL hits the parent before the timeout exit path runs.
NOT_CHECKED: none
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

## What the Advisor Sees

By default (`--context fresh`), `summon` sends your question, `--reconcile` evidence, and the `--plan` file. It does not send your session or Git status. Add `--context summary` to include a bounded summary of both, for example to review the current turn.

The advisor can still read files in the workspace (`--cwd`, default: the current directory) unless you pass `--plan` or `--no-tools`. Claude and Antigravity advisors cannot run commands, so pass committed changes as a file:

```bash
git diff origin/main...HEAD > /tmp/change.diff
summon review --plan /tmp/change.diff --with-tools "Which callers does this change break?"
```

Files over 24,000 characters are cut, and `summon` prints a warning. `--dry-run` prints exactly what would be sent.

## Collecting Failures

summon keeps an append-only ledger so you can see where reviews did not help and where one was missing:

- Each consultation row stores the question and every advisor's answer.
- `summon rate <advice_id> useful|noise` marks whether advice changed what was done.
- `summon miss "<what happened>"` records a review that should have happened.
- `summon hook stop`, if registered as a Stop hook, flags turns that edited files without verification or ended on failures. It never blocks and never calls an advisor.
- `summon log --failures` lists noise-rated advice, recorded misses, and sessions with flagged turns but no consultation.

## Preset Config

High-ROI knobs from [config.example.toml](config.example.toml) (`~/.config/summon/config.toml` overrides defaults):

```toml
[advisors.fable]
runner = "claude"
model = "fable"
skip_callers = []                 # let Claude (e.g. Opus) summon Fable
skip_models = ["*fable*"]         # never self-advise

[[routes]]
name = "critic"
advisors = ["codex-astra", "carbon"]
fanout = 2                        # parallel two-provider panel
```

## Limitations

- **Read-only:** Advisors run under each CLI's read-only flags. summon does not hand off edits; use your agent's own subagents for that.
- **You trigger it:** No automatic escalation. The Stop hook only records candidates for `summon log --failures`.
- **Subscriptions only:** Wraps local CLIs and strips `ANTHROPIC_API_KEY` (no API proxy, no call caps).
- **POSIX only:** macOS & Linux; Python 3.11+ stdlib, no daemon, no native Windows.

## Details

[SKILL.md](skills/summon/SKILL.md) · [DESIGN.md](DESIGN.md) · [SPEC.md](SPEC.md) · [MIT](LICENSE)
