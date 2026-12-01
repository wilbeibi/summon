"""Contract and boundary tests for advise."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from advise.bundle import (  # noqa: E402
    collect_git_summary,
    detect_caller_from_env,
    parse_catchup_markdown,
)
from advise.config import ConfigError, load_config, parse_config  # noqa: E402
from advise.hook import handle_stop_hook, should_trigger_stop_review  # noqa: E402
from advise.router import RoutingContext, RoutingError, resolve_route  # noqa: E402
from advise.runners import build_headless_command, run_headless_advisor  # noqa: E402

BIN_ADVISE = str(ROOT / "bin" / "advise")


class RoutingContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "config.example.toml")

    def test_task_domain_routing_and_self_exclusion_table(self) -> None:
        # Oracle: SPEC.md Section 2 & 3 (user goal: computer-use->codex, infra->fable, prose->gemini, with self-exclusion).
        cases = [
            (
                "agy_computer_use_by_tool",
                RoutingContext(caller="agy", tools_used=("browser_click",), prompt_text="click login"),
                "computer-use",
                "codex",
            ),
            (
                "claude_computer_use_by_keyword",
                RoutingContext(caller="claude", prompt_text="Use Hammerspoon to move window"),
                "computer-use",
                "codex",
            ),
            (
                "codex_caller_filtered_out_of_computer_use_route",
                RoutingContext(caller="codex", prompt_text="Use Hammerspoon to move window"),
                "default",
                "fable",
            ),
            (
                "infra_routes_to_fable_for_codex",
                RoutingContext(caller="codex", prompt_text="Check single writer invariant in daemon"),
                "infra",
                "fable",
            ),
            (
                "infra_skips_fable_when_caller_is_already_fable",
                RoutingContext(caller="claude", caller_model="claude-fable-5-2", explicit_topic="infra"),
                "infra",
                "codex",
            ),
            (
                "claude_opus_can_still_consult_fable_on_infra",
                RoutingContext(caller="claude", caller_model="claude-opus-4-6", explicit_topic="infra"),
                "infra",
                "fable",
            ),
            (
                "prose_in_vault_routes_to_gemini",
                RoutingContext(caller="claude", cwd=str(Path.home() / "Vault" / "daily"), prompt_text="整理笔记"),
                "prose",
                "gemini",
            ),
            (
                "prose_from_agy_skips_gemini_to_opus",
                RoutingContext(caller="agy", caller_model="gemini-4-carbon-high", prompt_text="帮我润色这段博客行文"),
                "prose",
                "opus",
            ),
            (
                "ascii_keyword_respects_word_boundary",
                # "rebuild" contains "build", and "architecture" is not in "my_infra_var"
                RoutingContext(caller="claude", prompt_text="rename variable my_infra_var in parser"),
                "default",
                "fable",
            ),
            (
                "explicit_to_overrides_self_exclusion",
                RoutingContext(caller="codex", explicit_to="codex", prompt_text="anything"),
                "explicit",
                "codex",
            ),
        ]
        for name, ctx, want_route, want_advisor in cases:
            with self.subTest(case=name):
                got = resolve_route(self.cfg, ctx)
                self.assertEqual(
                    (got.route_name, got.advisor_id),
                    (want_route, want_advisor),
                    f"case={name}: input={ctx}, got=({got.route_name}, {got.advisor_id}, by={got.matched_by})",
                )

    def test_jev_classifier_fallback_and_confidence_gate(self) -> None:
        # Oracle: SPEC.md Section 3 Step 4 (Jev Choice used only on deterministic miss, gated by min_confidence, fails open).
        toml_text = (ROOT / "config.example.toml").read_text(encoding="utf-8").replace('mode = "off"', 'mode = "jev"')
        cfg = parse_config(toml_text)
        captured_payloads: list[dict] = []

        def fake_jev_high(url: str, headers: dict, payload: dict, timeout: float) -> dict:
            captured_payloads.append(payload)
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
            self.assertTrue(got_high.matched_by.startswith("jev:prose:0.82"))
            self.assertIn("default", captured_payloads[0]["questions"]["route"]["criteria"])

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
        # Oracle: SPEC.md Section 3 & CLI.md Rule 10.
        with self.assertRaisesRegex(RoutingError, "Did you mean 'infra'"):
            resolve_route(self.cfg, RoutingContext(explicit_topic="infr"))
        with self.assertRaisesRegex(RoutingError, "Did you mean 'fable'"):
            resolve_route(self.cfg, RoutingContext(explicit_to="fabl"))
        with self.assertRaises(ConfigError):
            parse_config('[defaults]\nadvisors = ["missing"]\n[advisors.fable]\nrunner="claude"\nmodel="fable"\n')


class RunnerAndIsolationBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "config.example.toml")

    def test_runner_cli_invariants_auth_and_readonly_flags(self) -> None:
        # Oracle: DESIGN.md Invariants 1, 2, 3 & Section 5 boundary findings.
        old_key = os.environ.get("ANTHROPIC_API_KEY")
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-should-be-stripped"
        try:
            c_argv, _, c_env = build_headless_command(self.cfg.advisors["fable"], "SYS", "BUNDLE", "/tmp", 60)
            self.assertNotIn("ANTHROPIC_API_KEY", c_env)
            self.assertEqual(c_env.get("ADVISE_DEPTH"), "1")
            self.assertNotIn("--bare", c_argv)
            self.assertIn("Read,Grep,Glob", c_argv)

            a_argv, _, a_env = build_headless_command(self.cfg.advisors["gemini"], "SYS", "BUNDLE", "/tmp", 60)
            self.assertEqual(a_env.get("ADVISE_DEPTH"), "1")
            self.assertNotIn("--mode", a_argv, "agy --mode plan blocks on interactive plan approval")
            p_idx = a_argv.index("-p")
            self.assertEqual(p_idx, len(a_argv) - 2, "-p must immediately precede prompt so it does not swallow flags")
            settings_idx = a_argv.index("--settings")
            denied = json.loads(a_argv[settings_idx + 1])["permissions"]["deny"]
            self.assertIn("write_file", denied)
            self.assertIn("edit_file", denied)

            x_argv, x_stdin, x_env = build_headless_command(
                self.cfg.advisors["codex"], "SYS", "BUNDLE", "/tmp", 60, codex_out_file="/tmp/out.txt"
            )
            self.assertEqual(x_env.get("ADVISE_DEPTH"), "1")
            self.assertIn("read-only", x_argv)
            self.assertIn("--ephemeral", x_argv)
            self.assertIsNotNone(x_stdin)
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
                f"p = subprocess.Popen(['sleep', '30'])\n"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            fake_claude.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{tmp}:{old_path}"
            try:
                res = run_headless_advisor(self.cfg.advisors["fable"], "SYS", "BUNDLE", tmp, timeout_s=1)
            finally:
                os.environ["PATH"] = old_path

            self.assertEqual(res.status, "timeout")
            self.assertEqual(res.exit_code, 124)
            self.assertTrue(pid_file.is_file(), "grandchild should have started and written its PID")
            grandchild_pid = int(pid_file.read_text().strip())
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError, msg=f"orphan grandchild PID {grandchild_pid} survived timeout"):
                os.kill(grandchild_pid, 0)


class TurnLedgerAndDirtyRepoBoundaryTests(unittest.TestCase):
    def test_catchup_parser_scopes_edits_to_latest_turn_and_parses_apply_patch(self) -> None:
        # Oracle: DESIGN.md "One name, one job" & SPEC.md Section 4.2.
        sample_md = """\
