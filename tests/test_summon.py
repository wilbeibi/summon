"""Contract and boundary tests for summon."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from summon.adapters import get_adapter  # noqa: E402
from summon.bundle import CallerIdentity  # noqa: E402
from summon.config import DEFAULT_CONFIG_TOML, ConfigError, load_config, parse_config  # noqa: E402
from summon.engine import ConsultRequest, execute_consultation, run_advisor  # noqa: E402
from summon.ledger import Ledger  # noqa: E402
from summon.router import RoutingContext, RoutingError, resolve_route  # noqa: E402

BIN_SUMMON = str(ROOT / "bin" / "summon")

_CALLER_ENV_KEYS = (
    "ADVISE_DEPTH",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_THREAD_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "ANTHROPIC_MODEL",
    "SUMMON_CALLER_MODEL",
)


def _clean_env(**overrides: str) -> dict[str, str]:
    env = dict(os.environ)
    for k in _CALLER_ENV_KEYS:
        env.pop(k, None)
    env.update(overrides)
    return env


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
        # Oracle: SPEC.md Section 3 against tests/fixtures/routes.toml.
        cases = [
            ("agy_caller_on_plan_gets_opus_and_codex_panel", RoutingContext(caller="agy", explicit_topic="plan"), "plan", ("opus", "codex")),
            ("claude_caller_on_plan_skips_opus_to_codex_and_gemini", RoutingContext(caller="claude", explicit_topic="plan"), "plan", ("codex", "gemini")),
            ("codex_caller_on_plan_skips_codex_to_opus_and_gemini", RoutingContext(caller="codex", explicit_topic="plan"), "plan", ("opus", "gemini")),
            ("alias_rfc_resolves_to_plan", RoutingContext(caller="codex", explicit_topic="RFC"), "plan", ("opus", "gemini")),
            ("infra_skips_opus_for_claude_caller", RoutingContext(caller="claude", explicit_topic="infra"), "infra", ("codex",)),
            ("prose_from_agy_skips_gemini_to_opus", RoutingContext(caller="agy", explicit_topic="prose"), "prose", ("opus",)),
            ("no_topic_uses_first_default_advisor", RoutingContext(caller="codex"), "default", ("opus",)),
            ("no_topic_skips_own_family_in_defaults", RoutingContext(caller="claude"), "default", ("codex",)),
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

    def test_multi_advisor_panel_prefers_distinct_runners_with_safe_fallback(self) -> None:
        cfg = parse_config(
            """\
version = 1
[defaults]
advisors = ["opus", "fable", "codex-astra", "neon"]
[advisors.opus]
runner = "claude"
model = "opus"
skip_callers = []
skip_models = ["*opus*"]
[advisors.fable]
runner = "claude"
model = "fable"
skip_callers = []
skip_models = ["*fable*"]
[advisors.codex-astra]
runner = "codex"
model = "gpt-6.3-astra"
skip_callers = ["codex"]
[advisors.neon]
runner = "agy"
model = "gemini-4-neon"
skip_callers = ["agy"]
[[routes]]
name = "panel"
advisors = ["opus", "fable", "codex-astra", "neon"]
fanout = 2
"""
        )
        # fanout > 1 prefers distinct runners: skips fable (same runner as opus) and picks codex-astra.
        panel = resolve_route(cfg, RoutingContext(caller="human", explicit_topic="panel"))
        self.assertEqual(panel.advisor_ids, ("opus", "codex-astra"))

        # Explicit --to still allows same-runner pairs when the user asks for them directly.
        explicit = resolve_route(cfg, RoutingContext(caller="human", explicit_to=("opus", "fable")))
        self.assertEqual(explicit.advisor_ids, ("opus", "fable"))

        # Safe fallback when only one runner exists in the eligible pool: still returns fanout=2.
        claude_only = parse_config(
            """\
version = 1
[defaults]
advisors = ["opus", "fable"]
[advisors.opus]
runner = "claude"
model = "opus"
[advisors.fable]
runner = "claude"
model = "fable"
[[routes]]
name = "panel"
advisors = ["opus", "fable"]
fanout = 2
"""
        )
        fallback = resolve_route(claude_only, RoutingContext(caller="human", explicit_topic="panel"))
        self.assertEqual(fallback.advisor_ids, ("opus", "fable"))

    def test_route_advisors_are_not_displaced_by_defaults_on_fanout(self) -> None:
        cfg = parse_config(
            """\
version = 1
[defaults]
advisors = ["opus", "codex-astra", "neon"]
[advisors.opus]
runner = "claude"
model = "opus"
skip_models = ["*opus*"]
[advisors.fable]
runner = "claude"
model = "fable"
skip_models = ["*fable*"]
[advisors.codex-astra]
runner = "codex"
model = "gpt-6.3-astra"
skip_callers = ["codex"]
[advisors.neon]
runner = "agy"
model = "gemini-4-neon"
skip_callers = ["agy"]
[[routes]]
name = "claude-panel"
advisors = ["opus", "fable"]
fanout = 2
"""
        )
        same_runner = resolve_route(cfg, RoutingContext(caller="human", explicit_topic="claude-panel"))
        self.assertEqual(same_runner.advisor_ids, ("opus", "fable"))
        from_codex = resolve_route(cfg, RoutingContext(caller="codex", explicit_topic="claude-panel"))
        self.assertEqual(from_codex.advisor_ids, ("opus", "fable"))

        # Spill into defaults only when a route advisor is self-excluded and the route cannot fill fanout.
        spilled = resolve_route(
            cfg, RoutingContext(caller="claude", caller_model="claude-opus-5-6", explicit_topic="claude-panel")
        )
        self.assertEqual(spilled.advisor_ids, ("fable", "codex-astra"))
        self.assertIn("opus", spilled.skipped)

    def test_skipped_lists_only_advisors_evaluated_before_fanout_is_filled(self) -> None:
        cfg = parse_config(
            """\
version = 1
[defaults]
advisors = ["opus", "codex-astra", "neon"]
[advisors.opus]
runner = "claude"
model = "opus"
skip_models = ["*opus*"]
[advisors.codex-astra]
runner = "codex"
model = "gpt-6.3-astra"
skip_callers = ["codex"]
[advisors.neon]
runner = "agy"
model = "gemini-4-neon"
skip_callers = ["agy"]
[[routes]]
name = "oracle"
advisors = ["opus", "neon", "codex-astra"]
fanout = 1
[[routes]]
name = "opus-only"
advisors = ["opus"]
fanout = 1
[[routes]]
name = "critic"
advisors = ["codex-astra", "neon", "opus"]
fanout = 2
"""
        )
        oracle = resolve_route(cfg, RoutingContext(caller="codex", explicit_topic="oracle"))
        self.assertEqual(oracle.advisor_ids, ("opus",))
        self.assertEqual(oracle.skipped, ())
        opus_only = resolve_route(cfg, RoutingContext(caller="codex", explicit_topic="opus-only"))
        self.assertEqual(opus_only.advisor_ids, ("opus",))
        self.assertEqual(opus_only.skipped, ())
        critic = resolve_route(
            cfg, RoutingContext(caller="claude", caller_model="claude-opus-5-6", explicit_topic="critic")
        )
        self.assertEqual(critic.advisor_ids, ("codex-astra", "neon"))
        self.assertEqual(critic.skipped, ())

    def test_effort_override_and_validation(self) -> None:
        cfg = parse_config(
            """\
