"""Contract and boundary tests for summon."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from summon.adapters import detect_caller_from_env, get_adapter  # noqa: E402
from summon.bundle import collect_git_summary, parse_catchup_markdown  # noqa: E402
from summon.config import DEFAULT_CONFIG_TOML, ConfigError, load_config, parse_config  # noqa: E402
from summon.engine import run_advisor  # noqa: E402
from summon.hook import flag_turn, handle_stop_hook  # noqa: E402
from summon.ledger import Ledger  # noqa: E402
from summon.router import RoutingContext, RoutingError, resolve_route  # noqa: E402

BIN_SUMMON = str(ROOT / "bin" / "summon")

ALIAS_AND_CROSS_MODEL_TOML = """\
version = 1

[defaults]
advisors = ["opus", "codex", "gemini"]

[advisors.opus]
runner = "claude"
model = "opus"
skip_callers = []
skip_models = ["*opus*"]

[advisors.codex]
runner = "codex"
model = "gpt-5.4"
skip_callers = ["codex"]

[advisors.gemini]
runner = "agy"
model = "gemini-2.5-pro"
skip_callers = []
skip_models = ["*gemini-2.5-pro*"]

[advisors.gemini_alias]
runner = "agy"
model = "gemini-2.5-pro"
skip_callers = []
skip_models = ["*gemini-2.5-pro*"]

