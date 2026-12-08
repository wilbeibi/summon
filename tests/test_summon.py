"""Contract and boundary tests for summon."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from summon.adapters import detect_caller_from_env, get_adapter, parent_is_interactive_shell  # noqa: E402
from summon.bundle import collect_git_summary, parse_catchup_markdown  # noqa: E402
from summon.config import DEFAULT_CONFIG_TOML, ConfigError, load_config, parse_config  # noqa: E402
from summon.engine import run_advisor  # noqa: E402
from summon.hook import handle_stop_hook, should_trigger_stop_review  # noqa: E402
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
max_calls_per_5h = 6

[advisors.codex]
runner = "codex"
model = "gpt-5.4"
skip_callers = ["codex"]
max_calls_per_5h = 10

[advisors.gemini]
runner = "agy"
model = "gemini-2.5-pro"
skip_callers = []
skip_models = ["*gemini-2.5-pro*"]
max_calls_per_5h = 10

[advisors.gemini_alias]
runner = "agy"
model = "gemini-2.5-pro"
skip_callers = []
skip_models = ["*gemini-2.5-pro*"]
max_calls_per_5h = 10

[[routes]]
name = "plan"
advisors = ["opus", "gemini", "codex"]
fanout = 2
"""


class RoutingContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "tests" / "fixtures" / "keyword-routes.toml")

    def test_task_domain_routing_self_exclusion_and_fanout_table(self) -> None:
        # Oracle: SPEC.md Section 3 against tests/fixtures/keyword-routes.toml (plan fanout=2, cross-family self-exclusion, path/tool/keyword routing, budget fallback).
        cases = [
            (
                "agy_experiment_plan_gets_opus_and_codex_panel",
                RoutingContext(caller="agy", prompt_text="Design ablation experiment and hypothesis checks"),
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
                "agy_computer_use_by_tool",
                RoutingContext(caller="agy", tools_used=("browser_click",), prompt_text="click login"),
                "computer-use",
                ("codex",),
            ),
            (
                "claude_computer_use_by_keyword",
                RoutingContext(caller="claude", prompt_text="Use AppleScript to move window"),
                "computer-use",
                ("codex",),
            ),
            (
                "codex_caller_filtered_out_of_computer_use_route",
                RoutingContext(caller="codex", prompt_text="Use AppleScript to move window"),
                "default",
                ("opus",),
            ),
            (
                "infra_routes_to_opus_for_codex",
                RoutingContext(caller="codex", prompt_text="Check single writer invariant in daemon"),
                "infra",
                ("opus",),
            ),
            (
                "infra_skips_opus_for_claude_caller",
                RoutingContext(caller="claude", explicit_topic="infra"),
                "infra",
                ("codex",),
            ),
            (
                "rfc_doc_routes_to_plan_before_prose",
                RoutingContext(
                    caller="codex",
                    cwd="/repo",
                    paths_touched=("/repo/docs/RFC-001.md",),
                    prompt_text="Review this RFC",
                ),
                "plan",
                ("opus", "gemini"),
            ),
            (
                "prose_in_docs_from_claude_routes_to_gemini",
                RoutingContext(caller="claude", paths_touched=("/repo/docs/guide.md",), prompt_text="Check clarity"),
                "prose",
                ("gemini",),
            ),
            (
                "prose_from_agy_skips_gemini_to_opus",
                RoutingContext(caller="agy", prompt_text="Polish this README prose and tone"),
                "prose",
                ("opus",),
            ),
            (
                "budget_exhausted_opus_falls_back_to_codex_and_gemini_in_plan",
                RoutingContext(
                    caller="human",
                    explicit_topic="plan",
                    exhausted_advisors=frozenset({"opus"}),
                ),
                "plan",
                ("codex", "gemini"),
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

    def test_jev_classifier_fallback_and_confidence_gate(self) -> None:
        # Oracle: SPEC.md Section 3 (Jev Choice used only on deterministic miss, gated by min_confidence, fails open).
        toml_text = (ROOT / "tests" / "fixtures" / "keyword-routes.toml").read_text(encoding="utf-8").replace('mode = "off"', 'mode = "jev"')
        cfg = parse_config(toml_text)

        def fake_jev_high(url: str, headers: dict, payload: dict, timeout: float) -> dict:
            return {"answers": {"route": {"choice": "prose", "confidence": 0.82}}}

        def fake_jev_low(url: str, headers: dict, payload: dict, timeout: float) -> dict:
            return {"answers": {"route": {"choice": "prose", "confidence": 0.30}}}

        def fake_jev_timeout(url: str, headers: dict, payload: dict, timeout: float) -> dict:
            raise TimeoutError("simulated timeout")

        old_key = os.environ.get("JEV_API_KEY")
        os.environ["JEV_API_KEY"] = "test-key-never-sent"
        try:
            ctx = RoutingContext(caller="claude", prompt_text="Make this opening paragraph sing")
            got_high = resolve_route(cfg, ctx, http_post=fake_jev_high)
            self.assertEqual((got_high.route_name, got_high.advisor_id), ("prose", "gemini"))

            got_low = resolve_route(cfg, ctx, http_post=fake_jev_low)
            self.assertEqual(got_low.route_name, "default")

            got_err = resolve_route(cfg, ctx, http_post=fake_jev_timeout)
            self.assertEqual(got_err.route_name, "default")
        finally:
            if old_key is None:
                os.environ.pop("JEV_API_KEY", None)
            else:
                os.environ["JEV_API_KEY"] = old_key

    def test_unknown_topic_or_advisor_raises_with_suggestion(self) -> None:
        with self.assertRaisesRegex(RoutingError, "Did you mean 'infra'"):
            resolve_route(self.cfg, RoutingContext(explicit_topic="infr"))
        with self.assertRaisesRegex(RoutingError, "Did you mean 'opus'"):
            resolve_route(self.cfg, RoutingContext(explicit_to="opu"))
        with self.assertRaises(ConfigError):
            parse_config('[defaults]\nadvisors = ["missing"]\n[advisors.opus]\nrunner="claude"\nmodel="opus"\n')


class RunnerCostAndIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "tests" / "fixtures" / "keyword-routes.toml")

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
        finally:
            if old_key is None:
                os.environ.pop("ANTHROPIC_API_KEY", None)
            else:
                os.environ["ANTHROPIC_API_KEY"] = old_key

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

    def test_rolling_budget_accounting_tracks_5h_and_1h_caps_across_aliases(self) -> None:
        # Oracle: SPEC.md Section 3 & 5.1 (rolling 1h global cap + 5h backend cap shared across aliased profiles).
        cfg = parse_config(ALIAS_AND_CROSS_MODEL_TOML)
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            now = 1_800_000_000.0
            iso_recent = datetime.fromtimestamp(now - 600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            iso_4h_ago = datetime.fromtimestamp(now - 14400, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            iso_expired = datetime.fromtimestamp(now - 20000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            ledger = Ledger(sdir)
            for _ in range(5):
                ledger.append(
                    {"kind": "consult", "status": "ok", "at": iso_4h_ago, "advisor": "opus", "runner": "claude", "advisor_model": "opus"},
                )
            ledger.append(
                {"kind": "consult", "status": "ok", "at": iso_recent, "advisor": "opus", "runner": "claude", "advisor_model": "opus"},
            )
            # Expired >5h event must be ignored
            ledger.append(
                {"kind": "consult", "status": "ok", "at": iso_expired, "advisor": "gemini", "runner": "agy", "advisor_model": "gemini-2.5-pro"},
            )
            # Calling alias `gemini_alias` counts toward `gemini`'s shared backend pool
            ledger.append(
                {"kind": "consult", "status": "ok", "at": iso_recent, "advisor": "gemini_alias", "runner": "agy", "advisor_model": "gemini-2.5-pro"},
            )

            bstat = ledger.budget_status(cfg, now_epoch=now)
            self.assertEqual(bstat.calls_1h, 2)
            self.assertFalse(bstat.over_1h)
            self.assertEqual(bstat.calls_5h["opus"], 6)
            self.assertIn("opus", bstat.exhausted_advisors)
            self.assertEqual(bstat.calls_5h["gemini"], 1)
            self.assertEqual(bstat.calls_5h["gemini_alias"], 1)


class ProposeConfirmAndParallelPanelTests(unittest.TestCase):
    def test_review_approval_in_a_terminal_and_from_an_agent(self) -> None:
        # Oracle: SPEC.md Section 4 (who may run a review without confirmation, and the rows each outcome logs).
        ran, held, auto = ["proposal", "decision", "consult"], ["proposal"], ["consult"]
        codex = {"CODEX_THREAD_ID": "test-session"}
        no_prompt = "not started from an interactive shell prompt"
        cases: list[tuple[str, str, dict[str, str], list[str], list[str], str]] = [
            ("person at a shell prompt", "prompt", {}, [], ran, ""),
            ("person asks for a proposal", "prompt", {}, ["--propose"], held, ""),
            ("program on a terminal", "program", {}, [], held, no_prompt),
            ("sh -c on a terminal", "sh -c", {}, [], held, no_prompt),
            ("person redirects input", "prompt < file", {}, [], held, "stdin is not a terminal"),
            ("person names an agent caller", "prompt", {}, ["--caller", "codex"], held, "--caller codex"),
            ("no terminal", "pipe", {}, [], held, "stdin is not a terminal"),
            ("Codex at a shell prompt", "prompt", codex, [], held, "called from codex"),
            ("Claude at a shell prompt without session metadata", "prompt", {"CLAUDECODE": "1"}, [], held, "called from claude"),
            ("Codex overrides the routing caller", "prompt", codex, ["--caller", "human"], held, "called from codex"),
            ("agent passes -y for the user", "pipe", codex, ["-y"], ran, ""),
            ("approval.mode auto", "pipe", {"SUMMON_CONFIG_DIR": "auto"}, [], auto, ""),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "claude").write_text("#!/bin/sh\necho invoked >> \"$CALLS\"\necho 'VERDICT: PROCEED'\n")
            (root / "claude").chmod(0o755)
            (root / "auto").mkdir()
            example = (ROOT / "config.example.toml").read_text(encoding="utf-8")
            (root / "auto" / "config.toml").write_text(example.replace('mode = "propose"', 'mode = "auto"'))
            for label, launcher, caller_env, flags, want_kinds, why in cases:
                with self.subTest(label=label):
                    case = Path(tempfile.mkdtemp(dir=root))
                    env = {
                        "HOME": tmp,
                        "PATH": os.pathsep.join((tmp, os.environ["PATH"])),
                        "SUMMON_CONFIG_DIR": tmp,
                        "SUMMON_STATE_DIR": str(case),
                        "CALLS": str(case / "calls"),
                    } | caller_env
                    env["SUMMON_CONFIG_DIR"] = str(root / env["SUMMON_CONFIG_DIR"])
                    line = shlex.join([BIN_SUMMON, "--json", "review", "--to", "fable", *flags, "Review the plan"])
                    line += f" > {shlex.quote(str(case / 'out.json'))}"
                    if launcher == "prompt < file":
                        line += " < /dev/null"
                    master, slave = os.openpty()
                    try:
                        if launcher.startswith("prompt"):
                            proc = subprocess.Popen(
                                ["sh", "-i"],
                                cwd=case, env=env, stdin=slave,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                start_new_session=True,
                            )
                            os.close(slave)
                            slave = -1
                            # Wait for interactive sh (macOS bash/readline) to emit its prompt after TCSAFLUSH.
                            if proc.stderr is not None:
                                select.select([proc.stderr], [], [], 2.0)
                            os.write(master, f"{line}\nexit\n".encode())
                            _, stderr_out = proc.communicate(timeout=10)
                        else:
                            argv = ["sh", "-c", f"{line}; true" if launcher == "sh -c" else f"exec {line}"]
                            proc = subprocess.run(
                                argv, cwd=case, env=env, stdin=subprocess.DEVNULL if launcher == "pipe" else slave,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=10,
                                start_new_session=True,
                            )
                            stderr_out = proc.stderr
                    finally:
                        if slave >= 0:
                            os.close(slave)
                        os.close(master)

                    log = case / "events.jsonl"
                    events = [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []
                    self.assertEqual([row["kind"] for row in events], want_kinds, stderr_out)
                    self.assertEqual((case / "calls").exists(), "consult" in want_kinds)
                    output = json.loads((case / "out.json").read_text())
                    if want_kinds == held:
                        self.assertEqual(output["status"], "proposal_created")
                        if why:
                            self.assertEqual(output.get("held", "")[: len(why)], why)
                        else:
                            self.assertNotIn("held", output)
                        continue
                    self.assertEqual(output["verdict"], "PROCEED")
                    if want_kinds == ran:
                        proposal, decision, consult = events
                        self.assertEqual((decision["decision"], decision["implicit"]), ("approved", True))
                        self.assertEqual(
                            {proposal["proposal_id"]}, {decision["proposal_id"], consult["proposal_id"]}
                        )
                        again = subprocess.run(
                            [sys.executable, BIN_SUMMON, "confirm", proposal["proposal_id"]],
                            cwd=case, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
                        )
                        self.assertIn("already decided", again.stdout + again.stderr)
                        self.assertEqual((case / "calls").read_text().count("invoked"), 1)

    def test_parent_process_counts_as_a_shell_prompt_only_without_operands(self) -> None:
        # Oracle: `ps -o args=` lines of prompt shells seen on Linux (zsh) and macOS (fish), and the shells'
        # documented ways to run a command string or a script instead of reading a terminal.
        cases: list[tuple[str | None, bool]] = [
            ("-zsh", True),
            ("/usr/bin/zsh", True),
            ("-fish", True),
            ("/opt/homebrew/bin/fish -l", True),
            ("/opt/homebrew/bin/fish -li", True),
            ("sh -i", True),
            ("codex", False),
            ("node", False),
            ("bash /p/script.sh", False),
            ("bash -lc x", False),
            ("zsh -ic x", False),
            ("fish -c x", False),
            ("fish -cx", False),
            ("fish --command=x", False),
            (None, False),
        ]
        for line, want in cases:
            with self.subTest(parent=line):
                ps = mock.Mock(return_value=f"{line}\n", side_effect=None if line else subprocess.CalledProcessError(1, "ps"))
                with mock.patch("subprocess.check_output", ps):
                    self.assertIs(parent_is_interactive_shell(), want)

    def test_propose_confirm_redirect_skip_and_parallel_panel_execution(self) -> None:
        # Oracle: SPEC.md Section 4 & 5.2 (0-token proposal -> redirect/skip training log + parallel SPLIT synthesis).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state"
            cfg_dir = tmp_path / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.toml").write_text(
                (ROOT / "tests" / "fixtures" / "keyword-routes.toml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            plan_file = tmp_path / "PLAN.md"
            plan_file.write_text("# Stage 2 Plan\nSwap encoder into frozen backbone.\n", encoding="utf-8")

            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            calls_log = tmp_path / "calls.log"

            # Two-party barrier: each fake CLI touches its own ready file and requires the peer's ready file
            # to appear within 1.5s. Serial execution deadlocks/fails deterministically; parallel succeeds in ~50ms.
            claude_ready = tmp_path / "claude.ready"
            agy_ready = tmp_path / "agy.ready"
            (fake_bin / "claude").write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys, time\n"
                f"open({str(calls_log)!r}, 'a').write('claude\\n')\n"
                f"pathlib.Path({str(claude_ready)!r}).write_text('1')\n"
                "deadline = time.monotonic() + 1.5\n"
                f"while not pathlib.Path({str(agy_ready)!r}).exists():\n"
                "    if time.monotonic() > deadline:\n"
                "        sys.exit('serial execution detected: agy not running concurrently')\n"
                "    time.sleep(0.02)\n"
                "print('VERDICT: RETHINK\\nFINDINGS:\\n- [PLAN.md:2] Missing frozen-probe baseline\\nNEXT: Add probe\\nIGNORE_IF: none')\n",
                encoding="utf-8",
            )
            (fake_bin / "agy").write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys, time\n"
                f"open({str(calls_log)!r}, 'a').write('agy\\n')\n"
                f"pathlib.Path({str(agy_ready)!r}).write_text('1')\n"
                "deadline = time.monotonic() + 1.5\n"
                f"while not pathlib.Path({str(claude_ready)!r}).exists():\n"
                "    if time.monotonic() > deadline:\n"
                "        sys.exit('serial execution detected: claude not running concurrently')\n"
                "    time.sleep(0.02)\n"
                "print('VERDICT: PROCEED\\nFINDINGS:\\n- [PLAN.md:1] Clean ablation\\nNEXT: none\\nIGNORE_IF: none')\n",
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)
            (fake_bin / "agy").chmod(0o755)

            env = dict(os.environ)
            env.pop("ADVISE_DEPTH", None)
            env["SUMMON_STATE_DIR"] = str(state_path)
            env["SUMMON_CONFIG_DIR"] = str(cfg_dir)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"

            # 1. Default `approval.mode = "propose"` spends 0 tokens and invokes NO binaries.
            prop_run = subprocess.run(
                [BIN_SUMMON, "--json", "review", "--caller", "codex", "--topic", "plan", "--plan", str(plan_file), "Check plan"],
                capture_output=True, text=True, env=env, check=True,
            )
            prop_data = json.loads(prop_run.stdout)
            self.assertEqual(prop_data["status"], "proposal_created")
            self.assertEqual(prop_data["proposed_advisors"], ["opus", "gemini"])
            self.assertFalse(calls_log.exists(), "propose step must spend 0 tokens and run 0 advisor CLIs")
            prop_id = prop_data["proposal_id"]

            # 2. Confirming as-is runs BOTH opus and gemini IN PARALLEL (barrier-verified) and synthesizes SPLIT verdict.
            conf_run = subprocess.run(
                [BIN_SUMMON, "--json", "confirm", prop_id],
                capture_output=True, text=True, env=env, check=True,
            )
            conf_data = json.loads(conf_run.stdout)
            self.assertEqual(conf_data["agreement"], "SPLIT")
            self.assertEqual(conf_data["verdict"], "RETHINK")
            self.assertIn("PANEL VERDICT: RETHINK (agreement: SPLIT — opus=RETHINK, gemini=PROCEED)", conf_data["output"])

            # Duplicate confirm without --force is refused
            dup = subprocess.run([BIN_SUMMON, "confirm", prop_id], capture_output=True, text=True, env=env)
            self.assertEqual(dup.returncode, 2)

            # 3. Create second proposal -> redirect to `--to gemini` -> logs `decision="redirected"`
            (fake_bin / "agy").write_text(
                "#!/bin/sh\nprintf 'VERDICT: PROCEED\\nFINDINGS:\\n- none\\nNEXT: none\\nIGNORE_IF: none\\n'\n",
                encoding="utf-8",
            )
            (fake_bin / "agy").chmod(0o755)
            prop2 = json.loads(
                subprocess.check_output(
                    [BIN_SUMMON, "--json", "review", "--caller", "codex", "--topic", "plan", "--plan", str(plan_file), "Second check"],
                    text=True, env=env,
                )
            )
            subprocess.run([BIN_SUMMON, "confirm", prop2["proposal_id"], "--to", "gemini"], capture_output=True, text=True, env=env, check=True)

            # 4. Create third proposal -> `summon skip` -> logs `decision="rejected"`
            prop3 = json.loads(
                subprocess.check_output(
                    [BIN_SUMMON, "--json", "review", "--topic", "infra", "Trivial rename"],
                    text=True, env=env,
                )
            )
            subprocess.run([BIN_SUMMON, "skip", prop3["proposal_id"], "--reason", "trivial"], capture_output=True, text=True, env=env, check=True)

            events = [json.loads(line) for line in (state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            decisions = {e["proposal_id"]: e["decision"] for e in events if e["kind"] == "decision"}
            self.assertEqual(decisions[prop_id], "approved")
            self.assertEqual(decisions[prop2["proposal_id"]], "redirected")
            self.assertEqual(decisions[prop3["proposal_id"]], "rejected")

            panel_consults = [e for e in events if e["kind"] == "consult" and e.get("proposal_id") == prop_id]
            self.assertEqual(len(panel_consults), 2)
            self.assertTrue(panel_consults[0]["panel_id"].startswith("pan_"))
            self.assertEqual(panel_consults[0]["panel_id"], panel_consults[1]["panel_id"])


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
        cfg = load_config(ROOT / "tests" / "fixtures" / "keyword-routes.toml")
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
            triggered, reason = should_trigger_stop_review(facts, cfg.stop_gate)
            self.assertFalse(triggered, f"read-only turn in dirty repo must not trigger Stop gate: {reason}")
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
        base = load_config(ROOT / "tests" / "fixtures" / "keyword-routes.toml")
        self.cfg = replace(base, stop_gate=replace(base.stop_gate, enabled=True))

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

    def test_stop_hook_harness_matrix_and_concurrent_o_excl_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tp = self._write_unverified_edit_transcript(tmp_path)
            counter_file = tmp_path / "advisor_calls.log"
            fake_bin_dir = tmp_path / "fakebin"
            fake_bin_dir.mkdir()
            fake_claude = fake_bin_dir / "claude"
            fake_claude.write_text(
                "#!/bin/sh\n"
                f"echo x >> {str(counter_file)!r}\n"
                "printf 'VERDICT: RETHINK\\nFINDINGS:\\n- [daemon.py:1] Missing lock\\nNEXT: Add lock\\nIGNORE_IF: none\\n'\n",
                encoding="utf-8",
            )
            fake_claude.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            saved_depth = os.environ.pop("ADVISE_DEPTH", None)
            saved_hc = os.environ.pop("HC_TERMINAL_ID", None)
            os.environ["PATH"] = f"{fake_bin_dir}:{old_path}"
            try:
                codex_in = json.dumps({
                    "session_id": "sess-codex-1",
                    "turn_id": "turn-42",
                    "transcript_path": str(tp),
                    "cwd": tmp,
                    "stop_hook_active": False,
                    "last_assistant_message": "Done.",
                })
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(
                        pool.map(
                            lambda _: handle_stop_hook(codex_in, self.cfg, sdir=tmp_path / "state", catchup_bin="/nonexistent"),
                            range(4),
                        )
                    )
                non_empty = [out for out, code in results if out]
                self.assertEqual(len(non_empty), 1)
                self.assertEqual(json.loads(non_empty[0])["decision"], "block")
                self.assertEqual(len(counter_file.read_text().splitlines()), 1)

                agy_in = json.dumps({
                    "conversationId": "sess-agy-1",
                    "transcriptPath": str(tp),
                    "cwd": tmp,
                    "lastUserInput": "Design launchd daemon",
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": False,
                })
                agy_out, agy_code = handle_stop_hook(agy_in, self.cfg, sdir=tmp_path / "state", catchup_bin="/nonexistent")
                self.assertEqual(agy_code, 0)
                self.assertEqual(json.loads(agy_out)["decision"], "continue")
            finally:
                os.environ["PATH"] = old_path
                if saved_depth is not None:
                    os.environ["ADVISE_DEPTH"] = saved_depth
                if saved_hc is not None:
                    os.environ["HC_TERMINAL_ID"] = saved_hc

    def test_cli_order_independence_recursion_guard_and_ambient_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["SUMMON_STATE_DIR"] = tmp
            env["SUMMON_CONFIG_DIR"] = tmp
            env.pop("ADVISE_DEPTH", None)
            shutil.copy(ROOT / "tests" / "fixtures" / "keyword-routes.toml", Path(tmp) / "config.toml")

            r1 = subprocess.run(
                [BIN_SUMMON, "--json", "route", "--caller", "agy", "Use AppleScript to focus Safari"],
                capture_output=True, text=True, env=env, check=True,
            )
            r2 = subprocess.run(
                [BIN_SUMMON, "route", "--caller", "agy", "Use AppleScript to focus Safari", "--json"],
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertEqual(json.loads(r1.stdout), json.loads(r2.stdout))
            self.assertEqual(json.loads(r1.stdout)["advisor"], "codex")

            fake_claude = Path(tmp) / "claude"
            fake_claude.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            fake_claude.chmod(0o755)
            env_rec = {**env, "ADVISE_DEPTH": "1", "PATH": f"{tmp}:{env.get('PATH', '')}"}
            rec = subprocess.run([BIN_SUMMON, "-y", "--topic", "infra", "Skip me"], capture_output=True, text=True, env=env_rec)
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
            r_iso = subprocess.run(
                [BIN_SUMMON, "--json", "route", "--caller", "claude", "Polish the README prose and essay tone"],
                capture_output=True, text=True, env=env_bleed, check=True,
            )
            got_iso = json.loads(r_iso.stdout)
            self.assertEqual((got_iso["route"], got_iso["advisor"]), ("prose", "gemini"))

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

    def test_stop_hook_enforces_hourly_budget_cap_fail_open(self) -> None:
        # Oracle: DESIGN.md Cost Discipline & Invariant 4 (Stop hook honors budget.max_calls_per_hour and fails open).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            tp = self._write_unverified_edit_transcript(tmp_path)
            calls_log = tmp_path / "calls.log"
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "claude").write_text(
                f"#!/bin/sh\necho called >> {str(calls_log)!r}\nprintf 'VERDICT: RETHINK\\n'\n",
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)

            capped_cfg = replace(self.cfg, budget=replace(self.cfg.budget, max_calls_per_hour=1))
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            Ledger(state_dir).append(
                {"kind": "consult", "status": "ok", "at": now_iso, "advisor": "opus", "runner": "claude", "advisor_model": "opus"}
            )

            codex_in = json.dumps({
                "session_id": "sess-budget-1",
                "turn_id": "turn-budget-1",
                "transcript_path": str(tp),
                "cwd": tmp,
                "stop_hook_active": False,
                "last_assistant_message": "Done.",
            })
            old_path = os.environ.get("PATH", "")
            saved_depth = os.environ.pop("ADVISE_DEPTH", None)
            os.environ["PATH"] = f"{fake_bin}:{old_path}"
            try:
                out, code = handle_stop_hook(codex_in, capped_cfg, sdir=state_dir, catchup_bin="/nonexistent")
            finally:
                os.environ["PATH"] = old_path
                if saved_depth is not None:
                    os.environ["ADVISE_DEPTH"] = saved_depth

            self.assertEqual((out, code), ("", 0))
            self.assertFalse(calls_log.exists(), "Stop hook must not invoke advisor when 1h budget cap is exhausted")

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
                [sys.executable, BIN_SUMMON, "--config", str(cfg), "review", "-y", "--to", "opus", "--timeout", "1", "check"],
                capture_output=True, text=True, env=env, cwd=tmp,
            )
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn("timed out", run.stderr)
            self.assertNotIn("summon doctor", run.stderr)

    def test_stop_hook_records_one_gate_row_per_evaluated_turn(self) -> None:
        # Oracle: DESIGN.md Section 4 (every evaluated Stop turn leaves one kind="gate" row, reviewed or not,
        # so trigger thresholds can be tuned against the turns that were skipped; a disabled gate only logs).
        readonly_rows = [
            {"role": "user", "content": "Explain the ledger"},
            {"role": "assistant", "content": [{"type": "text", "text": "It appends JSONL."}]},
        ]
        cases = [
            # (name, gate enabled, transcript rows or None for unverified edit, hourly cap, want outcome, want triggered)
            ("readonly", True, readonly_rows, 100, "not_triggered", False),
            ("capped", True, None, 1, "over_budget", True),
            ("consulted", True, None, 100, "consulted", True),
            ("disabled", False, None, 100, "disabled", True),
        ]
        for name, enabled, rows, cap, want_outcome, want_triggered in cases:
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
                (fake_bin / "claude").write_text(
                    f"#!/bin/sh\necho x >> {str(calls_log)!r}\nprintf 'VERDICT: PROCEED\\n'\n", encoding="utf-8"
                )
                (fake_bin / "claude").chmod(0o755)
                if cap == 1:
                    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    Ledger(state).append(
                        {"kind": "consult", "status": "ok", "at": now_iso, "advisor": "opus", "runner": "claude", "advisor_model": "opus"}
                    )
                cfg = replace(
                    self.cfg,
                    budget=replace(self.cfg.budget, max_calls_per_hour=cap),
                    stop_gate=replace(self.cfg.stop_gate, enabled=enabled),
                )
                hook_in = json.dumps({
                    "session_id": f"sess-gate-{name}",
                    "turn_id": "turn-1",
                    "transcript_path": str(tp),
                    "cwd": tmp,
                    "stop_hook_active": False,
                    "last_assistant_message": "Done.",
                })
                old_path = os.environ.get("PATH", "")
                saved_depth = os.environ.pop("ADVISE_DEPTH", None)
                os.environ["PATH"] = f"{fake_bin}:{old_path}"
                try:
                    out, code = handle_stop_hook(hook_in, cfg, sdir=state, catchup_bin="/nonexistent")
                finally:
                    os.environ["PATH"] = old_path
                    if saved_depth is not None:
                        os.environ["ADVISE_DEPTH"] = saved_depth

                events = Ledger(state).read_events(limit=0)
                gates = [r for r in events if r.get("kind") == "gate"]
                self.assertEqual(len(gates), 1, f"{name}: gate rows {gates}")
                gate = gates[0]
                self.assertEqual((gate["outcome"], gate["triggered"]), (want_outcome, want_triggered), name)
                self.assertEqual((gate["session_id"], gate["turn_key"]), (f"sess-gate-{name}", "turn-1"), name)
                self.assertEqual((out, code), ("", 0), f"{name}: hook output")
                self.assertEqual(calls_log.exists(), want_outcome == "consulted", f"{name}: advisor invoked")
                consult_ids = [r["advice_id"] for r in events if r.get("kind") == "consult" and r.get("advice_id")]
                if want_outcome == "consulted":
                    self.assertEqual([gate.get("advice_id")], consult_ids, "gate row must link to its consult row")
                else:
                    self.assertNotIn("advice_id", gate)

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


class DelegatedRunContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "tests" / "fixtures" / "keyword-routes.toml")

    def test_adapter_access_modes_map_to_native_cli_flags(self) -> None:
        # Oracle: SPEC.md Section 6 & DESIGN.md Invariant 2 (workspace vs full access flags; claude always strips API key).
        old_key = os.environ.get("ANTHROPIC_API_KEY")
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-must-be-stripped"
        try:
            codex_ws, _, _ = get_adapter("codex").build_command(self.cfg.advisors["codex"], "SYS", "TASK", "/tmp", 60, access="workspace")
            self.assertEqual(codex_ws[codex_ws.index("-s") + 1], "workspace-write")
            codex_full, _, _ = get_adapter("codex").build_command(self.cfg.advisors["codex"], "SYS", "TASK", "/tmp", 60, access="full")
            self.assertEqual(codex_full[codex_full.index("-s") + 1], "danger-full-access")

            claude_ws, _, c_env = get_adapter("claude").build_command(self.cfg.advisors["opus"], "SYS", "TASK", "/tmp", 60, access="workspace")
            self.assertEqual(claude_ws[claude_ws.index("--permission-mode") + 1], "acceptEdits")
            self.assertNotIn("--tools", claude_ws)
            self.assertNotIn("ANTHROPIC_API_KEY", c_env)
            self.assertEqual(c_env.get("CLAUDE_CODE_DISABLE_ADVISOR_TOOL"), "1")
            claude_full, _, _ = get_adapter("claude").build_command(self.cfg.advisors["opus"], "SYS", "TASK", "/tmp", 60, access="full")
            self.assertEqual(claude_full[claude_full.index("--permission-mode") + 1], "bypassPermissions")

            agy_ws, _, _ = get_adapter("agy").build_command(self.cfg.advisors["gemini"], "SYS", "TASK", "/tmp", 60, access="workspace")
            self.assertIn("--sandbox", agy_ws)
            self.assertEqual(agy_ws[agy_ws.index("--mode") + 1], "accept-edits")
            agy_full, _, _ = get_adapter("agy").build_command(self.cfg.advisors["gemini"], "SYS", "TASK", "/tmp", 60, access="full")
            self.assertIn("--dangerously-skip-permissions", agy_full)
            self.assertNotIn("--sandbox", agy_full)
        finally:
            if old_key is None:
                os.environ.pop("ANTHROPIC_API_KEY", None)
            else:
                os.environ["ANTHROPIC_API_KEY"] = old_key

    def test_summon_run_single_writer_access_policy_and_propose_confirm_flow(self) -> None:
        # Oracle: DESIGN.md Single Writer & SPEC.md Section 6 (fanout=1, full access gated by config, propose->confirm runs codex).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            cfg_dir = tmp_path / "cfg"
            cfg_dir.mkdir()
            raw_cfg = (ROOT / "tests" / "fixtures" / "keyword-routes.toml").read_text(encoding="utf-8")
            (cfg_dir / "config.toml").write_text(
                raw_cfg.replace('# run_access = "full"', 'run_access = "full"'),
                encoding="utf-8",
            )

            args_log = tmp_path / "codex_argv.json"
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "codex").write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"open({str(args_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
                "out = sys.argv[sys.argv.index('-o') + 1]\n"
                "open(out, 'w').write('STATUS: DONE\\nSUMMARY: Clicked Export\\nCHANGES: ~/Downloads/report.csv\\nVERIFICATION: File exists\\n')\n",
                encoding="utf-8",
            )
            (fake_bin / "codex").chmod(0o755)

            env = dict(os.environ)
            env.pop("ADVISE_DEPTH", None)
            env["SUMMON_STATE_DIR"] = str(state_dir)
            env["SUMMON_CONFIG_DIR"] = str(cfg_dir)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"

            # 1. Multi-target `summon run --to opus,codex` is rejected (single-writer invariant).
            multi = subprocess.run(
                [sys.executable, BIN_SUMMON, "run", "--to", "opus,codex", "Edit files"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(multi.returncode, 2)

            # 2. Requesting `--access full` on a route without `run_access = "full"` is rejected without --force.
            denied_full = subprocess.run(
                [sys.executable, BIN_SUMMON, "run", "--topic", "infra", "--access", "full", "Restart daemon"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(denied_full.returncode, 2)

            # 3. A fanout=2 route (`plan`) collapses to a single executor under `summon run`.
            plan_prop = json.loads(
                subprocess.check_output(
                    [sys.executable, BIN_SUMMON, "--json", "run", "--caller", "codex", "--topic", "plan", "Write benchmark script"],
                    text=True, env=env,
                )
            )
            self.assertEqual(plan_prop["action"], "run")
            self.assertEqual(plan_prop["access"], "workspace")
            self.assertEqual(len(plan_prop["proposed_advisors"]), 1)

            # 4. Computer-use route with `run_access = "full"` proposes 0-token run, then confirm executes codex with danger-full-access.
            cua_prop = json.loads(
                subprocess.check_output(
                    [sys.executable, BIN_SUMMON, "--json", "run", "--caller", "claude", "--topic", "computer-use", "Export Safari table"],
                    text=True, env=env,
                )
            )
            self.assertEqual((cua_prop["action"], cua_prop["access"]), ("run", "full"))
            self.assertEqual(cua_prop["proposed_advisors"], ["codex"])
            self.assertFalse(args_log.exists(), "propose step must not invoke codex")

            # Confirming a `run` proposal with multiple targets is also rejected.
            bad_conf = subprocess.run(
                [sys.executable, BIN_SUMMON, "confirm", cua_prop["proposal_id"], "--to", "opus,codex"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(bad_conf.returncode, 2)

            conf = json.loads(
                subprocess.check_output(
                    [sys.executable, BIN_SUMMON, "--json", "confirm", cua_prop["proposal_id"]],
                    text=True, env=env,
                )
            )
            self.assertEqual((conf["action"], conf["verdict"]), ("run", "DONE"))
            recorded_argv = json.loads(args_log.read_text(encoding="utf-8"))
            self.assertEqual(recorded_argv[recorded_argv.index("-s") + 1], "danger-full-access")

            events = [json.loads(line) for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            run_rows = [e for e in events if e["kind"] == "consult" and e.get("action") == "run"]
            self.assertEqual(len(run_rows), 1)
            self.assertEqual((run_rows[0]["access"], run_rows[0]["verdict"]), ("full", "DONE"))


if __name__ == "__main__":
    unittest.main()