version = 1
[defaults]
advisors = ["opus", "codex-astra"]
[advisors.opus]
runner = "claude"
model = "opus"
effort = "high"
[advisors.codex-astra]
runner = "codex"
model = "gpt-6.3-astra"
effort = "high"
[[routes]]
name = "critic"
advisors = ["codex-astra", "opus"]
fanout = 2
"""
        )
        # Advisor default when no CLI override is passed.
        r_default = resolve_route(cfg, RoutingContext(explicit_topic="critic"))
        self.assertEqual([a.effort for a in r_default.advisors], ["high", "high"])

        # CLI --effort overrides advisor default.
        r_cli = resolve_route(cfg, RoutingContext(explicit_topic="critic", effort_override="max"))
        self.assertEqual([a.effort for a in r_cli.advisors], ["max", "max"])

        with self.assertRaises(RoutingError):
            resolve_route(cfg, RoutingContext(explicit_topic="critic", effort_override="turbo"))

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
        # Oracle: DESIGN.md Invariants 1-3 (strip ANTHROPIC_API_KEY, disable nested /advisor, read-only & no_tools).
        old_key = os.environ.get("ANTHROPIC_API_KEY")
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-should-be-stripped"
        try:
            c_argv, _, c_env = get_adapter("claude").build_command(
                self.cfg.advisors["opus"], "SYS", "BUNDLE", "/tmp", 60, no_tools=True
            )
            self.assertNotIn("ANTHROPIC_API_KEY", c_env)
            self.assertEqual(c_env.get("CLAUDE_CODE_DISABLE_ADVISOR_TOOL"), "1")
            self.assertEqual(c_env.get("ADVISE_DEPTH"), "1")
            self.assertEqual(c_argv[c_argv.index("--tools") + 1], "")

            a_argv, _, _ = get_adapter("agy").build_command(
                self.cfg.advisors["gemini"], "SYS", "BUNDLE", "/tmp", 60, no_tools=True
            )
            self.assertNotIn("--mode", a_argv)
            self.assertEqual(a_argv.index("-p"), len(a_argv) - 2)
            denied = json.loads(a_argv[a_argv.index("--settings") + 1])["permissions"]["deny"]
            self.assertEqual(set(denied), {"command(*)", "write_file(/)", "read_file(/)"})

            # Effort ceilings verified on real CLIs: codex and claude accept xhigh/max; agy clamps max -> xhigh.
            max_cfg = parse_config(
                '[defaults]\nadvisors = ["astra"]\n'
                '[advisors.astra]\nrunner="codex"\nmodel="gpt-6.3-astra"\neffort="max"\n'
                '[advisors.opus]\nrunner="claude"\nmodel="opus"\neffort="xhigh"\n'
                '[advisors.opus_max]\nrunner="claude"\nmodel="opus"\neffort="max"\n'
                '[advisors.neon]\nrunner="agy"\nmodel="gemini-4-neon"\neffort="max"\n'
            )
            x_argv, _, _ = get_adapter("codex").build_command(
                max_cfg.advisors["astra"], "SYS", "BUNDLE", "/tmp", 60
            )
            self.assertEqual(x_argv[x_argv.index("--effort") + 1], "max")
            c_argv, _, _ = get_adapter("claude").build_command(
                max_cfg.advisors["opus"], "SYS", "BUNDLE", "/tmp", 60
            )
            self.assertEqual(c_argv[c_argv.index("--effort") + 1], "xhigh")
            c_max, _, _ = get_adapter("claude").build_command(
                max_cfg.advisors["opus_max"], "SYS", "BUNDLE", "/tmp", 60
            )
            self.assertEqual(c_max[c_max.index("--effort") + 1], "max")
            a_max, _, _ = get_adapter("agy").build_command(
                max_cfg.advisors["neon"], "SYS", "BUNDLE", "/tmp", 60
            )
            self.assertEqual(a_max[a_max.index("--effort") + 1], "xhigh")
        finally:
            if old_key is None:
                os.environ.pop("ANTHROPIC_API_KEY", None)
            else:
                os.environ["ANTHROPIC_API_KEY"] = old_key

    def test_codex_advisor_runs_read_only_returns_output_file_and_isolates_no_tools_cwd(self) -> None:
        # Oracle: DESIGN.md Invariant 2 & Section 5, item 2 (codex -s read-only + strip connectors/rules;
        # under no_tools, -C must point to an empty scratch directory, not the caller's repo cwd).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "repo"
            repo_dir.mkdir()
            (repo_dir / "secret.txt").write_text("repo content", encoding="utf-8")
            argv_log = tmp_path / "argv.json"
            fake_codex = tmp_path / "codex"
            fake_codex.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                f"open({str(argv_log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'cwd': os.getcwd(), 'entries': os.listdir(os.getcwd())}}))\n"
                "print('progress chatter on stdout')\n"
                "open(sys.argv[sys.argv.index('-o') + 1], 'w').write('VERDICT: RETHINK. The lock leaks.\\nFINDINGS: none')\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{tmp}:{old_path}"
            try:
                res_ro = run_advisor(self.cfg.advisors["codex"], "SYS", "BUNDLE", str(repo_dir), timeout_s=10, no_tools=False)
                seen_ro = json.loads(argv_log.read_text())
                res_nt = run_advisor(self.cfg.advisors["codex"], "SYS", "BUNDLE", str(repo_dir), timeout_s=10, no_tools=True)
                seen_nt = json.loads(argv_log.read_text())
            finally:
                os.environ["PATH"] = old_path

            self.assertEqual((res_ro.status, res_ro.verdict), ("ok", "RETHINK"), res_ro.error_message)
            self.assertEqual(res_ro.raw_output, "VERDICT: RETHINK. The lock leaks.\nFINDINGS: none")
            self.assertEqual(seen_ro["argv"][seen_ro["argv"].index("-s") + 1], "read-only")
            self.assertIn("--ignore-user-config", seen_ro["argv"])
            self.assertIn("--ignore-rules", seen_ro["argv"])
            disabled = {seen_ro["argv"][i + 1] for i, arg in enumerate(seen_ro["argv"]) if arg == "--disable"}
            self.assertEqual(disabled, {"plugins", "apps"})
            self.assertEqual(seen_ro["stdin"], "SYS\n\nBUNDLE")
            self.assertEqual(os.path.realpath(seen_ro["argv"][seen_ro["argv"].index("-C") + 1]), os.path.realpath(repo_dir))

            self.assertEqual(res_nt.status, "ok", res_nt.error_message)
            nt_c_arg = seen_nt["argv"][seen_nt["argv"].index("-C") + 1]
            self.assertNotEqual(os.path.realpath(nt_c_arg), os.path.realpath(repo_dir))
            self.assertEqual(seen_nt["entries"], [], "no_tools scratch cwd must be empty")
            self.assertFalse(Path(nt_c_arg).exists(), "scratch cwd must be removed after the advisor finishes")

    def test_timeout_kills_entire_process_group_leaving_no_orphan(self) -> None:
        # Oracle: DESIGN.md Invariant 4 (no orphan subprocesses when advisor exceeds deadline).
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

    def test_sigterm_to_summon_kills_advisor_process_group_leaving_no_orphan(self) -> None:
        # Oracle: DESIGN.md Invariant 4 (SIGTERM to summon itself must terminate active advisor process groups).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pid_file = tmp_path / "grandchild.pid"
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "claude").write_text(
                "#!/usr/bin/env python3\n"
                "import subprocess, time\n"
                "p = subprocess.Popen(['sleep', '30'])\n"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)
            cfg = tmp_path / "cfg.toml"
            cfg.write_text('[defaults]\nadvisors = ["opus"]\n[advisors.opus]\nrunner = "claude"\nmodel = "opus"\n', encoding="utf-8")
            env = _clean_env(
                HOME=tmp,
                PATH=f"{fake_bin}:/usr/bin:/bin",
                SUMMON_STATE_DIR=str(tmp_path / "state"),
            )
            proc = subprocess.Popen(
                [sys.executable, BIN_SUMMON, "--config", str(cfg), "review", "--to", "opus", "--timeout", "30", "check"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=tmp,
            )
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pid_file.exists(), "fake advisor never started")
            grandchild_pid = int(pid_file.read_text().strip())

            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 128 + signal.SIGTERM)
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(grandchild_pid, 0)


class ParallelPanelTests(unittest.TestCase):
    def test_stream_delivers_and_records_fast_answer_before_slow_advisor_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = _clean_env(PATH=f"{tmp}:/usr/bin:/bin", SUMMON_STATE_DIR=tmp, SUMMON_CONFIG_DIR=tmp)
            (root / "claude").write_text("#!/bin/sh\nwhile [ ! -f release ]; do sleep 0.05; done\necho slow\n")
            (root / "agy").write_text("#!/bin/sh\necho fast\n")
            for name in ("claude", "agy"):
                (root / name).chmod(0o755)
            cmd = [sys.executable, BIN_SUMMON, "review", "--stream", "--to", "fable,carbon", "--timeout", "5", "check"]
            invalid = subprocess.run([*cmd, "--json"], env=env, cwd=tmp, capture_output=True, text=True)
            self.assertEqual(invalid.returncode, 2)
            self.assertFalse((root / "events.jsonl").exists())
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=tmp) as proc:
                assert proc.stdout
                try:
                    self.assertIn("carbon", proc.stdout.readline())
                    self.assertEqual(proc.stdout.readline().strip(), "fast")
                    self.assertIsNone(proc.poll())
                    first = json.loads((root / "events.jsonl").read_text())
                    self.assertEqual(first["advisor"], "carbon")
                    self.assertNotIn("panel_status", first)
                finally:
                    (root / "release").touch()
                rest, err = proc.communicate(timeout=8)
                self.assertEqual(proc.returncode, 0, err)
                self.assertIn("slow", rest)
                self.assertNotIn("fast", rest)
            rows = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
            self.assertEqual([r["advisor"] for r in rows], ["carbon", "fable"])
            self.assertNotIn("panel_status", rows[0])
            self.assertEqual(rows[-1]["panel_status"], "ok")

    def test_streaming_callbacks_are_decoupled_and_stop_workers_on_error(self) -> None:
        # Oracle: SPEC.md Section 5.3 (default order is configured order; streaming delivers fast results first)
        # and DESIGN.md Invariant 4 (Python exceptions terminate active advisor process groups).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slow_pid = root / "slow.pid"
            release = root / "release"
            (root / "claude").write_text(
                f"#!{sys.executable}\nimport os, pathlib, time\n"
                f"pathlib.Path({str(slow_pid)!r}).write_text(str(os.getpid()))\n"
                f"deadline = time.monotonic() + 15\n"
                f"while not pathlib.Path({str(release)!r}).exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.05)\n"
                "print('slow')\n",
                encoding="utf-8",
            )
            (root / "agy").write_text("#!/bin/sh\necho fast\n", encoding="utf-8")
            for name in ("claude", "agy"):
                (root / name).chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{tmp}:/usr/bin:/bin"
            try:
                cfg = load_config(None)
                decision = resolve_route(cfg, RoutingContext(caller="human", explicit_to=("fable", "carbon")))
                req = ConsultRequest(
                    identity=CallerIdentity(caller="human", cwd=tmp),
                    decision=decision,
                    question="check",
                    timeout_override=15,
                )

                # on_result without on_wait still streams carbon before fable is released.
                seen: list[str] = []

                def on_fast(res: object) -> None:
                    advisor_id = getattr(res, "advisor_id")
                    seen.append(advisor_id)
                    if advisor_id == "carbon":
                        release.touch()

                execute_consultation(Ledger(root / "s1"), req, on_result=on_fast)
                self.assertEqual(seen, ["carbon", "fable"])

                # on_wait without on_result keeps configured order even when carbon finishes first.
                release.unlink()

                def release_soon(_: str) -> None:
                    pass

                (root / "claude").write_text("#!/bin/sh\nsleep 0.2\necho slow\n", encoding="utf-8")
                panel = execute_consultation(Ledger(root / "s2"), req, on_wait=release_soon)
                self.assertEqual([r.advisor_id for r in panel.results], ["fable", "carbon"])

                # A callback exception stops the slow advisor instead of waiting out its timeout.
                (root / "claude").write_text(
                    f"#!{sys.executable}\nimport os, pathlib, time\n"
                    f"pathlib.Path({str(slow_pid)!r}).write_text(str(os.getpid()))\n"
                    "time.sleep(15)\n",
                    encoding="utf-8",
                )
                slow_pid.unlink(missing_ok=True)
                def fail_pipe(_: object) -> None:
                    raise BrokenPipeError("closed")

                t0 = time.monotonic()
                with self.assertRaises(BrokenPipeError):
                    execute_consultation(Ledger(root / "s3"), req, on_result=fail_pipe)
                self.assertLess(time.monotonic() - t0, 4.0)
                if slow_pid.exists():
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int(slow_pid.read_text()), 0)
            finally:
                os.environ["PATH"] = old_path

    def test_parallel_panel_runs_concurrently_and_logs_question_and_advice(self) -> None:
        # Oracle: SPEC.md Section 5.3 (fanout-2 runs concurrently without a worst-verdict voting layer)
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

            env = _clean_env(
                SUMMON_STATE_DIR=str(state_path),
                SUMMON_CONFIG_DIR=str(cfg_dir),
                PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
            )
            run = subprocess.run(
                [BIN_SUMMON, "--json", "review", "--caller", "codex", "--topic", "plan", "--plan", str(plan_file), "Check plan"],
                capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            data = json.loads(run.stdout)
            self.assertEqual(data["status"], "ok")
            self.assertNotIn("verdict", data, "panel output must not fabricate an aggregate verdict")
            self.assertIn("PANEL (2/2 ok — opus=RETHINK, gemini=PROCEED)", data["output"])

            events = [json.loads(line) for line in (state_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([e["kind"] for e in events], ["consult", "consult"])
            self.assertEqual(events[0]["panel_id"], events[1]["panel_id"])
            by_advisor = {e["advisor"]: e for e in events}
            self.assertEqual(by_advisor["opus"]["output"], opus_text)
            self.assertEqual(by_advisor["gemini"]["output"], gemini_text)
            self.assertEqual({e["question"] for e in events}, {"Check plan"})

    def test_ctrl_c_stops_the_panel_and_keeps_the_finished_answer(self) -> None:
        # Oracle: DESIGN.md Invariant 4 (Ctrl-C kills every advisor group, including a member that ignores
        # SIGTERM) and Section 4 (one consult row per advisor call on every exit).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shutil.copy(ROOT / "tests" / "fixtures" / "routes.toml", tmp_path / "config.toml")
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            opus_pid, stubborn_pid = tmp_path / "opus.pid", tmp_path / "stubborn.pid"
            stubborn = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(20)"
            stubs = {
                "claude": f"open({str(opus_pid)!r} + '.tmp', 'w').write(str(os.getpid()))\n"
                f"os.rename({str(opus_pid)!r} + '.tmp', {str(opus_pid)!r})\n"
                "print('VERDICT: ADJUST. finished in time')\n",
                # Reports ready only once summon has collected the other advisor's answer.
                "agy": f"p = subprocess.Popen([sys.executable, '-c', {stubborn!r}], stdout=subprocess.PIPE)\n"
                "p.stdout.readline()\n"
                f"while not os.path.exists({str(opus_pid)!r}): time.sleep(0.02)\n"
                "try:\n"
                f"    while True: os.kill(int(open({str(opus_pid)!r}).read()), 0); time.sleep(0.02)\n"
                "except ProcessLookupError: pass\n"
                f"open({str(stubborn_pid)!r} + '.tmp', 'w').write(str(p.pid))\n"
                f"os.rename({str(stubborn_pid)!r} + '.tmp', {str(stubborn_pid)!r})\n"
                "time.sleep(20)\n",
            }
            for name, body in stubs.items():
                (fake_bin / name).write_text(f"#!{sys.executable}\nimport os, subprocess, sys, time\n{body}", encoding="utf-8")
                (fake_bin / name).chmod(0o755)
            env = _clean_env(
                HOME=tmp, PATH=f"{fake_bin}:/usr/bin:/bin", SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=str(tmp_path / "state")
            )
            proc = subprocess.Popen(
                [sys.executable, BIN_SUMMON, "review", "--to", "opus,gemini", "--timeout", "15", "check"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=tmp,
                # A suite run as a shell background job would otherwise hand down an ignored SIGINT.
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
            )
            deadline = time.monotonic() + 10.0
            while not stubborn_pid.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(stubborn_pid.exists(), "fake advisors never got ready")

            proc.send_signal(signal.SIGINT)
            try:
                stdout, stderr = proc.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                self.fail("summon kept waiting for the panel after Ctrl-C")
            self.assertEqual(proc.returncode, 128 + signal.SIGINT, stderr)
            self.assertIn("finished in time", stdout)
            rows = [json.loads(ln) for ln in (tmp_path / "state" / "events.jsonl").read_text().splitlines()]
            self.assertEqual([(r["advisor"], r["status"]) for r in rows], [("opus", "ok"), ("gemini", "error")])
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(stubborn_pid.read_text()), 0)

    def test_an_answer_without_a_verdict_line_is_never_given_one(self) -> None:
        # Oracle: SPEC.md Section 5.3 (no VERDICT line -> verdict null, status ok, text still printed).
        quota = "Error: RESOURCE_EXHAUSTED: quota exhausted"
        proceed = "VERDICT: PROCEED. Nothing blocks."
        cases = [
            ("opus", quota, "", "opus=none"),
            ("opus,gemini", quota, proceed, "opus=none, gemini=PROCEED"),
            ("opus,gemini", quota, quota, "opus=none, gemini=none"),
        ]
        for targets, claude_text, agy_text, want_label in cases:
            with self.subTest(targets=targets, agy=agy_text), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                for name, text in (("claude", claude_text), ("agy", agy_text)):
                    (tmp_path / name).write_text(f"#!/bin/sh\necho '{text}'\n", encoding="utf-8")
                    (tmp_path / name).chmod(0o755)
                env = _clean_env(
                    HOME=tmp,
                    PATH=f"{tmp}:/usr/bin:/bin",
                    SUMMON_STATE_DIR=str(tmp_path / "state"),
                )
                argv = [sys.executable, BIN_SUMMON, "--config", str(ROOT / "tests" / "fixtures" / "routes.toml")]
                run = subprocess.run(
                    [*argv, "review", "--to", targets, "check"], capture_output=True, text=True, env=env, cwd=tmp
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn(want_label, run.stderr + run.stdout)
                self.assertIn(quota, run.stdout)
                rows = [json.loads(line) for line in (tmp_path / "state" / "events.jsonl").read_text().splitlines()]
                self.assertEqual((rows[0]["advisor"], rows[0]["status"], rows[0]["verdict"]), ("opus", "ok", None))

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
            (fake_bin / "claude").write_text(
                f"#!/bin/sh\n{shlex.join(git)} commit -q --allow-empty -m later\necho 'VERDICT: PROCEED'\n",
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)
            env = _clean_env(
                HOME=str(tmp_path),
                PATH=f"{fake_bin}:/usr/bin:/bin",
                SUMMON_CONFIG_DIR=str(tmp_path / "empty_cfg"),
                SUMMON_STATE_DIR=str(tmp_path / "state"),
            )
            preview = [sys.executable, BIN_SUMMON, "review", "--dry-run", "--to", "carbon", "--cwd", str(repo)]
            self.assertIn(reviewed, subprocess.check_output([*preview, "check"], text=True, env=env))
            self.assertNotIn(reviewed, subprocess.check_output([*preview, "--no-tools", "check"], text=True, env=env))
            mixed = json.loads(
                subprocess.check_output(
                    [sys.executable, BIN_SUMMON, "review", "--dry-run", "--json", "--to", "fable,carbon", "--cwd", str(repo), "check"],
                    text=True,
                    env=env,
                )
            )
            self.assertNotIn("Do not open .git", mixed["contract"])
            self.assertIn(reviewed, mixed["advisor_notes"]["carbon"])
            self.assertNotIn("fable", mixed["advisor_notes"])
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


class CliAndDoctorBoundaryTests(unittest.TestCase):
    def test_grok_x_tools_require_opt_in_and_respect_no_tools(self) -> None:
        cases = (
            (("--to", "grok"), False),
            (("--to", "grok", "--with-tools"), True),
            (("--topic", "twitter"), True),
            (("--topic", "x", "--no-tools", "--with-tools"), False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.toml").write_text(
                'version = 1\n[defaults]\nadvisors = ["grok"]\n'
                '[advisors.grok]\nrunner = "grok"\nmodel = "grok-4.7"\n'
                '[[routes]]\nname = "x"\naliases = ["twitter"]\nadvisors = ["grok"]\n',
                encoding="utf-8",
            )
            capture = root / "grok-args.json"
            grok = root / "grok"
            grok.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                f"with open({str(capture)!r}, 'w') as file:\n"
                "    json.dump({'argv': sys.argv, 'cwd': os.getcwd()}, file)\n"
                "print('VERDICT: PROCEED')\n",
                encoding="utf-8",
            )
            grok.chmod(0o755)
            env = _clean_env(
                HOME=tmp, PATH=f"{tmp}:/usr/bin:/bin", SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=str(root / "state"),
            )
            for flags, x_tools in cases:
                with self.subTest(flags=flags):
                    run = subprocess.run(
                        [sys.executable, BIN_SUMMON, "review", *flags, "Check X"],
                        capture_output=True, text=True, env=env, cwd=tmp, timeout=10,
                    )
                    self.assertEqual(run.returncode, 0, run.stderr)
                    call = json.loads(capture.read_text(encoding="utf-8"))
                    argv = call["argv"]
                    self.assertEqual(argv[argv.index("--tools") + 1], "x_search")
                    denied = argv[argv.index("--disallowed-tools") + 1].split(",")
                    self.assertEqual("x_search" not in denied, x_tools)
                    self.assertNotEqual(Path(call["cwd"]).resolve(), root.resolve())

    def test_empty_request_is_rejected(self) -> None:
        # Oracle: SPEC.md Section 5.1 (a review with neither a question nor --plan exits 2).
        with tempfile.TemporaryDirectory() as tmp:
            env = _clean_env(HOME=tmp, SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=str(Path(tmp) / "state"))
            empty = subprocess.run(
                [sys.executable, BIN_SUMMON, "review", "--dry-run"],
                capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(empty.returncode, 2)

    def test_advisor_gets_the_whole_plan_or_is_never_called(self) -> None:
        # Oracle: SPEC.md Section 5.1 (size limit in UTF-8 bytes: 800,000 for claude/codex, 120,000 for agy;
        # over any selected advisor's limit exits 2 before any call or ledger row; never truncated).
        # claude and codex must get it on stdin: Linux rejects a single argument of 128 KiB or more.
        cases = (
            # targets, plan body, advisors named as too small (empty: the review runs)
            ("opus", "x" * 790_000, ()),
            ("codex", "x" * 790_000, ()),
            ("gemini", "x" * 110_000, ()),
            ("opus", "x" * 800_000, ("opus",)),
            ("codex", "x" * 800_000, ("codex",)),
            ("gemini", "x" * 120_000, ("gemini",)),
            ("gemini", "\u5b57" * 40_000, ("gemini",)),
            ("opus,gemini", "x" * 150_000, ("gemini",)),
        )
        for targets, body, too_small in cases:
            with self.subTest(to=targets, chars=len(body)), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                shutil.copy(ROOT / "tests" / "fixtures" / "routes.toml", tmp_path / "config.toml")
                fake_bin = tmp_path / "bin"
                fake_bin.mkdir()
                received = tmp_path / "received.txt"
                for name in ("claude", "codex", "agy"):
                    (fake_bin / name).write_text(
                        f"#!{sys.executable}\n"
                        "import sys, time\n"
                        "time.sleep(0.5)  # a CLI that starts slowly must still get all of it\n"
                        f"text = ' '.join(sys.argv) if {name!r} == 'agy' else sys.stdin.read()\n"
                        f"open({str(received)!r}, 'a', encoding='utf-8').write(text)\n"
                        "print('VERDICT: PROCEED')\n",
                        encoding="utf-8",
                    )
                    (fake_bin / name).chmod(0o755)
                plan = tmp_path / "change.diff"
                plan.write_text(f"HEAD-MARK{body}TAIL-MARK", encoding="utf-8")
                env = _clean_env(
                    HOME=tmp, PATH=f"{fake_bin}:/usr/bin:/bin", SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=str(tmp_path / "state")
                )
                run = subprocess.run(
                    [sys.executable, BIN_SUMMON, "review", "--to", targets, "--plan", str(plan), "Check it"],
                    capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, cwd=tmp,
                )
                if too_small:
                    self.assertEqual(run.returncode, 2, run.stderr)
                    named = tuple(a for a in targets.split(",") if f"{a} (limit" in run.stderr)
                    self.assertEqual(named, too_small, run.stderr)
                    self.assertFalse(received.exists(), "an advisor was called with an oversized prompt")
                    self.assertFalse((tmp_path / "state" / "events.jsonl").exists())
                else:
                    self.assertEqual(run.returncode, 0, run.stderr)
                    whole = f"HEAD-MARK{body}TAIL-MARK" in received.read_text(encoding="utf-8")
                    self.assertTrue(whole, "the advisor did not receive the whole plan")

    def test_cli_global_flags_recursion_guard_and_ambient_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(ROOT / "tests" / "fixtures" / "routes.toml", Path(tmp) / "config.toml")
            env = _clean_env(SUMMON_STATE_DIR=tmp, SUMMON_CONFIG_DIR=tmp)

            # Global flags before and after the subcommand produce identical output.
            r1 = subprocess.run(
                [BIN_SUMMON, "--json", "review", "--dry-run", "--caller", "agy", "--topic", "cua", "Focus Safari"],
                capture_output=True, text=True, env=env, check=True,
            )
            r2 = subprocess.run(
                [BIN_SUMMON, "review", "--dry-run", "--caller", "agy", "--topic", "cua", "Focus Safari", "--json"],
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertEqual(json.loads(r1.stdout), json.loads(r2.stdout))
            self.assertEqual(json.loads(r1.stdout)["advisors"], ["codex"])

            # Recursion fence exits 0 without invoking the advisor binary.
            fake_claude = Path(tmp) / "claude"
            fake_claude.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            fake_claude.chmod(0o755)
            env_rec = {**env, "ADVISE_DEPTH": "1", "PATH": f"{tmp}:{env.get('PATH', '')}"}
            rec = subprocess.run([BIN_SUMMON, "review", "--topic", "infra", "Skip me"], capture_output=True, text=True, env=env_rec)
            self.assertEqual(rec.returncode, 0)
            self.assertIn("ADVISE_DEPTH", rec.stderr)

            # Ambient agy session must not leak into an explicit claude caller.
            env_bleed = {**env, "ANTIGRAVITY_CONVERSATION_ID": "ambient-agy-id"}
            r_iso = subprocess.run(
                [BIN_SUMMON, "--json", "review", "--dry-run", "--caller", "claude", "--topic", "prose", "Polish README"],
                capture_output=True, text=True, env=env_bleed, check=True,
            )
            got_iso = json.loads(r_iso.stdout)
            self.assertEqual((got_iso["caller"], got_iso["session_id"], got_iso["advisors"]), ("claude", "", ["gemini"]))

    def test_legacy_hook_stub_is_fail_open_even_when_config_is_broken(self) -> None:
        # Compatibility: existing Stop hooks in user harness configs must keep exiting 0 until unregistered.
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.toml").write_text("[defaults\n", encoding="utf-8")
            env = _clean_env(SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=str(Path(tmp) / "state"))
            for harness, want_out in (("claude", ""), ("codex", ""), ("agy", '{"decision": "allow"}')):
                with self.subTest(harness=harness):
                    hook = subprocess.run(
                        [BIN_SUMMON, "hook", "stop", "--harness", harness],
                        input='{"session_id": "s"}', capture_output=True, text=True, env=env,
                    )
                    self.assertEqual(hook.returncode, 0, hook.stderr)
                    self.assertEqual(hook.stdout.strip(), want_out)
            routes = subprocess.run([BIN_SUMMON, "routes"], capture_output=True, text=True, env=env)
            self.assertEqual(routes.returncode, 2, "other commands still report the broken config")

    def test_built_in_roles_route_by_topic_and_exclude_by_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = _clean_env(SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=tmp)
            cases = [
                ("claude", ["--topic", "oracle", "--model-hint", "claude-sonnet-5-6"], ["opus"], {"opus": "high"}),
                ("claude", ["--topic", "plan", "--model-hint", "claude-opus-5-6"], ["neon"], {"neon": "xhigh"}),
                ("claude", ["--topic", "debug", "--model-hint", "claude-opus-5-6"], ["neon"], {"neon": "xhigh"}),
                ("claude", ["--topic", "review", "--model-hint", "claude-opus-5-6"], ["neon"], {"neon": "xhigh"}),
                ("claude", ["--topic", "adversarial", "--model-hint", "claude-opus-5-6"], ["codex-astra", "neon"], {"codex-astra": "high", "neon": "xhigh"}),
                ("claude", ["--topic", "prose", "--model-hint", "claude-opus-5-6"], ["carbon"], {"carbon": "high"}),
                ("codex", ["--topic", "oracle"], ["opus"], {"opus": "high"}),
                ("codex", ["--topic", "review"], ["neon"], {"neon": "xhigh"}),
                ("codex", ["--topic", "critic"], ["neon", "opus"], {"neon": "xhigh", "opus": "high"}),
                ("agy", ["--topic", "oracle"], ["opus"], {"opus": "high"}),
                ("agy", ["--topic", "review"], ["codex-astra"], {"codex-astra": "high"}),
                ("agy", ["--topic", "critic"], ["codex-astra", "opus"], {"codex-astra": "high", "opus": "high"}),
                ("agy", ["--topic", "prose"], ["opus"], {"opus": "high"}),
                ("agy", ["--topic", "cua"], ["opus"], {"opus": "high"}),
                ("codex", ["--topic", "critic", "--effort", "xhigh"], ["neon", "opus"], {"neon": "xhigh", "opus": "xhigh"}),
                ("codex", ["--topic", "critic", "--effort", "max"], ["neon", "opus"], {"neon": "xhigh", "opus": "max"}),
            ]
            for caller, flags, want_advisors, want_efforts in cases:
                with self.subTest(caller=caller, flags=flags):
                    run = subprocess.run(
                        [sys.executable, BIN_SUMMON, "--json", "review", "--dry-run", "--caller", caller, *flags, "x"],
                        capture_output=True, text=True, env=env, check=True,
                    )
                    got = json.loads(run.stdout)
                    self.assertEqual(got["advisors"], want_advisors)
                    self.assertEqual(got["efforts"], want_efforts)

    def test_caller_model_env_detection_and_self_fallback_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # CLAUDECODE + ANTHROPIC_MODEL auto-excludes opus on oracle without passing --model-hint.
            env_claude = _clean_env(
                SUMMON_CONFIG_DIR=tmp,
                SUMMON_STATE_DIR=tmp,
                CLAUDECODE="1",
                ANTHROPIC_MODEL="claude-opus-5-6",
            )
            auto = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "review", "--dry-run", "--topic", "oracle", "check"],
                capture_output=True, text=True, env=env_claude, check=True,
            )
            got_auto = json.loads(auto.stdout)
            self.assertEqual((got_auto["caller"], got_auto["caller_model"], got_auto["advisors"]), ("claude", "claude-opus-5-6", ["neon"]))
            self.assertNotIn("did not report --model-hint", auto.stderr)

            # SUMMON_CALLER_MODEL works as an explicit fallback when runner env has no model var.
            env_summon = _clean_env(
                SUMMON_CONFIG_DIR=tmp,
                SUMMON_STATE_DIR=tmp,
                CLAUDECODE="1",
                SUMMON_CALLER_MODEL="claude-opus-5-6",
            )
            fallback_env = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "review", "--dry-run", "--topic", "oracle", "check"],
                capture_output=True, text=True, env=env_summon, check=True,
            )
            self.assertEqual(json.loads(fallback_env.stdout)["advisors"], ["neon"])

            # SUMMON_CALLER_MODEL applies with explicit --caller even outside Claude Code, and beats ANTHROPIC_MODEL.
            env_outside = _clean_env(
                SUMMON_CONFIG_DIR=tmp,
                SUMMON_STATE_DIR=tmp,
                SUMMON_CALLER_MODEL="claude-opus-5-6",
            )
            outside = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "review", "--dry-run", "--caller", "claude", "--topic", "oracle", "check"],
                capture_output=True, text=True, env=env_outside, check=True,
            )
            got_outside = json.loads(outside.stdout)
            self.assertEqual((got_outside["caller"], got_outside["caller_model"], got_outside["advisors"]), ("claude", "claude-opus-5-6", ["neon"]))

            env_override = _clean_env(
                SUMMON_CONFIG_DIR=tmp,
                SUMMON_STATE_DIR=tmp,
                CLAUDECODE="1",
                ANTHROPIC_MODEL="claude-opus-5-6",
                SUMMON_CALLER_MODEL="claude-sonnet-5-6",
            )
            overridden = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "review", "--dry-run", "--topic", "oracle", "check"],
                capture_output=True, text=True, env=env_override, check=True,
            )
            got_override = json.loads(overridden.stdout)
            self.assertEqual((got_override["caller_model"], got_override["advisors"]), ("claude-sonnet-5-6", ["opus"]))

            hinted = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "review", "--dry-run", "--topic", "oracle", "--model-hint", "claude-opus-5-6", "check"],
                capture_output=True, text=True, env=env_override, check=True,
            )
            self.assertEqual(json.loads(hinted.stdout)["advisors"], ["neon"])

            # Missing --model-hint and no env model emits a stderr note when skip_models cannot be checked.
            env_claude_no_model = _clean_env(SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=tmp, CLAUDECODE="1")
            no_hint = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "review", "--dry-run", "--topic", "oracle", "check"],
                capture_output=True, text=True, env=env_claude_no_model, check=True,
            )
            self.assertEqual(json.loads(no_hint.stdout)["advisors"], ["opus"])
            self.assertIn("did not report --model-hint", no_hint.stderr)

            # Self-fallback warns on stderr when every candidate excludes the caller.
            only_codex = Path(tmp) / "only_codex.toml"
            only_codex.write_text(
                '[defaults]\nadvisors = ["codex"]\n[advisors.codex]\nrunner = "codex"\nmodel = "gpt-6.3-astra"\nskip_callers = ["codex"]\n',
                encoding="utf-8",
            )
            fb = subprocess.run(
                [sys.executable, BIN_SUMMON, "--config", str(only_codex), "--json", "review", "--dry-run", "--caller", "codex", "check"],
                capture_output=True, text=True, env=_clean_env(SUMMON_STATE_DIR=tmp), check=True,
            )
            self.assertEqual(json.loads(fb.stdout)["advisors"], ["codex"])
            self.assertIn("all candidate advisors excluded caller=codex", fb.stderr)

    def test_example_config_spells_out_the_built_in_defaults(self) -> None:
        example = load_config(ROOT / "config.example.toml")
        defaults = parse_config(DEFAULT_CONFIG_TOML, source_path=None)
        self.assertEqual(example.advisors, defaults.advisors)
        self.assertEqual(example.routes, defaults.routes)
        self.assertEqual(example.default_advisors, defaults.default_advisors)
        self.assertEqual(example.default_timeout_seconds, defaults.default_timeout_seconds)

    def test_legacy_config_keys_load_and_are_ignored(self) -> None:
        legacy = """\