[[routes]]
name = "plan"
advisors = ["opus", "gemini", "codex"]
fanout = 2
"""


class RoutingContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "tests" / "fixtures" / "routes.toml")

    def test_topic_routing_self_exclusion_and_fanout_table(self) -> None:
        # Oracle: SPEC.md Section 3 against tests/fixtures/routes.toml (plan fanout=2, cross-family self-exclusion,
        # aliases resolve to their route, no topic falls back to defaults with fanout 1).
        cases = [
            (
                "agy_caller_on_plan_gets_opus_and_codex_panel",
                RoutingContext(caller="agy", explicit_topic="plan"),
                "plan",
                ("opus", "codex"),
            ),
            (
                "claude_caller_on_plan_skips_opus_to_codex_and_gemini",
                RoutingContext(caller="claude", explicit_topic="plan"),
                "plan",
                ("codex", "gemini"),
            ),
            (
                "codex_caller_on_plan_skips_codex_to_opus_and_gemini",
                RoutingContext(caller="codex", explicit_topic="plan"),
                "plan",
                ("opus", "gemini"),
            ),
            (
                "alias_rfc_resolves_to_plan",
                RoutingContext(caller="codex", explicit_topic="RFC"),
                "plan",
                ("opus", "gemini"),
            ),
            (
                "infra_skips_opus_for_claude_caller",
                RoutingContext(caller="claude", explicit_topic="infra"),
                "infra",
                ("codex",),
            ),
            (
                "prose_from_agy_skips_gemini_to_opus",
                RoutingContext(caller="agy", explicit_topic="prose"),
                "prose",
                ("opus",),
            ),
            (
                "no_topic_uses_first_default_advisor",
                RoutingContext(caller="codex"),
                "default",
                ("opus",),
            ),
            (
                "no_topic_skips_own_family_in_defaults",
                RoutingContext(caller="claude"),
                "default",
                ("codex",),
            ),
        ]
        for name, ctx, want_route, want_advisors in cases:
            with self.subTest(case=name):
                got = resolve_route(self.cfg, ctx)
                self.assertEqual(
                    (got.route_name, got.advisor_ids),
                    (want_route, want_advisors),
                    f"case={name}: input={ctx}, got=({got.route_name}, {got.advisor_ids}, by={got.matched_by})",
                )

    def test_same_cli_cross_model_exclusion_and_alias_deduplication(self) -> None:
        # Oracle: SPEC.md Section 3 (skip_callers=[] filters only by skip_models; duplicate (runner, model) aliases deduplicate).
        cfg = parse_config(ALIAS_AND_CROSS_MODEL_TOML)
        same_cli_other_model = resolve_route(
            cfg,
            RoutingContext(caller="claude", caller_model="claude-sonnet-4", explicit_topic="plan"),
        )
        self.assertEqual(same_cli_other_model.advisor_ids, ("opus", "gemini"))

        same_model = resolve_route(
            cfg,
            RoutingContext(caller="claude", caller_model="claude-opus-4", explicit_topic="plan"),
        )
        self.assertEqual(same_model.advisor_ids, ("gemini", "codex"))

        dedup = resolve_route(cfg, RoutingContext(caller="codex", explicit_to=("gemini", "gemini_alias", "opus")))
        self.assertEqual((dedup.route_name, dedup.advisor_ids), ("explicit", ("gemini", "opus")))

    def test_unknown_topic_or_advisor_raises_with_suggestion(self) -> None:
        with self.assertRaisesRegex(RoutingError, "Did you mean 'infra'"):
            resolve_route(self.cfg, RoutingContext(explicit_topic="infr"))
        with self.assertRaisesRegex(RoutingError, "Did you mean 'opus'"):
            resolve_route(self.cfg, RoutingContext(explicit_to="opu"))
        with self.assertRaises(ConfigError):
            parse_config('[defaults]\nadvisors = ["missing"]\n[advisors.opus]\nrunner="claude"\nmodel="opus"\n')


class RunnerCostAndIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "tests" / "fixtures" / "routes.toml")

    def test_runner_cli_invariants_auth_nested_advisor_off_and_no_tools_mode(self) -> None:
        # Oracle: DESIGN.md Invariants 1-3 & Cost Discipline (strip ANTHROPIC_API_KEY, disable nested /advisor, --no-tools).
        old_key = os.environ.get("ANTHROPIC_API_KEY")
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-should-be-stripped"
        try:
            c_argv, _, c_env = get_adapter("claude").build_command(
                self.cfg.advisors["opus"], "SYS", "BUNDLE", "/tmp", 60, access="no_tools"
            )
            self.assertNotIn("ANTHROPIC_API_KEY", c_env)
            self.assertEqual(c_env.get("CLAUDE_CODE_DISABLE_ADVISOR_TOOL"), "1")
            self.assertEqual(c_env.get("ADVISE_DEPTH"), "1")
            tools_idx = c_argv.index("--tools")
            self.assertEqual(c_argv[tools_idx + 1], "", "no_tools must pass empty --tools '' to avoid repo-crawl cost")

            a_argv, _, a_env = get_adapter("agy").build_command(
                self.cfg.advisors["gemini"], "SYS", "BUNDLE", "/tmp", 60, access="no_tools"
            )
            self.assertNotIn("--mode", a_argv)
            p_idx = a_argv.index("-p")
            self.assertEqual(p_idx, len(a_argv) - 2)
            settings_idx = a_argv.index("--settings")
            denied = json.loads(a_argv[settings_idx + 1])["permissions"]["deny"]
            # Rule syntax verified against agy 1.5.23: bare names ("write_file", "run_command") match nothing.
            self.assertEqual(set(denied), {"command(*)", "write_file(/)", "read_file(/)"})

            # DESIGN.md Invariant 2: no adapter accepts a write mode, so no caller can start a writing advisor.
            for runner, advisor in (("claude", "opus"), ("codex", "codex"), ("agy", "gemini")):
                for mode in ("workspace", "full"):
                    with self.subTest(runner=runner, mode=mode), self.assertRaises(ValueError):
                        get_adapter(runner).build_command(self.cfg.advisors[advisor], "SYS", "B", "/tmp", 60, access=mode)
        finally:
            if old_key is None:
                os.environ.pop("ANTHROPIC_API_KEY", None)
            else:
                os.environ["ANTHROPIC_API_KEY"] = old_key

    def test_codex_advisor_runs_read_only_and_returns_its_output_file(self) -> None:
        # Oracle: DESIGN.md Section 5, item 2 (codex exec -s read-only ... -o <outfile> -, prompt on stdin; the answer is the outfile).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            argv_log = tmp_path / "argv.json"
            fake_codex = tmp_path / "codex"
            fake_codex.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"open({str(argv_log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}))\n"
                "print('progress chatter on stdout')\n"
                "open(sys.argv[sys.argv.index('-o') + 1], 'w').write('VERDICT: RETHINK. The lock leaks.\\nFINDINGS: none')\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{tmp}:{old_path}"
            try:
                res = run_advisor(self.cfg.advisors["codex"], "SYS", "BUNDLE", tmp, timeout_s=10)
            finally:
                os.environ["PATH"] = old_path

            self.assertEqual((res.status, res.verdict), ("ok", "RETHINK"), res.error_message)
            self.assertEqual(res.raw_output, "VERDICT: RETHINK. The lock leaks.\nFINDINGS: none")
            seen = json.loads(argv_log.read_text())
            self.assertEqual(seen["argv"][seen["argv"].index("-s") + 1], "read-only")
            # DESIGN.md Invariant 2 and Section 5, item 2: MCP servers, plugins, connectors, and allow rules bypass the sandbox.
            self.assertIn("--ignore-user-config", seen["argv"])
            self.assertIn("--ignore-rules", seen["argv"])
            disabled = {seen["argv"][i + 1] for i, arg in enumerate(seen["argv"]) if arg == "--disable"}
            self.assertEqual(disabled, {"plugins", "apps"})
            self.assertEqual(seen["stdin"], "SYS\n\nBUNDLE")

    def test_timeout_kills_entire_process_group_leaving_no_orphan(self) -> None:
        # Oracle: DESIGN.md Invariant 5 (no orphan subprocesses when advisor exceeds deadline).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pid_file = tmp_path / "grandchild.pid"
            fake_claude = tmp_path / "claude"
            fake_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import subprocess, time\n"
                "p = subprocess.Popen(['sleep', '30'])\n"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            fake_claude.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{tmp}:{old_path}"
            try:
                res = run_advisor(self.cfg.advisors["opus"], "SYS", "BUNDLE", tmp, timeout_s=1)
            finally:
                os.environ["PATH"] = old_path

            self.assertEqual(res.status, "timeout")
            self.assertEqual(res.exit_code, 124)
            grandchild_pid = int(pid_file.read_text().strip())
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(grandchild_pid, 0)

class ParallelPanelTests(unittest.TestCase):
    def test_parallel_panel_runs_concurrently_and_logs_question_and_advice(self) -> None:
        # Oracle: SPEC.md Section 5.3 (fanout-2 route runs both advisors concurrently, SPLIT lattice, one panel id)
        # and Section 4 (each consult row keeps the question and the advisor's own text).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state"
            cfg_dir = tmp_path / "cfg"
            cfg_dir.mkdir()
            shutil.copy(ROOT / "tests" / "fixtures" / "routes.toml", cfg_dir / "config.toml")
            plan_file = tmp_path / "PLAN.md"
            plan_file.write_text("# Stage 2 Plan\nSwap encoder into frozen backbone.\n", encoding="utf-8")

            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            opus_text = "VERDICT: RETHINK\nFINDINGS:\n- [PLAN.md:2] Missing frozen-probe baseline\nNEXT: Add probe\nIGNORE_IF: none"
            gemini_text = "VERDICT: PROCEED\nFINDINGS:\n- [PLAN.md:1] Clean ablation\nNEXT: none\nIGNORE_IF: none"

            # Two-party barrier: each fake CLI touches its own ready file and requires the peer's ready file
            # to appear within 1.5s. Serial execution fails deterministically; parallel succeeds in ~50ms.
            claude_ready = tmp_path / "claude.ready"
            agy_ready = tmp_path / "agy.ready"
            for name, mine, peer, text in (
                ("claude", claude_ready, agy_ready, opus_text),
                ("agy", agy_ready, claude_ready, gemini_text),
            ):
                (fake_bin / name).write_text(
                    "#!/usr/bin/env python3\n"
                    "import pathlib, sys, time\n"
                    f"pathlib.Path({str(mine)!r}).write_text('1')\n"
                    "deadline = time.monotonic() + 1.5\n"
                    f"while not pathlib.Path({str(peer)!r}).exists():\n"
                    "    if time.monotonic() > deadline:\n"
                    "        sys.exit('serial execution detected')\n"
                    "    time.sleep(0.02)\n"
                    f"print({text!r})\n",
                    encoding="utf-8",
                )
                (fake_bin / name).chmod(0o755)

            env = dict(os.environ)
            env.pop("ADVISE_DEPTH", None)
            env["SUMMON_STATE_DIR"] = str(state_path)
            env["SUMMON_CONFIG_DIR"] = str(cfg_dir)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"

            run = subprocess.run(
                [BIN_SUMMON, "--json", "review", "--caller", "codex", "--topic", "plan", "--plan", str(plan_file), "Check plan"],
                capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            data = json.loads(run.stdout)
            self.assertEqual((data["agreement"], data["verdict"]), ("SPLIT", "RETHINK"))
            self.assertIn("PANEL VERDICT: RETHINK (agreement: SPLIT — opus=RETHINK, gemini=PROCEED)", data["output"])

            events = [json.loads(line) for line in (state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([e["kind"] for e in events], ["consult", "consult"], "a review writes only its consult rows")
            self.assertEqual(events[0]["panel_id"], events[1]["panel_id"])
            by_advisor = {e["advisor"]: e for e in events}
            self.assertEqual(by_advisor["opus"]["output"], opus_text)
            self.assertEqual(by_advisor["gemini"]["output"], gemini_text)
            self.assertEqual({e["question"] for e in events}, {"Check plan"})

    def test_an_answer_without_a_verdict_line_is_never_given_one(self) -> None:
        # Oracle: SPEC.md Section 5.3 (no VERDICT line -> verdict null, PARTIAL in a panel, text still printed).
        quota = "Error: RESOURCE_EXHAUSTED: quota exhausted"
        proceed = "VERDICT: PROCEED. Nothing blocks."
        cases = [
            # (targets, claude prints, agy prints, agreement, verdict, stderr/output label)
            ("opus", quota, "", "SINGLE", None, "verdict=none"),
            ("opus,gemini", quota, proceed, "PARTIAL", "PROCEED", "opus=none, gemini=PROCEED"),
            ("opus,gemini", quota, quota, "PARTIAL", None, "PANEL VERDICT: none"),
        ]
        for targets, claude_text, agy_text, want_agreement, want_verdict, want_label in cases:
            with self.subTest(targets=targets, agy=agy_text), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                for name, text in (("claude", claude_text), ("agy", agy_text)):
                    (tmp_path / name).write_text(f"#!/bin/sh\necho '{text}'\n", encoding="utf-8")
                    (tmp_path / name).chmod(0o755)
                env = {
                    "HOME": tmp,
                    "PATH": f"{tmp}:/usr/bin:/bin",
                    "SUMMON_STATE_DIR": str(tmp_path / "state"),
                }
                argv = [sys.executable, BIN_SUMMON, "--config", str(ROOT / "tests" / "fixtures" / "routes.toml")]
                run = subprocess.run(
                    [*argv, "review", "--to", targets, "check"], capture_output=True, text=True, env=env, cwd=tmp
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn(want_label, run.stderr + run.stdout)
                self.assertIn(quota, run.stdout)
                rows = [json.loads(line) for line in (tmp_path / "state" / "events.jsonl").read_text().splitlines()]
                self.assertEqual({r["panel_agreement"] for r in rows}, {want_agreement})
                self.assertEqual((rows[0]["advisor"], rows[0]["status"], rows[0]["verdict"]), ("opus", "ok", None))
                as_json = subprocess.run(
                    [*argv, "--json", "review", "--to", targets, "check"], capture_output=True, text=True, env=env, cwd=tmp
                )
                self.assertEqual(json.loads(as_json.stdout)["verdict"], want_verdict)

    def test_consult_row_names_the_commit_checked_out_when_the_review_started(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo, plain, fake_bin = tmp_path / "repo", tmp_path / "plain", tmp_path / "bin"
            for d in (repo, plain, fake_bin):
                d.mkdir()
            git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "reviewed"], check=True)
            reviewed = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
            # The advisor's checkout moves mid-review; the row must keep the commit it started from.
            (fake_bin / "claude").write_text(
                f"#!/bin/sh\n{shlex.join(git)} commit -q --allow-empty -m later\necho 'VERDICT: PROCEED'\n",
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)
            env = {
                "HOME": str(tmp_path),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "SUMMON_CONFIG_DIR": str(tmp_path / "empty_cfg"),
                "SUMMON_STATE_DIR": str(tmp_path / "state"),
            }
            for cwd in (repo, plain):
                proc = subprocess.run(
                    [sys.executable, BIN_SUMMON, "review", "--caller", "codex", "--to", "fable", "--cwd", str(cwd), "Check it"],
                    capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
            rows = [json.loads(ln) for ln in (tmp_path / "state" / "events.jsonl").read_text().splitlines()]
            self.assertEqual([r["status"] for r in rows], ["ok", "ok"])
            self.assertEqual(rows[0]["head_sha"], reviewed)
            self.assertNotIn("head_sha", rows[1])


class ContextPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        # A Codex caller whose session (read through a fake catchup) names its model and holds a sentinel.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        for name, body in (
            ("catchup", "printf -- '---\\nmodel: gpt-5.4\\n---\\n\\n## 1. user | now\\n\\nSESSION_SENTINEL\\n'"),
            ("claude", "echo 'VERDICT: PROCEED'"),
        ):
            (fake_bin / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            (fake_bin / name).chmod(0o755)
        (self.root / "config.toml").write_text(
            '[defaults]\nadvisors = ["same", "other"]\n'
            '[advisors.same]\nrunner = "codex"\nmodel = "gpt-5.4"\nskip_callers = []\nskip_models = ["gpt-5.4*"]\n'
            '[advisors.other]\nrunner = "claude"\nmodel = "opus"\nskip_callers = []\n', encoding="utf-8",
        )
        self.env = {
            "HOME": str(self.root),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "SUMMON_CONFIG_DIR": str(self.root),
            "SUMMON_STATE_DIR": str(self.root / "state"),
            "CODEX_THREAD_ID": "thread-1",
        }

    def _review(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, BIN_SUMMON, "--json", "review", "--cwd", str(ROOT), *args],
            capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL,
        )

    def test_session_and_git_state_are_sent_only_with_context_summary(self) -> None:
        plan = self.root / "PLAN.md"
        plan.write_text("PLAN_TEXT", encoding="utf-8")
        for flags, sends_session in (([], False), (["--context", "summary"], True)):
            for plan_flags in ([], ["--plan", str(plan)]):
                with self.subTest(flags=flags, plan=bool(plan_flags)):
                    run = self._review("--dry-run", *flags, *plan_flags, "MY_QUESTION")
                    self.assertEqual(run.returncode, 0, run.stderr)
                    data = json.loads(run.stdout)
                    self.assertIn("MY_QUESTION", data["bundle"])
                    self.assertEqual("PLAN_TEXT" in data["bundle"], bool(plan_flags))
                    self.assertEqual("SESSION_SENTINEL" in data["bundle"], sends_session)
                    self.assertEqual("<git_workspace>" in data["bundle"], sends_session and not plan_flags)
                    self.assertEqual(data["context"], "summary" if sends_session else "fresh")
                    self.assertEqual(data["advisors"], ["other"], "the caller's own model must stay excluded")

    def test_fresh_review_still_counts_as_a_consultation_of_its_session(self) -> None:
        run = self._review("Check it")
        self.assertEqual(run.returncode, 0, run.stderr)
        row = json.loads((self.root / "state" / "events.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((row["session_id"], row["caller_model"]), ("thread-1", "gpt-5.4"))

    def test_fresh_refuses_requests_that_need_the_session(self) -> None:
        for args in ([], ["--session", "s", "q"], ["--tool", "edit", "q"], ["--path", "a.py", "q"]):
            with self.subTest(args=args):
                run = self._review("--dry-run", *args)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn("--context summary", run.stderr)
                self.assertEqual(self._review("--dry-run", "--context", "summary", *args).returncode, 0)

    def test_a_plan_cut_at_the_cap_is_reported(self) -> None:
        plan = self.root / "change.diff"
        for size, warned in ((24_000, False), (24_001, True)):
            with self.subTest(size=size):
                plan.write_text("x" * size, encoding="utf-8")
                run = self._review("--dry-run", "--plan", str(plan), "Check it")
                self.assertEqual("first 24000" in run.stderr, warned, run.stderr)
                self.assertEqual("[plan truncated]" in run.stdout, warned)


class TurnLedgerAndDirtyRepoBoundaryTests(unittest.TestCase):
    def test_catchup_parser_scopes_edits_to_latest_turn_and_parses_apply_patch(self) -> None:
        sample_md = """\
