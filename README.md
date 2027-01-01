<h1 align="center">summon</h1>

<h3 align="center">Claude's advisor, for every agent</h3>

<p align="center">
  <img src="assets/summon-banner.png" alt="A coding-agent operator pulls the rope of an overhead brass bell beside a drafting table to summon two advisor sprites from other models" width="760">
</p>

Any coding agent (`claude`, `codex`, `agy`) asks another model family for a read-only review on your existing CLI subscriptions. You decide when: type `/summon` or `$summon`, or say yes when your agent suggests a review. The skill tells agents to ask first.

```text
You:   /summon Run critic on DESIGN.md before I implement the claim lock
Agent: (calls two providers in parallel, read-only)

PANEL (2/2 ok — codex-astra=ADJUST, neon=PROCEED)

=== [1/2] codex-astra (codex:gpt-6.3-astra · 14210 ms · verdict=ADJUST) ===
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
| `review` | `/summon Review my diff before commit` | Single cross-family advisor checks a diff for regressions. |
| `critic` | `/summon Run critic on DESIGN.md` | Two distinct providers review in parallel and cite `path:line`. |
| `prose` | `/summon Polish README.md` | Tightens structure and wording. |
| `computer-use` | `/summon Check AppleScript focus races` | Checks GUI/browser focus races, scaling, and selectors. |

Run `summon routes` (or see `config.example.toml`) for the full advisor roster and fallback chains.

## What the Advisor Sees

Each review includes your question and the optional `--plan` file. When Antigravity can read the repository, it also receives the starting Git commit ID. It never reads your session transcript or sends `git status`.

Repository advisors can still read files in the workspace (`--cwd`, default: the current directory) unless you pass `--plan` or `--no-tools`. Claude and Antigravity advisors cannot run commands, so pass committed changes as a file:

```bash
git diff origin/main...HEAD > /tmp/change.diff
summon review --plan /tmp/change.diff --with-tools "Which callers does this change break?"
```

`summon` sends the whole file or nothing. When the prompt is over 800,000 bytes (120,000 for Antigravity advisors), it stops before calling anyone and asks you to split the file. `--dry-run` prints the resolved route, contract, and exact bundle without calling an advisor.

For a slow panel, use `summon review --stream --topic critic "Check the rollback path"`. Each answer appears and goes into the local log as soon as it finishes. After two minutes without a result, stderr lists the advisors still running. Use `--timeout 900` to allow up to 15 minutes per advisor. The reminder never restarts a review.

## Audit Trail & Ratings

summon keeps an append-only ledger so you can see where reviews helped and where one was missing:

- Each consultation row stores the question, one advisor's answer, and the checked-out `head_sha` when available.
- `summon log --errors` shows failed and timed-out calls with their recorded error messages.
- `summon log --stats` shows counts, median successful duration, and `useful`/`noise` rates by advisor (with `(route, model, effort)` breakdown).
- `summon rate <advice_id> useful|noise` marks whether advice changed what was done.
- `summon miss "<what happened>"` records a review that should have happened.
- `summon log --failures` lists noise-rated advice and recorded misses.

## Preset Config

High-ROI knobs from [config.example.toml](config.example.toml) (a `~/.config/summon/config.toml` replaces the built-in defaults; it is not merged with them):

```toml
[advisors.opus]
runner = "claude"
model = "opus"
effort = "high"
skip_callers = []                 # let Sonnet/Fable callers still summon Opus
skip_models = ["*opus*"]          # never self-advise when --model-hint matches

[[routes]]
name = "critic"
advisors = ["codex-astra", "neon", "opus"]
fanout = 2                        # parallel two-provider panel (distinct runners)
```

To use Grok with a grok.com subscription, add an advisor with `runner = "grok"`, run `grok login`, and check it with `summon doctor`. The advisor starts in an empty workspace and uses the question and any attached plan. An X route named `x` enables X search for that advisor. For a direct call, use `summon review --to grok --with-tools "Find relevant public X posts"` when the advisor ID is `grok`. A plan attachment requires explicit `--with-tools`, and `--no-tools` always takes priority.

## Limitations

- **Read-only:** Advisors run under each CLI's read-only flags. summon does not hand off edits; use your agent's own subagents for that.
- **You trigger it:** No automatic escalation and no lifecycle hooks.
- **Subscriptions only:** Wraps local CLIs and strips `ANTHROPIC_API_KEY` (no API proxy, no call caps).
- **POSIX only:** macOS & Linux; Python 3.11+ stdlib, no daemon, no native Windows.

## Details

[SKILL.md](skills/summon/SKILL.md) · [DESIGN.md](DESIGN.md) · [SPEC.md](SPEC.md) · [MIT](LICENSE)