[defaults]
advisors = ["opus"]
[stop_hook]
min_edited_files = 2
[approval]
mode = "propose"
[budget]
max_calls_per_hour = 12
[classifier]
mode = "jev"
[stop_gate]
enabled = true
[advisors.opus]
runner = "claude"
model = "opus"
max_calls_per_5h = 10
run_access = "full"
[[routes]]
name = "plan"
advisors = ["opus"]
callers = ["agy"]
keywords = ["ablation"]
"""
        cfg = parse_config(legacy)
        self.assertEqual([r.name for r in cfg.routes], ["plan"])
        got = resolve_route(cfg, RoutingContext(caller="codex"))
        self.assertEqual((got.route_name, got.advisor_ids), ("default", ("opus",)))

    def test_doctor_checks_configured_runners_only_and_fails_missing_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "claude").write_text(
                '#!/bin/sh\nprintf \'{"loggedIn": true, "authMethod": "oauth", "subscriptionType": "max"}\\n\'\n',
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)
            cfg_claude = tmp_path / "claude_only.toml"
            cfg_claude.write_text('[defaults]\nadvisors = ["opus"]\n[advisors.opus]\nrunner = "claude"\nmodel = "opus"\n', encoding="utf-8")
            cfg_missing_agy = tmp_path / "missing_agy.toml"
            cfg_missing_agy.write_text('[defaults]\nadvisors = ["gemini"]\n[advisors.gemini]\nrunner = "agy"\nmodel = "gemini-4-carbon"\n', encoding="utf-8")
            env = _clean_env(
                HOME=str(tmp_path),
                PATH=f"{fake_bin}:/usr/bin:/bin",
                SUMMON_CONFIG_DIR=str(tmp_path / "empty_cfg"),
                SUMMON_STATE_DIR=str(tmp_path / "state"),
                SUMMON_NO_UPDATE_CHECK="1",
            )
            ok_run = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "--config", str(cfg_claude), "doctor"],
                capture_output=True, text=True, env=env,
            )
            ok_data = json.loads(ok_run.stdout)
            check_names = {c["check"] for c in ok_data["checks"]}
            self.assertEqual(ok_run.returncode, 0, ok_data)
            self.assertIn("claude_auth", check_names)
            self.assertNotIn("codex_bin", check_names)
            self.assertNotIn("agy_bin", check_names)

            fail_run = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "--config", str(cfg_missing_agy), "doctor"],
                capture_output=True, text=True, env=env,
            )
            fail_data = json.loads(fail_run.stdout)
            self.assertEqual(fail_run.returncode, 1, fail_data)
            self.assertFalse(next(c for c in fail_data["checks"] if c["check"] == "agy_bin")["ok"])

    def test_doctor_fails_an_agy_model_that_agy_does_not_offer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "agy").write_text(
                "#!/bin/sh\necho 'Fetching available models...'\nprintf 'gemini-4-carbon-high\\tGemini 4 Carbon (High)\\n'\n",
                encoding="utf-8",
            )
            (fake_bin / "agy").chmod(0o755)
            env = _clean_env(
                HOME=str(tmp_path),
                PATH=f"{fake_bin}:/usr/bin:/bin",
                SUMMON_STATE_DIR=str(tmp_path / "state"),
                SUMMON_NO_UPDATE_CHECK="1",
            )
            for model, want_ok in (("gemini-4-carbon", True), ("gemini-4-carbon-high", True), ("gemini-2.5-pro", False)):
                with self.subTest(model=model):
                    cfg = tmp_path / "agy.toml"
                    cfg.write_text(f'[defaults]\nadvisors = ["a"]\n[advisors.a]\nrunner = "agy"\nmodel = "{model}"\n', encoding="utf-8")
                    run = subprocess.run(
                        [sys.executable, BIN_SUMMON, "--json", "--config", str(cfg), "doctor"],
                        capture_output=True, text=True, env=env,
                    )
                    checks = {c["check"]: c for c in json.loads(run.stdout)["checks"]}
                    self.assertEqual(checks["agy_models"]["ok"], want_ok, checks["agy_models"])
                    self.assertEqual(run.returncode, 0 if want_ok else 1)

            neon_cfg = tmp_path / "neon.toml"
            neon_cfg.write_text(
                '[defaults]\nadvisors = ["neon"]\n[advisors.neon]\nrunner = "agy"\nmodel = "gemini-4-neon"\neffort = "xhigh"\n',
                encoding="utf-8",
            )
            (fake_bin / "agy").write_text(
                "#!/bin/sh\nprintf 'gemini-4-neon-high\\tGemini 4 Neon (High)\\n'\n",
                encoding="utf-8",
            )
            missing_tier = subprocess.run(
                [sys.executable, BIN_SUMMON, "--json", "--config", str(neon_cfg), "doctor"],
                capture_output=True, text=True, env=env,
            )
            neon_check = {c["check"]: c for c in json.loads(missing_tier.stdout)["checks"]}["agy_models"]
            self.assertFalse(neon_check["ok"], neon_check)
            self.assertIn("gemini-4-neon@xhigh", neon_check["detail"])
            self.assertEqual(missing_tier.returncode, 1)

    def test_doctor_fails_when_agy_is_signed_out(self) -> None:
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
                    f"#!/bin/sh\nif [ \"$1\" = usage ]; then {usage_reply}; exit; fi\nprintf 'm-high\\tM (High)\\n'\n",
                    encoding="utf-8",
                )
                (tmp_path / "agy").chmod(0o755)
                cfg = tmp_path / "agy.toml"
                cfg.write_text('[defaults]\nadvisors = ["a"]\n[advisors.a]\nrunner = "agy"\nmodel = "m"\n', encoding="utf-8")
                run = subprocess.run(
                    [sys.executable, BIN_SUMMON, "--json", "--config", str(cfg), "doctor"],
                    capture_output=True, text=True,
                    env=_clean_env(HOME=tmp, PATH=f"{tmp}:/usr/bin:/bin", SUMMON_NO_UPDATE_CHECK="1"),
                )
                checks = {c["check"]: c for c in json.loads(run.stdout)["checks"]}
                self.assertEqual(checks["agy_auth"]["ok"], want_ok, checks["agy_auth"])
                self.assertIn(want_detail, checks["agy_auth"]["detail"])
                self.assertEqual(run.returncode, 0 if want_ok else 1)

    def test_single_advisor_timeout_reports_reason_not_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            (fake_bin / "claude").write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
            (fake_bin / "claude").chmod(0o755)
            cfg = tmp_path / "cfg.toml"
            cfg.write_text('[defaults]\nadvisors = ["opus"]\n[advisors.opus]\nrunner = "claude"\nmodel = "opus"\n', encoding="utf-8")
            env = _clean_env(
                HOME=str(tmp_path),
                PATH=f"{fake_bin}:/usr/bin:/bin",
                SUMMON_CONFIG_DIR=str(tmp_path / "empty_cfg"),
                SUMMON_STATE_DIR=str(tmp_path / "state"),
            )
            run = subprocess.run(
                [sys.executable, BIN_SUMMON, "--config", str(cfg), "review", "--to", "opus", "--timeout", "1", "check"],
                capture_output=True, text=True, env=env, cwd=tmp,
            )
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn("timed out", run.stderr)
            self.assertIn("--timeout", run.stderr)
            self.assertNotIn("summon doctor", run.stderr)

    def test_a_failed_advisor_reports_the_end_of_its_error_output(self) -> None:
        # Regression: codex prints a banner and the prompt before its error, so keeping the start of
        # stderr hid "You've hit your usage limit" from the user and the ledger.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shutil.copy(ROOT / "tests" / "fixtures" / "routes.toml", tmp_path / "config.toml")
            fake_codex = tmp_path / "bin" / "codex"
            fake_codex.parent.mkdir()
            fake_codex.write_text(
                f"#!{sys.executable}\nimport sys\n"
                "sys.exit('OpenAI Codex banner\\n' + 'prompt line\\n' * 500 + 'ERROR: usage limit reached')\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)
            env = _clean_env(
                HOME=tmp, PATH=f"{fake_codex.parent}:/usr/bin:/bin", SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=str(tmp_path / "state")
            )
            run = subprocess.run(
                [sys.executable, BIN_SUMMON, "review", "--to", "codex", "check"],
                capture_output=True, text=True, env=env, cwd=tmp, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn("ERROR: usage limit reached", run.stderr)
            self.assertIn("retry window", run.stderr)
            self.assertNotIn("summon doctor", run.stderr)
            row = json.loads((tmp_path / "state" / "events.jsonl").read_text())
            self.assertIn("ERROR: usage limit reached", row["error_message"])
            missing = subprocess.run(
                [sys.executable, BIN_SUMMON, "review", "--to", "opus", "check"],
                capture_output=True, text=True,
                env=_clean_env(HOME=tmp, PATH="/usr/bin:/bin", SUMMON_CONFIG_DIR=tmp, SUMMON_STATE_DIR=str(tmp_path / "state")),
                cwd=tmp, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(missing.returncode, 1, missing.stderr)
            self.assertIn("summon doctor", missing.stderr)


class FailureCollectionTests(unittest.TestCase):
    def test_log_distinguishes_runner_errors_from_advice_quality(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = _clean_env(SUMMON_STATE_DIR=tmp, SUMMON_CONFIG_DIR=tmp)
            ledger = Ledger(Path(tmp))
            for i, (route, adv, model, effort, status, ms) in enumerate(
                (
                    ("critic", "codex-astra", "gpt-6.3-astra", "xhigh", "error", 0),
                    ("critic", "codex-astra", "gpt-6.3-astra", "xhigh", "ok", 100),
                    ("critic", "codex-astra", "gpt-6.3-astra", "xhigh", "timeout", 200),
                    ("critic", "codex-astra", "gpt-6.3-astra", "xhigh", "ok", 301),
                    ("critic", "codex-astra", "gpt-6.3-astra", "xhigh", "ok", 500),
                    ("oracle", "opus", "opus", "high", "ok", 400),
                )
            ):
                ledger.append(
                    {
                        "kind": "consult",
                        "route": route,
                        "advisor": adv,
                        "advisor_model": model,
                        "advisor_effort": effort,
                        "advice_id": str(i),
                        "status": status,
                        "duration_ms": ms,
                    }
                )
            # Re-rating advice 1 from noise -> useful verifies newest rating wins.
            ledger.record_rating("1", "noise")
            ledger.record_rating("1", "useful")
            ledger.record_rating("3", "noise")
            # Advice 4 and 5 stay unrated.
            cmd = [sys.executable, BIN_SUMMON, "log", "--json"]
            errors = json.loads(subprocess.check_output([*cmd, "--errors", "-n", "1"], env=env))
            self.assertEqual([r["advice_id"] for r in errors], ["2"])
            stats = json.loads(subprocess.check_output([*cmd, "--stats"], env=env))
            # Backward-compatible dict[advisor_id, ...] top-level schema with additive useful/noise/breakdown.
            self.assertEqual(
                stats["codex-astra"],
                {
                    "ok": 3,
                    "error": 1,
                    "timeout": 1,
                    "median_ms": 301,
                    "useful": 1,
                    "noise": 1,
                    "unrated": 1,
                    "useful_rate": 0.5,
                    "breakdown": [
                        {
                            "route": "critic",
                            "model": "gpt-6.3-astra",
                            "effort": "xhigh",
                            "ok": 3,
                            "error": 1,
                            "timeout": 1,
                            "median_ms": 301,
                            "useful": 1,
                            "noise": 1,
                            "unrated": 1,
                            "useful_rate": 0.5,
                        }
                    ],
                },
            )
            self.assertEqual(stats["opus"]["ok"], 1)
            self.assertIsNone(stats["opus"]["useful_rate"])
            self.assertIs(type(stats["codex-astra"]["median_ms"]), int)

            # Text output renders advisor summary, indented route/model@effort breakdown, and useful%.
            table = subprocess.check_output([sys.executable, BIN_SUMMON, "log", "--stats"], env=env, text=True)
            self.assertIn("useful%", table)
            self.assertIn("gpt-6.3-astra@xhigh", table)
            self.assertIn("50%", table)

    def test_consult_records_effective_effort_in_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture_script = (
                "#!/bin/sh\n"
                "prev=''\n"
                "for arg in \"$@\"; do\n"
                "  if [ \"$prev\" = '--effort' ]; then printf '%s' \"$arg\" > \"$SUMMON_TEST_EFFORT_FILE\"; fi\n"
                "  prev=\"$arg\"\n"
                "done\n"
                "echo 'VERDICT: PROCEED. Looks clean.'\n"
            )
            for name in ("claude", "agy"):
                fake = root / name
                fake.write_text(capture_script, encoding="utf-8")
                fake.chmod(0o755)

            for advisor, requested, want in (("opus", "max", "max"), ("neon", "max", "xhigh")):
                with self.subTest(advisor=advisor, requested=requested):
                    effort_file = root / f"{advisor}.effort"
                    env = _clean_env(
                        PATH=f"{tmp}:/usr/bin:/bin",
                        SUMMON_STATE_DIR=tmp,
                        SUMMON_CONFIG_DIR=tmp,
                        SUMMON_TEST_EFFORT_FILE=str(effort_file),
                    )
                    run = subprocess.run(
                        [sys.executable, BIN_SUMMON, "review", "--to", advisor, "--effort", requested, "check"],
                        capture_output=True, text=True, env=env, cwd=tmp, stdin=subprocess.DEVNULL,
                    )
                    self.assertEqual(run.returncode, 0, run.stderr)
                    rows = [json.loads(line) for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(effort_file.read_text(encoding="utf-8"), want)
                    self.assertEqual(rows[-1]["advisor_effort"], want)

    def test_rate_and_miss_feed_the_failure_report(self) -> None:
        # Oracle: SPEC.md Section 4 (failure report = advice whose newest rating is noise + recorded misses;
        # historical rows from removed features stay readable and gate rows stay hidden).
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            ledger = Ledger(state)
            for row in (
                {"kind": "proposal", "proposal_id": "prop_old", "at": "2026-12-01T00:00:00Z"},
                {"kind": "gate", "session_id": "s-old", "triggered": True, "reason": "tail_failures=1", "at": "2026-12-01T00:00:02Z"},
                {"kind": "consult", "advice_id": "adv_noise", "session_id": "s-c", "advisor": "fable", "route": "oracle",
                 "question": "Is the lock safe?", "output": "VERDICT: RETHINK", "at": "2026-12-19T00:00:00Z"},
                {"kind": "consult", "advice_id": "adv_fixed", "session_id": "s-c", "advisor": "carbon", "route": "critic",
                 "question": "Is the lock safe?", "output": "VERDICT: ADJUST", "at": "2026-12-19T00:00:00Z"},
            ):
                ledger.append(row)

            env = _clean_env(SUMMON_STATE_DIR=str(state), SUMMON_CONFIG_DIR=tmp, CODEX_THREAD_ID="s-miss")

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
            plain = summon("log", "-n", "50")
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertIn("prop_old", plain.stdout)
            self.assertNotIn("tail_failures", plain.stdout, "historical gate rows stay hidden")


if __name__ == "__main__":
    unittest.main()