---
agent: codex
session: 11111111-2222-3333-4444-555555555555
model: gpt-5.4
---

## 1. user | 2026-11-30 18:00 -08:00

Edit old_turn.py

## 2. call: write_file | 2026-11-30 18:01 -08:00

```text
{"Path": "old_turn.py"}
```

## 3. user | 2026-11-30 19:00 -08:00

Patch router.py and run tests

## 4. call: apply_patch | 2026-11-30 19:01 -08:00

```text
*** Begin Patch
*** Update File: summon/router.py
@@
*** Add File: summon/new_helper.py
*** End Patch
```

## 5. failure: exec_command | 2026-11-30 19:02 -08:00

```text
{"cmd": "pytest -q"}
```
AssertionError: boom
"""
        facts = parse_catchup_markdown(sample_md)
        self.assertEqual(facts.caller_model, "gpt-5.4")
        self.assertEqual(facts.turn_edited_files, ["summon/router.py", "summon/new_helper.py"])
        self.assertNotIn("old_turn.py", facts.turn_edited_files)
        self.assertEqual(facts.tail_consecutive_failures, 1)

    def test_dirty_git_repo_on_readonly_turn_does_not_trigger_stop_and_marks_preexisting(self) -> None:
        cfg = load_config(ROOT / "tests" / "fixtures" / "routes.toml")
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=tmp, check=True)
            dirty_file = Path(tmp) / "unrelated.txt"
            dirty_file.write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "unrelated.txt"], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp, check=True)
            dirty_file.write_text("v2-preexisting-dirty\n", encoding="utf-8")

            readonly_md = """\