---
agent: codex
session: 11111111-2222-3333-4444-555555555555
model: gpt-6.2-astra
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
*** Update File: advise/router.py
@@
*** Add File: advise/new_helper.py
*** End Patch
```

## 5. failure: exec_command | 2026-11-30 19:02 -08:00

```text
{"cmd": "pytest -q"}
```
AssertionError: boom
"""
        facts = parse_catchup_markdown(sample_md)
        self.assertEqual(facts.caller_model, "gpt-6.2-astra")
        self.assertEqual(len(facts.user_requests), 2)
        self.assertEqual(facts.turn_edited_files, ["advise/router.py", "advise/new_helper.py"])
        self.assertNotIn("old_turn.py", facts.turn_edited_files)
        self.assertEqual(facts.tail_consecutive_failures, 1)
        self.assertFalse(facts.turn_ran_verification)

    def test_dirty_git_repo_on_readonly_turn_does_not_trigger_stop_and_marks_preexisting(self) -> None:
        # Oracle: DESIGN.md Section 4 ("Dirty Git worktree on read-only turn") & Fable boundary test #7.
        cfg = load_config(ROOT / "config.example.toml")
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
        # Oracle: DESIGN.md Section 5 #4 (PID ancestry lookup in ~/.claude/sessions/<pid>.json).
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
        self.cfg = load_config(ROOT / "config.example.toml")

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
        # Oracle: SPEC.md Section 6.1 & 6.2 (native schemas for agy/claude/codex + atomic single claim under concurrency).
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
                # 1. Codex Stop block + concurrent duplicate Stop race -> exactly 1 advisor execution!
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
                self.assertTrue(all(code == 0 for _, code in results))
                self.assertEqual(len(non_empty), 1, f"expected exactly 1 winning claim, got {results}")
                parsed_codex = json.loads(non_empty[0])
                self.assertEqual(parsed_codex["decision"], "block")
                self.assertIn("VERDICT: RETHINK", parsed_codex["reason"])
                self.assertEqual(len(counter_file.read_text().splitlines()), 1)

                # 2. Antigravity (agy) Stop block emits {"decision": "continue", "reason": ...}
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
                parsed_agy = json.loads(agy_out)
                self.assertEqual(parsed_agy["decision"], "continue")
                self.assertIn("fable", parsed_agy["reason"])

                # 3. Guards: continuationActive / stop_hook_active / subagent agent_id / USER_CANCELED all allow stop
                guard_cases = [
                    ("agy_continuation_active", {**json.loads(agy_in), "conversationId": "s2", "continuationActive": True}, '{"decision": "allow"}'),
                    ("agy_user_canceled", {**json.loads(agy_in), "conversationId": "s3", "terminationReason": "USER_CANCELED"}, '{"decision": "allow"}'),
                    ("claude_stop_hook_active", {"session_id": "s4", "prompt_id": "p1", "transcript_path": str(tp), "stop_hook_active": True}, ""),
                    ("claude_subagent", {"session_id": "s5", "prompt_id": "p1", "transcript_path": str(tp), "agent_id": "sub-1"}, ""),
                ]
                for gname, payload, want_out in guard_cases:
                    with self.subTest(guard=gname):
                        out, code = handle_stop_hook(
                            json.dumps(payload), self.cfg, sdir=tmp_path / "state", catchup_bin="/nonexistent"
                        )
                        self.assertEqual((out, code), (want_out, 0))
            finally:
                os.environ["PATH"] = old_path
                if saved_depth is not None:
                    os.environ["ADVISE_DEPTH"] = saved_depth
                if saved_hc is not None:
                    os.environ["HC_TERMINAL_ID"] = saved_hc

    def test_cli_order_independence_and_recursion_guard(self) -> None:
        # Oracle: CLI.md Rule 4 (order-independent global flags) & DESIGN.md Invariant 3 (ADVISE_DEPTH guard).
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["ADVISE_STATE_DIR"] = tmp
            env["ADVISE_CONFIG_DIR"] = tmp
            env.pop("ADVISE_DEPTH", None)

            r1 = subprocess.run(
                [BIN_ADVISE, "--json", "route", "--caller", "agy", "Use Hammerspoon to focus Safari"],
                capture_output=True, text=True, env=env, check=True,
            )
            r2 = subprocess.run(
                [BIN_ADVISE, "route", "--caller", "agy", "Use Hammerspoon to focus Safari", "--json"],
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertEqual(json.loads(r1.stdout), json.loads(r2.stdout))
            self.assertEqual(json.loads(r1.stdout)["advisor"], "codex")

            # Recursion guard exits 0 without invoking runner
            fake_claude = Path(tmp) / "claude"
            fake_claude.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            fake_claude.chmod(0o755)
            env_rec = {**env, "ADVISE_DEPTH": "1", "PATH": f"{tmp}:{env.get('PATH', '')}"}
            rec = subprocess.run(
                [BIN_ADVISE, "--topic", "infra", "Should be skipped"],
                capture_output=True, text=True, env=env_rec,
            )
            self.assertEqual(rec.returncode, 0)
            self.assertIn("ADVISE_DEPTH", rec.stderr)

            # Regression: `advise route --caller claude "..."` inside an ambient agy env must not bleed agy's transcript
            fake_app_dir = Path(tmp) / "agy_app"
            log_dir = fake_app_dir / "brain" / "ambient-agy-id" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            (log_dir / "transcript.jsonl").write_text(
                json.dumps({"type": "USER_INPUT", "content": "computer use screenshot keyword in ambient agy session"}) + "\n",
                encoding="utf-8",
            )
            env_bleed = {
                **env,
                "ANTIGRAVITY_CONVERSATION_ID": "ambient-agy-id",
                "ANTIGRAVITY_APP_DATA_DIR": str(fake_app_dir),
            }
            r_isolated = subprocess.run(
                [BIN_ADVISE, "--json", "route", "--caller", "claude", "设计一个跨进程单写者状态机和 launchd 守护机制"],
                capture_output=True, text=True, env=env_bleed, check=True,
            )
            isolated_data = json.loads(r_isolated.stdout)
            self.assertEqual((isolated_data["route"], isolated_data["advisor"]), ("infra", "fable"))


if __name__ == "__main__":
    unittest.main()