---
agent: claude
session: s1
---

## 1. user | 2026-11-30 19:00 -08:00

Read unrelated.txt only

## 2. call: Read | 2026-11-30 19:01 -08:00

```text
{"file_path": "unrelated.txt"}
```
"""
            facts = parse_catchup_markdown(readonly_md)
            triggered, reason = flag_turn(facts, cfg.stop_hook)
            self.assertFalse(triggered, f"read-only turn in dirty repo must not be flagged: {reason}")
            git_sum = collect_git_summary(tmp, facts.turn_edited_files)
            self.assertIn("[pre-existing dirty, NOT edited this turn]", git_sum)

    def test_claude_session_discovery_via_parent_pid_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            ppid = os.getppid()
            (sdir / f"{ppid}.json").write_text(
                json.dumps({"pid": ppid, "sessionId": "claude-uuid-from-ppid"}),
                encoding="utf-8",
            )
            saved_agy = os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            saved_codex = os.environ.pop("CODEX_THREAD_ID", None)
            try:
                ident = detect_caller_from_env(cwd_override=tmp, claude_sessions_dir=sdir)
                self.assertEqual((ident.caller, ident.session_id), ("claude", "claude-uuid-from-ppid"))
            finally:
                if saved_agy is not None:
                    os.environ["ANTIGRAVITY_CONVERSATION_ID"] = saved_agy
                if saved_codex is not None:
                    os.environ["CODEX_THREAD_ID"] = saved_codex


class StopHookAndCliBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "tests" / "fixtures" / "routes.toml")

    def _write_unverified_edit_transcript(self, folder: Path) -> Path:
        tp = folder / "transcript.jsonl"
        rows = [
            {"role": "user", "content": "Update daemon state file"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "name": "Write", "input": {"file_path": str(folder / "daemon.py")}},
                    {"type": "text", "text": "Done updating daemon.py."},
                ],
            },
        ]
        tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return tp

    def test_stop_hook_records_one_row_per_turn_and_never_blocks(self) -> None:
        # Oracle: DESIGN.md Section 4 (the Stop hook only records: one kind="gate" row per finished turn,
        # `triggered` set by the stop_hook thresholds, every harness allowed to stop, no advisor started).
        readonly_rows = [
            {"role": "user", "content": "Explain the ledger"},
            {"role": "assistant", "content": [{"type": "text", "text": "It appends JSONL."}]},
        ]
        cases = [
            # (name, harness, transcript rows or None for an unverified edit, ADVISE_DEPTH, want rows, want triggered, want stdout)
            ("codex readonly", "codex", readonly_rows, "", 1, False, ""),
            ("codex unverified edit", "codex", None, "", 1, True, ""),
            ("agy unverified edit", "agy", None, "", 1, True, '{"decision": "allow"}'),
            ("nested advisor turn", "codex", None, "1", 0, None, ""),
        ]
        for name, harness, rows, depth, want_rows, want_triggered, want_out in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state = tmp_path / "state"
                if rows is None:
                    tp = self._write_unverified_edit_transcript(tmp_path)
                else:
                    tp = tmp_path / "transcript.jsonl"
                    tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                fake_bin = tmp_path / "bin"
                fake_bin.mkdir()
                calls_log = tmp_path / "calls.log"
                for runner in ("claude", "codex", "agy"):
                    (fake_bin / runner).write_text(f"#!/bin/sh\necho x >> {str(calls_log)!r}\n", encoding="utf-8")
                    (fake_bin / runner).chmod(0o755)
                if harness == "codex":
                    hook_in = {"session_id": f"sess-{name}", "turn_id": "turn-1", "transcript_path": str(tp), "cwd": tmp,
                               "stop_hook_active": False, "last_assistant_message": "Done."}
                else:
                    hook_in = {"conversationId": f"sess-{name}", "transcriptPath": str(tp), "cwd": tmp,
                               "lastUserInput": "Update daemon", "terminationReason": "NO_TOOL_CALL", "continuationActive": False}
                old_path = os.environ.get("PATH", "")
                saved_depth = os.environ.pop("ADVISE_DEPTH", None)
                os.environ["PATH"] = f"{fake_bin}:{old_path}"
                if depth:
                    os.environ["ADVISE_DEPTH"] = depth
                try:
                    out, code = handle_stop_hook(json.dumps(hook_in), self.cfg, harness_override=harness, sdir=state, catchup_bin="/nonexistent")
                finally:
                    os.environ["PATH"] = old_path
                    os.environ.pop("ADVISE_DEPTH", None)
                    if saved_depth is not None:
                        os.environ["ADVISE_DEPTH"] = saved_depth

                self.assertEqual((out, code), (want_out, 0), f"{name}: hook output")
                self.assertFalse(calls_log.exists(), f"{name}: the hook must never start an advisor")
                gates = [r for r in Ledger(state).read_events(limit=0) if r.get("kind") == "gate"]
                self.assertEqual(len(gates), want_rows, f"{name}: gate rows {gates}")
                if want_rows:
                    self.assertEqual((gates[0]["triggered"], gates[0]["session_id"]), (want_triggered, f"sess-{name}"), name)

                    env = dict(os.environ, SUMMON_STATE_DIR=str(state), SUMMON_CONFIG_DIR=tmp)
                    env.pop("ADVISE_DEPTH", None)
                    default_log = json.loads(subprocess.run(
                        [BIN_SUMMON, "--json", "log"], capture_output=True, text=True, env=env, check=True,
                    ).stdout)
                    gated_log = json.loads(subprocess.run(
                        [BIN_SUMMON, "--json", "log", "--gates"], capture_output=True, text=True, env=env, check=True,
                    ).stdout)
                    self.assertNotIn("gate", [r.get("kind") for r in default_log], "summon log hides gate rows by default")
                    self.assertIn("gate", [r.get("kind") for r in gated_log])

    def test_cli_order_independence_recursion_guard_and_ambient_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["SUMMON_STATE_DIR"] = tmp
            env["SUMMON_CONFIG_DIR"] = tmp
            env.pop("ADVISE_DEPTH", None)
            shutil.copy(ROOT / "tests" / "fixtures" / "routes.toml", Path(tmp) / "config.toml")

            r1 = subprocess.run(
                [BIN_SUMMON, "--json", "route", "--caller", "agy", "--topic", "cua", "Focus Safari"],
                capture_output=True, text=True, env=env, check=True,
            )
            r2 = subprocess.run(
                [BIN_SUMMON, "route", "--caller", "agy", "--topic", "cua", "Focus Safari", "--json"],
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertEqual(json.loads(r1.stdout), json.loads(r2.stdout))
            self.assertEqual(json.loads(r1.stdout)["advisor"], "codex")

            fake_claude = Path(tmp) / "claude"
            fake_claude.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            fake_claude.chmod(0o755)
            env_rec = {**env, "ADVISE_DEPTH": "1", "PATH": f"{tmp}:{env.get('PATH', '')}"}
            rec = subprocess.run([BIN_SUMMON, "--topic", "infra", "Skip me"], capture_output=True, text=True, env=env_rec)
            self.assertEqual(rec.returncode, 0)
            self.assertIn("ADVISE_DEPTH", rec.stderr)

            fake_app_dir = Path(tmp) / "agy_app"
            log_dir = fake_app_dir / "brain" / "ambient-agy-id" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            (log_dir / "transcript.jsonl").write_text(
                json.dumps({"type": "USER_INPUT", "content": "computer use screenshot keyword"}) + "\n",
                encoding="utf-8",
            )
            env_bleed = {
                **env,
                "ANTIGRAVITY_CONVERSATION_ID": "ambient-agy-id",
                "ANTIGRAVITY_APP_DATA_DIR": str(fake_app_dir),
            }
            # An ambient agy session must not be attributed to an explicit claude caller.
            r_iso = subprocess.run(
                [BIN_SUMMON, "--json", "route", "--caller", "claude", "--topic", "prose", "Polish the README"],
                capture_output=True, text=True, env=env_bleed, check=True,
            )
            got_iso = json.loads(r_iso.stdout)
            self.assertEqual(
                (got_iso["caller"], got_iso["session_id"], got_iso["advisor"]), ("claude", "", "gemini")
            )

    def test_doctor_checks_configured_runners_only_and_fails_missing_runner(self) -> None:
        # Oracle: doctor checks only runners configured in config.toml and exits 1 when an explicitly configured runner is missing.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "claude").write_text(
                '#!/bin/sh\nprintf \'{"loggedIn": true, "authMethod": "oauth", "subscriptionType": "max"}\\n\'\n',
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)

            cfg_claude_only = tmp_path / "claude_only.toml"
            cfg_claude_only.write_text(
                '[defaults]\nadvisors = ["opus"]\n\n[advisors.opus]\nrunner = "claude"\nmodel = "opus"\n',
                encoding="utf-8",
            )
            cfg_missing_agy = tmp_path / "missing_agy.toml"
            cfg_missing_agy.write_text(
                '[defaults]\nadvisors = ["gemini"]\n\n[advisors.gemini]\nrunner = "agy"\nmodel = "gemini-2.5-pro"\n',
                encoding="utf-8",
            )

            env = {
                "HOME": str(tmp_path),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "SUMMON_CONFIG_DIR": str(tmp_path / "empty_cfg"),
                "SUMMON_STATE_DIR": str(tmp_path / "state"),
                "SUMMON_NO_UPDATE_CHECK": "1",
            }

            ok_run = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "--config", str(cfg_claude_only), "doctor"],
                capture_output=True, text=True, env=env,
            )
            ok_data = json.loads(ok_run.stdout)
            check_names = {c["check"] for c in ok_data["checks"]}
            self.assertEqual(ok_run.returncode, 0, f"expected exit 0 for healthy claude-only config: {ok_data}")
            self.assertTrue(ok_data["ok"])
            self.assertIn("claude_auth", check_names)
            self.assertNotIn("codex_bin", check_names)
            self.assertNotIn("agy_bin", check_names)
            catchup_check = next(c for c in ok_data["checks"] if c["check"] == "catchup_bin")
            self.assertTrue(catchup_check["ok"])

            fail_run = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "--config", str(cfg_missing_agy), "doctor"],
                capture_output=True, text=True, env=env,
            )
            fail_data = json.loads(fail_run.stdout)
            self.assertEqual(fail_run.returncode, 1, f"expected exit 1 when configured agy is missing: {fail_data}")
            self.assertFalse(fail_data["ok"])
            agy_check = next(c for c in fail_data["checks"] if c["check"] == "agy_bin")
            self.assertFalse(agy_check["ok"])

    def test_example_config_spells_out_the_built_in_defaults(self) -> None:
        # Oracle: SPEC.md Section 2 says config.example.toml is the built-in defaults spelled out.
        example = load_config(ROOT / "config.example.toml")
        defaults = parse_config(DEFAULT_CONFIG_TOML, source_path=None)
        self.assertEqual(example.advisors, defaults.advisors)
        self.assertEqual(example.routes, defaults.routes)
        self.assertEqual(example.default_advisors, defaults.default_advisors)

    def test_v02_config_keys_load_and_are_ignored(self) -> None:
        # Oracle: SPEC.md Section 2 (v0.2 keys load without error and have no effect); live Stop hooks parse
        # the existing config on every turn, so an old key must not become a config error.
        v02 = """\
[defaults]
advisors = ["opus"]
[approval]
mode = "propose"
[budget]
max_calls_per_hour = 12
[classifier]
mode = "jev"
[stop_gate]
enabled = true
timeout_seconds = 75
[advisors.opus]
runner = "claude"
model = "opus"
max_calls_per_5h = 10
run_access = "full"
[[routes]]
name = "plan"
advisors = ["opus"]
callers = ["agy"]
tools = ["*browser*"]
paths = ["**/PLAN.md"]
keywords = ["ablation"]
run_access = "full"
"""
        cfg = parse_config(v02)
        self.assertEqual([r.name for r in cfg.routes], ["plan"])
        got = resolve_route(cfg, RoutingContext(caller="codex"))
        self.assertEqual((got.route_name, got.advisor_ids), ("default", ("opus",)), "keywords no longer route")

    def test_stop_hook_exits_zero_when_config_is_broken(self) -> None:
        # Regression: a config error made `summon hook stop` exit 2, which a Claude Code Stop hook treats as "block".
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.toml").write_text("[defaults\n", encoding="utf-8")
            env = dict(os.environ, SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=str(Path(tmp) / "state"))
            env.pop("ADVISE_DEPTH", None)
            hook = subprocess.run(
                [BIN_SUMMON, "hook", "stop", "--harness", "claude"],
                input='{"session_id": "s", "turn_id": "t"}', capture_output=True, text=True, env=env,
            )
            self.assertEqual(hook.returncode, 0, hook.stderr)
            routes = subprocess.run([BIN_SUMMON, "routes"], capture_output=True, text=True, env=env)
            self.assertEqual(routes.returncode, 2, "other commands still report the broken config")

    def test_built_in_roles_route_by_topic_and_exclude_fable_by_model(self) -> None:
        # Oracle: SPEC.md Section 2 roles; Fable is skipped only when the caller reports a Fable model.
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "SUMMON_CONFIG_DIR": tmp, "SUMMON_STATE_DIR": tmp}
            cases = [
                (["--topic", "oracle", "--model-hint", "claude-opus-5-5"], ["fable"]),
                (["--topic", "plan", "--model-hint", "claude-fable-5-2"], ["codex-astra"]),
                (["--topic", "adversarial"], ["codex-astra", "carbon"]),
                (["--topic", "prose"], ["neon"]),
            ]
            for flags, want in cases:
                with self.subTest(flags=flags):
                    run = subprocess.run(
                        [sys.executable, BIN_SUMMON, "--json", "route", "--caller", "claude", *flags, "x"],
                        capture_output=True, text=True, env=env, check=True,
                    )
                    self.assertEqual(json.loads(run.stdout)["advisors"], want)

    def test_doctor_fails_an_agy_model_that_agy_does_not_offer(self) -> None:
        # Oracle: `agy models` prints "<id>\t<label>" rows whose ids carry an effort tier; a bare family name counts.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "agy").write_text(
                "#!/bin/sh\necho 'Fetching available models...'\nprintf 'gemini-4-carbon-high\\tGemini 4 Carbon (High)\\n'\n",
                encoding="utf-8",
            )
            (fake_bin / "agy").chmod(0o755)
            env = {
                "HOME": str(tmp_path),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "SUMMON_STATE_DIR": str(tmp_path / "state"),
                "SUMMON_NO_UPDATE_CHECK": "1",
            }
            for model, want_ok in (("gemini-4-carbon", True), ("gemini-4-carbon-high", True), ("gemini-2.5-pro", False)):
                with self.subTest(model=model):
                    cfg = tmp_path / "agy.toml"
                    cfg.write_text(
                        f'[defaults]\nadvisors = ["a"]\n\n[advisors.a]\nrunner = "agy"\nmodel = "{model}"\n',
                        encoding="utf-8",
                    )
                    run = subprocess.run(
                        [sys.executable, BIN_SUMMON, "--json", "--config", str(cfg), "doctor"],
                        capture_output=True, text=True, env=env,
                    )
                    checks = {c["check"]: c for c in json.loads(run.stdout)["checks"]}
                    self.assertEqual(checks["agy_models"]["ok"], want_ok, checks["agy_models"])
                    self.assertEqual(run.returncode, 0 if want_ok else 1)

    def test_doctor_fails_when_agy_is_signed_out(self) -> None:
        # Oracle: DESIGN.md Invariant 1 (doctor verifies live auth); signed-in and signed-out replies observed on agy 1.6.4,
        # the no-quota reply (a signed-in account) taken from Orca's antigravity-usage-error.ts.
        signed_in = json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.58}, {"window": "5h", "remaining_fraction": 1}]}
        ]}}})
        cases = [
            (f"echo '{signed_in}'", True, "weekly 58% left"),
            ("echo 'Error: Please sign in to view account usage.' >&2; exit 1", False, "Please sign in"),
            ("echo 'Error: no quota summary is available for this account' >&2; exit 1", True, "could not check"),
        ]
        for usage_reply, want_ok, want_detail in cases:
            with self.subTest(want_detail=want_detail), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                (tmp_path / "agy").write_text(
                    f"#!/bin/sh\nif [ \"$1\" = usage ]; then {usage_reply}; exit; fi\nprintf 'm-high\\tM (High)\\n'\n", encoding="utf-8"
                )
                (tmp_path / "agy").chmod(0o755)
                cfg = tmp_path / "agy.toml"
                cfg.write_text('[defaults]\nadvisors = ["a"]\n\n[advisors.a]\nrunner = "agy"\nmodel = "m"\n', encoding="utf-8")
                run = subprocess.run(
                    [sys.executable, BIN_SUMMON, "--json", "--config", str(cfg), "doctor"],
                    capture_output=True, text=True,
                    env={"HOME": tmp, "PATH": f"{tmp}:/usr/bin:/bin", "SUMMON_NO_UPDATE_CHECK": "1"},
                )
                checks = {c["check"]: c for c in json.loads(run.stdout)["checks"]}
                self.assertEqual(checks["agy_auth"]["ok"], want_ok, checks["agy_auth"])
                self.assertIn(want_detail, checks["agy_auth"]["detail"])
                self.assertEqual(run.returncode, 0 if want_ok else 1)

    def test_single_advisor_timeout_reports_reason_not_auth(self) -> None:
        # Regression: a lone advisor timing out printed "summon error: . Run `summon doctor`..." (empty reason).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "claude").write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
            (fake_bin / "claude").chmod(0o755)
            cfg = tmp_path / "cfg.toml"
            cfg.write_text('[defaults]\nadvisors = ["opus"]\n\n[advisors.opus]\nrunner = "claude"\nmodel = "opus"\n', encoding="utf-8")
            env = {
                "HOME": str(tmp_path),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "SUMMON_CONFIG_DIR": str(tmp_path / "empty_cfg"),
                "SUMMON_STATE_DIR": str(tmp_path / "state"),
            }
            run = subprocess.run(
                [sys.executable, BIN_SUMMON, "--config", str(cfg), "review", "--to", "opus", "--timeout", "1", "check"],
                capture_output=True, text=True, env=env, cwd=tmp,
            )
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn("timed out", run.stderr)
            self.assertNotIn("summon doctor", run.stderr)



class FailureCollectionTests(unittest.TestCase):
    def test_rate_and_miss_feed_the_failure_report(self) -> None:
        # Oracle: DESIGN.md Section 4 (failure report = advice whose newest rating is noise, recorded misses,
        # and sessions with flagged Stop-hook turns but no consultation; rows from removed features stay readable).
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            ledger = Ledger(state)
            old_rows = [
                {"kind": "proposal", "proposal_id": "prop_old", "at": "2026-12-01T00:00:00Z"},
                {"kind": "decision", "proposal_id": "prop_old", "decision": "approved", "at": "2026-12-01T00:00:01Z"},
                {"kind": "gate", "session_id": "s-old", "triggered": True, "outcome": "disabled", "reason": "tail_failures=1",
                 "caller": "claude", "cwd": "/w", "at": "2026-12-01T00:00:02Z"},
            ]
            new_rows = [
                {"kind": "consult", "advice_id": "adv_noise", "session_id": "s-consulted", "advisor": "fable", "route": "oracle",
                 "question": "Is the lock safe?", "output": "VERDICT: RETHINK", "at": "2026-12-19T00:00:00Z"},
                {"kind": "consult", "advice_id": "adv_fixed", "session_id": "s-consulted", "advisor": "carbon", "route": "critic",
                 "question": "Is the lock safe?", "output": "VERDICT: ADJUST", "at": "2026-12-19T00:00:00Z"},
                {"kind": "gate", "session_id": "s-consulted", "triggered": True, "reason": "edited_files=3>=2",
                 "caller": "codex", "cwd": "/w", "at": "2026-12-19T00:00:03Z"},
                {"kind": "gate", "session_id": "s-flagged", "triggered": True, "reason": "edited_files=2>=2",
                 "caller": "codex", "cwd": "/w", "at": "2026-12-19T00:00:04Z"},
                {"kind": "gate", "session_id": "s-flagged", "triggered": True, "reason": "tail_failures=1",
                 "caller": "codex", "cwd": "/w", "at": "2026-12-19T00:00:05Z"},
                {"kind": "gate", "session_id": "s-clean", "triggered": False, "reason": "clean_or_readonly_turn",
                 "caller": "codex", "cwd": "/w", "at": "2026-12-19T00:00:06Z"},
            ]
            for row in old_rows + new_rows:
                ledger.append(row)

            env = dict(os.environ, SUMMON_STATE_DIR=str(state), SUMMON_CONFIG_DIR=tmp, CODEX_THREAD_ID="s-miss")
            env.pop("ADVISE_DEPTH", None)

            def summon(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run([BIN_SUMMON, *args], capture_output=True, text=True, env=env, cwd=tmp, stdin=subprocess.DEVNULL)

            for args in (
                ("rate", "adv_noise", "noise", "--note", "user: already handled"),
                ("rate", "adv_fixed", "noise"),
                ("rate", "adv_fixed", "useful", "--note", "user: corrected"),
                ("miss", "agent: the review would have caught the stale lock"),
            ):
                with self.subTest(args=args):
                    self.assertEqual(summon(*args).returncode, 0, args)
            self.assertEqual(summon("miss").returncode, 2, "a miss without a note is refused")

            report = json.loads(summon("--json", "log", "--failures").stdout)
            self.assertEqual(
                [(r["advice_id"], r["question"], r["output"], r["note"]) for r in report["noise"]],
                [("adv_noise", "Is the lock safe?", "VERDICT: RETHINK", "user: already handled")],
            )
            self.assertEqual(
                [(r["caller"], r["session_id"], r["note"]) for r in report["misses"]],
                [("codex", "s-miss", "agent: the review would have caught the stale lock")],
            )
            self.assertEqual(
                [(r["session_id"], r["flagged_turns"], r["reasons"]) for r in report["unconsulted_sessions"]],
                [("s-flagged", 2, ["edited_files=2>=2", "tail_failures=1"]), ("s-old", 1, ["tail_failures=1"])],
            )
            plain = summon("log", "-n", "50")
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertIn("prop_old", plain.stdout)


if __name__ == "__main__":
    unittest.main()
