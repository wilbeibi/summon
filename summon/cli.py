"""Command-line interface for summon."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from . import __version__
from .adapters import ADAPTERS, RUNNER_ORDER, DoctorCheck, detect_caller_from_env
from .bundle import CallerIdentity
from .config import VALID_EFFORTS, Config, ConfigError, config_dir, load_config
from .engine import AdvisorResult, ConsultRequest, PanelResult, build_bundle_and_contract, execute_consultation, outcome_label
from .ledger import Ledger, advisor_stats, collect_failures
from .router import RouteDecision, RoutingContext, RoutingError, parse_target_list, resolve_route


def _eprint(msg: str, quiet: bool = False) -> None:
    if not quiet:
        print(msg, file=sys.stderr)


def _add_global_flags(p: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    d_none: Any = argparse.SUPPRESS if suppress_defaults else None
    d_false: Any = argparse.SUPPRESS if suppress_defaults else False
    p.add_argument("-c", "--config", default=d_none, help="Path to config.toml (default: ~/.config/summon/config.toml)")
    p.add_argument("--json", action="store_true", default=d_false, help="Emit machine-readable JSON on stdout")
    p.add_argument("--plain", action="store_true", default=d_false, help="Emit plain tab/line output without decoration")
    p.add_argument("-q", "--quiet", action="store_true", default=d_false, help="Suppress non-essential stderr messages")
    p.add_argument("-d", "--debug", action="store_true", default=d_false, help="Print diagnostics to stderr")


def _build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="summon",
        description="Ask another model family for a read-only review on your local CLI subscriptions.",
    )
    _add_global_flags(root, suppress_defaults=False)
    root.add_argument("--version", action="version", version=f"summon {__version__}")

    # Shared parent with SUPPRESS defaults lets global flags work before or after the subcommand
    # without a subparser default overwriting an earlier flag.
    sub_globals = argparse.ArgumentParser(add_help=False)
    _add_global_flags(sub_globals, suppress_defaults=True)

    sub = root.add_subparsers(dest="subcommand", metavar="command")

    p_review = sub.add_parser("review", parents=[sub_globals], help="Run a read-only single or parallel review")
    p_review.add_argument("question", nargs="*", help="Question or review focus for the advisor")
    p_review.add_argument(
        "--topic",
        help="Task domain route or alias (e.g. oracle, review, critic, prose, computer-use)",
    )
    p_review.add_argument("--to", action="append", default=[], help="Advisor ID(s), comma-separated or repeatable")
    p_review.add_argument(
        "--effort",
        choices=sorted(VALID_EFFORTS),
        default="",
        help="Override reasoning effort for selected advisors (low, medium, high, xhigh, max)",
    )
    p_review.add_argument("--plan", default="", help="Path to plan, diff, or text file (defaults to --no-tools)")
    p_review.add_argument("--caller", default="", help="Override auto-detected caller (agy, claude, codex, human)")
    p_review.add_argument("--model-hint", default="", help="Caller model name for skip_models self-exclusion")
    p_review.add_argument("--cwd", default="", help="Workspace directory to inspect (default: current directory)")
    p_review.add_argument("--no-tools", action="store_true", help="Disable advisor repo tools (single-pass review)")
    p_review.add_argument("--with-tools", action="store_true", help="Keep read-only tools enabled with --plan or enable Grok's X tools")
    p_review.add_argument("--stream", action="store_true", help="Print and log each completed advisor immediately (text only)")
    p_review.add_argument("--timeout", type=int, default=0, help="Override advisor timeout in seconds")
    p_review.add_argument("--dry-run", action="store_true", help="Print resolved route, contract, and bundle without calling an advisor")
    p_review.add_argument("-f", "--force", action="store_true", help="Run even when ADVISE_DEPTH marks a nested call")

    sub.add_parser("routes", parents=[sub_globals], help="List configured task routes, fanout, and advisor profiles")
    sub.add_parser("doctor", parents=[sub_globals], help="Verify subscription auth modes, CLI binaries, models, and config")

    p_log = sub.add_parser("log", parents=[sub_globals], help="Inspect consultations, ratings, and misses")
    p_log.add_argument("-n", "--limit", type=int, help="Recent entries to show (default: 20, all calls for --stats)")
    view = p_log.add_mutually_exclusive_group()
    view.add_argument("--errors", action="store_true", help="List runner errors and timeouts")
    view.add_argument("--stats", action="store_true", help="Show counts, duration, and useful/noise rates by advisor")
    view.add_argument("--failures", action="store_true", help="Report noise-rated advice and recorded misses")

    p_rate = sub.add_parser("rate", parents=[sub_globals], help="Record whether advice changed what was done")
    p_rate.add_argument("advice_id", help="Consultation ID from `summon log` (e.g. adv_...)")
    p_rate.add_argument("label", choices=["useful", "noise"], help="Quality rating (`useful` or `noise`)")
    p_rate.add_argument("--note", default="", help="Optional short note")

    p_miss = sub.add_parser("miss", parents=[sub_globals], help="Record a consultation that should have happened")
    p_miss.add_argument("note", nargs="*", help="What happened that a consultation should have caught")

    return root


def _handle_legacy_hook_noop(raw_argv: list[str]) -> int:
    """Fail-open no-op stub for `summon hook stop` while existing harness hook configs are still registered."""
    is_agy = False
    for idx, tok in enumerate(raw_argv):
        if tok == "--harness" and idx + 1 < len(raw_argv) and raw_argv[idx + 1].strip().lower() == "agy":
            is_agy = True
        elif tok.startswith("--harness=") and tok.split("=", 1)[1].strip().lower() == "agy":
            is_agy = True
    if not is_agy and not sys.stdin.isatty():
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            is_agy = isinstance(payload, dict) and "conversationId" in payload
        except (OSError, ValueError):
            pass
    if is_agy:
        print(json.dumps({"decision": "allow"}))
    return 0


def _resolve_identity(ns: argparse.Namespace) -> CallerIdentity:
    detected = detect_caller_from_env(cwd_override=ns.cwd)
    explicit_caller = ns.caller.strip().lower() if ns.caller else ""
    caller = explicit_caller or detected.caller or "human"
    same_caller = (not explicit_caller) or (explicit_caller == detected.caller)
    return CallerIdentity(
        caller=caller,
        session_id=detected.session_id if same_caller else "",
        caller_model=(
            ns.model_hint.strip()
            or os.environ.get("SUMMON_CALLER_MODEL", "").strip()
            or (detected.caller_model if same_caller else "")
        ),
        cwd=os.path.abspath(os.path.expanduser(ns.cwd)) if ns.cwd else detected.cwd,
    )


def _print_hint(r: AdvisorResult) -> None:
    if r.status == "ok":
        return
    error = r.error_message.lower()
    if r.status == "timeout":
        hint = "Narrow the review or allow more time with --timeout SECONDS."
    elif error.startswith("stopped by "):
        return
    elif "read_file" in error and ("denied" in error or "permission" in error):
        hint = "Supply the missing diff or files with --plan PATH for a review without tools."
    elif any(word in error for word in ("429", "resource_exhausted", "rate limit", "usage limit")):
        hint = "Wait for the provider's retry window before requesting another review."
    else:
        hint = "Run 'summon doctor' to check auth, binaries, and models."
    _eprint(f"[summon] {r.advisor_id}: {hint}")


def _print_panel_result(panel: PanelResult, decision: RouteDecision, ns: argparse.Namespace) -> int:
    all_failed = panel.status == "error"
    if ns.json:
        print(
            json.dumps(
                {
                    "panel_id": panel.panel_id,
                    "route": decision.route_name,
                    "matched_by": decision.matched_by,
                    "advisors": list(decision.advisor_ids),
                    "status": panel.status,
                    "duration_ms": panel.duration_ms,
                    "output": panel.formatted_output,
                    "results": [
                        {
                            "advice_id": r.advice_id,
                            "advisor": r.advisor_id,
                            "status": r.status,
                            "verdict": r.verdict,
                            "duration_ms": r.duration_ms,
                            "output": r.raw_output,
                            "error": r.error_message,
                        }
                        for r in panel.results
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if all_failed else 0

    if not ns.stream:
        if all_failed:
            _eprint(f"summon error: {panel.formatted_output}")
        else:
            print(panel.formatted_output)
        if not ns.quiet:
            for r in panel.results:
                _print_hint(r)
    if all_failed:
        return 1

    if not ns.plain:
        ids = ",".join(r.advice_id for r in panel.results)
        outcomes = ",".join(f"{r.advisor_id}={outcome_label(r.status, r.verdict)}" for r in panel.results)
        _eprint(
            f"[summon] panel={panel.panel_id} ids={ids} status={panel.status} ({outcomes}; {panel.duration_ms} ms)",
            quiet=ns.quiet,
        )
    return 0


def _cmd_routes(ns: argparse.Namespace, config: Config) -> int:
    data = {
        "config_source": str(config.source_path) if config.source_path else "builtin-defaults",
        "defaults": list(config.default_advisors),
        "advisors": {
            k: {
                "runner": v.runner,
                "model": v.model,
                "effort": v.effort,
                "skip_callers": list(v.skip_callers),
                "skip_models": list(v.skip_models),
                "timeout_seconds": v.timeout_seconds,
            }
            for k, v in config.advisors.items()
        },
        "routes": [
            {
                "name": r.name,
                "aliases": list(r.aliases),
                "advisors": list(r.advisors),
                "fanout": r.fanout,
                "description": r.description,
            }
            for r in config.routes
        ],
    }
    if ns.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if ns.plain:
        for r in config.routes:
            print(f"{r.name}\tfanout={r.fanout}\t{','.join(r.advisors)}\t{r.description}")
        return 0

    src = str(config.source_path) if config.source_path else "built-in defaults"
    print(f"Config: {src}\n")
    print("Task Routes:")
    for r in config.routes:
        aliases = f" (aliases: {', '.join(r.aliases)})" if r.aliases else ""
        print(f"  - {r.name}{aliases}: {' -> '.join(r.advisors)} [fanout={r.fanout}]")
        if r.description:
            print(f"      {r.description}")
    print("\nAdvisor Profiles:")
    for k, v in config.advisors.items():
        print(f"  - {k}: runner={v.runner}, model={v.model}, effort={v.effort}")
    return 0


def _cmd_review(ns: argparse.Namespace, config: Config, ledger: Ledger) -> int:
    if ns.stream and ns.json:
        raise ConfigError("--stream and --json cannot be combined")
    depth = os.environ.get("ADVISE_DEPTH", "").strip()
    if depth and depth != "0" and not ns.force:
        _eprint("summon: skipped recursive call because ADVISE_DEPTH is set (pass --force to override).", ns.quiet)
        return 0

    question = " ".join(ns.question).strip()
    if not question and not sys.stdin.isatty():
        question = sys.stdin.read().strip()

    plan_path_str = ""
    if ns.plan:
        pfile = Path(ns.plan).expanduser()
        if not pfile.is_file():
            raise ConfigError(f"plan file not found at {pfile}. Pass an existing file to --plan.")
        plan_path_str = str(pfile.resolve())

    if not (question or plan_path_str):
        raise ConfigError("nothing to review. Pass a question or --plan <file>.")

    no_tools = bool(ns.no_tools or (plan_path_str and not ns.with_tools))
    identity = _resolve_identity(ns)
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=identity.caller_model,
        explicit_to=parse_target_list(ns.to),
        explicit_topic=ns.topic,
        effort_override=ns.effort,
    )
    decision = resolve_route(config, rctx)
    self_fallback = (
        bool(decision.skipped)
        and bool(decision.candidates)
        and decision.advisor_ids == (decision.candidates[0],)
        and decision.candidates[0] in decision.skipped
    )
    if self_fallback:
        _eprint(
            f"[summon] warning: all candidate advisors excluded caller={identity.caller}; "
            f"falling back to {','.join(decision.advisor_ids)}.",
            quiet=ns.quiet,
        )
    elif decision.route_name != "explicit" and identity.caller != "human" and not identity.caller_model:
        unchecked = [s.advisor_id for s in decision.advisors if s.runner == identity.caller and s.skip_models]
        if unchecked:
            _eprint(
                f"[summon] note: caller={identity.caller} did not report --model-hint; "
                f"cannot check skip_models for {', '.join(unchecked)}.",
                quiet=ns.quiet,
            )
    req = ConsultRequest(
        identity=identity,
        decision=decision,
        question=question,
        plan_path=plan_path_str,
        no_tools=no_tools,
        timeout_override=ns.timeout,
        enable_x_tools=ns.with_tools or decision.route_name == "x",
    )
    advisor_modes = {
        spec.advisor_id: "no-tools" if req.no_tools_for(spec)
        else "x-readonly" if spec.runner == "grok" else "repo-readonly"
        for spec in decision.advisors
    }
    modes = set(advisor_modes.values())
    mode = next(iter(modes)) if len(modes) == 1 else "mixed"

    if ns.dry_run:
        bundle, base_contract, contracts = build_bundle_and_contract(req)
        unique_contracts = set(contracts.values())
        display_contract = next(iter(unique_contracts)) if len(unique_contracts) == 1 else base_contract
        advisor_notes = {
            aid: c.removesuffix(base_contract).strip()
            for aid, c in contracts.items()
            if c != display_contract
        }
        if ns.json:
            payload: dict[str, Any] = {
                "caller": identity.caller,
                "caller_model": identity.caller_model,
                "session_id": identity.session_id,
                "route": decision.route_name,
                "matched_by": decision.matched_by,
                "advisors": list(decision.advisor_ids),
                "efforts": {s.advisor_id: s.effort for s in decision.advisors},
                "skipped": list(decision.skipped),
                "no_tools": mode == "no-tools",
                "cwd": identity.cwd,
                "contract": display_contract,
                "bundle": bundle,
            }
            if advisor_notes:
                payload["advisor_notes"] = advisor_notes
            if any(spec.runner == "grok" for spec in decision.advisors):
                payload["advisor_modes"] = advisor_modes
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            adv_summary = ",".join(f"{s.advisor_id}@{s.effort}" for s in decision.advisors)
            print(
                f"# Route: {decision.route_name} ({decision.matched_by}) -> {adv_summary} [{mode}]\n"
                f"# Caller: {identity.caller}; cwd: {identity.cwd}\n"
            )
            for aid, note in advisor_notes.items():
                print(f"# Advisor note ({aid}): {note}")
            if advisor_notes:
                print()
            print(display_contract)
            print()
            print(bundle)
        return 0

    adv_labels = ", ".join(f"{s.advisor_id}({s.runner}:{s.model}@{s.effort})" for s in decision.advisors)
    mode_tag = "plan/no-tools" if mode == "no-tools" and plan_path_str else mode
    _eprint(
        f"[summon] route={decision.route_name} ({decision.matched_by}) -> [{adv_labels}] mode={mode_tag} cwd={identity.cwd}",
        quiet=ns.quiet,
    )

    def stream(r: AdvisorResult) -> None:
        text = r.raw_output if r.status == "ok" else r.error_message
        print(f"=== {r.advisor_id} ({r.advice_id}, {r.status}, {r.duration_ms} ms) ===\n{text}", flush=True)
        if not ns.quiet:
            _print_hint(r)

    def waiting(names: str) -> None:
        _eprint(f"[summon] still waiting for {names}", ns.quiet)

    if ns.stream:
        panel = execute_consultation(ledger, req, on_result=stream, on_wait=waiting)
    else:
        panel = execute_consultation(ledger, req)
    code = _print_panel_result(panel, decision, ns)
    return 128 + panel.stop_signal if panel.stop_signal else code


def _update_check() -> DoctorCheck:
    """Report how far a git-checkout install is behind its upstream. Informational: never fails doctor."""
    repo = Path(__file__).resolve().parent.parent
    if os.environ.get("SUMMON_NO_UPDATE_CHECK"):
        return DoctorCheck("updates", True, "skipped (SUMMON_NO_UPDATE_CHECK is set)")
    if not (repo / ".git").exists() or not shutil.which("git"):
        return DoctorCheck("updates", True, "skipped (not running from a git checkout)")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, timeout=10)

    try:
        fetch = git("fetch", "--quiet")
        behind = git("rev-list", "--count", "HEAD..@{upstream}") if fetch.returncode == 0 else fetch
    except subprocess.TimeoutExpired:
        return DoctorCheck("updates", True, "could not check: git fetch timed out after 10s")
    if behind.returncode != 0:
        lines = behind.stderr.strip().splitlines()
        return DoctorCheck("updates", True, f"could not check: {lines[0] if lines else 'git failed'}")
    count = int(behind.stdout.strip())
    if count == 0:
        return DoctorCheck("updates", True, f"{repo} is up to date with its upstream")
    return DoctorCheck("updates", True, f"{count} commit(s) behind upstream; run `git -C {repo} pull --ff-only`")


def _cmd_doctor(ns: argparse.Namespace, config: Config) -> int:
    strict_runners = config.source_path is not None
    configured_runners = {spec.runner for spec in config.advisors.values()}
    checks: list[DoctorCheck] = []
    ready_runners = 0

    cfg_src = str(config.source_path) if config.source_path else f"built-in defaults ({config_dir() / 'config.toml'} absent)"
    checks.append(
        DoctorCheck("config", True, f"loaded {len(config.routes)} routes, {len(config.advisors)} advisors from {cfg_src}")
    )

    for runner in RUNNER_ORDER:
        if runner not in configured_runners:
            continue
        check, ready = ADAPTERS[runner].check_health(strict=strict_runners)
        checks.append(check)
        if ready:
            ready_runners += 1
            advisors = tuple(spec for spec in config.advisors.values() if spec.runner == runner)
            if (model_check := ADAPTERS[runner].check_models(advisors)) is not None:
                checks.append(model_check)

    if ready_runners == 0:
        checks.append(
            DoctorCheck(
                "advisors_ready",
                False,
                "no configured advisor CLI is installed and authenticated",
                fix="Install and sign in to at least one supported CLI (`claude`, `codex`, `agy`, or `grok`).",
            )
        )

    checks.append(_update_check())

    ok_all = all(c.ok for c in checks)
    if ns.json:
        print(json.dumps({"ok": ok_all, "checks": [c.as_dict() for c in checks]}, ensure_ascii=False, indent=2))
    else:
        for item in checks:
            mark = "OK  " if item.ok else "FAIL"
            print(f"[{mark}] {item.check}: {item.detail}")
            if not item.ok and item.fix:
                print(f"       Next: {item.fix}")
    return 0 if ok_all else 1


def _print_failures(report: dict[str, list[dict[str, Any]]]) -> None:
    noise, misses = report["noise"], report["misses"]
    print(f"Noise-rated advice ({len(noise)}):")
    for r in noise:
        q = f'  "{r["question"][:80]}"' if r["question"] else ""
        note = f"  note={r['note']}" if r["note"] else ""
        print(f"  {r['at']}  {r['advice_id']}  {r['advisor']} [{r['route']}]{q}{note}")
    print(f"\nRecorded misses ({len(misses)}):")
    for r in misses:
        print(f"  {r['at']}  {r['miss_id']}  {r['caller']}  {r['cwd']}  {r['note'][:120]}")


def _print_stat_line(label: str, c: dict[str, Any]) -> None:
    med = str(c["median_ms"]) if c["median_ms"] is not None else "-"
    rate = f"{round(c['useful_rate'] * 100)}%" if c["useful_rate"] is not None else "-"
    print(
        f"{label:<28} {c['ok']:>4} {c['error']:>5} {c['timeout']:>7} {med:>9} "
        f"{c['useful']:>6} {c['noise']:>5} {c['unrated']:>7} {rate:>7}"
    )


def _print_stats(stats: dict[str, dict[str, Any]]) -> None:
    if not stats:
        print("No consultations recorded yet.")
        return
    print(f"{'advisor':<28} {'ok':>4} {'error':>5} {'timeout':>7} {'median_ms':>9} {'useful':>6} {'noise':>5} {'unrated':>7} {'useful%':>7}")
    for advisor, counts in sorted(stats.items()):
        _print_stat_line(advisor, counts)
        for sub in counts.get("breakdown", []):
            spec = f"{sub['model']}@{sub['effort']}" if sub["model"] and sub["effort"] else (sub["model"] or sub["effort"])
            parts = [p for p in (sub["route"], spec) if p]
            if parts:
                _print_stat_line(f"  {' '.join(parts)}", sub)


def _cmd_log(ns: argparse.Namespace, ledger: Ledger) -> int:
    rows = ledger.read_events(limit=0)
    if ns.stats:
        stats = advisor_stats(rows, limit=ns.limit or 0)
        if ns.json:
            print(json.dumps(stats, ensure_ascii=False, indent=2))
        else:
            _print_stats(stats)
        return 0
    limit = 20 if ns.limit is None else ns.limit
    if ns.failures:
        report = collect_failures(rows, limit=limit)
        if ns.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            _print_failures(report)
        return 0
    rows = [r for r in rows if r.get("kind") != "gate"]
    if ns.errors:
        rows = [r for r in rows if r.get("kind") == "consult" and r.get("status") in ("error", "timeout")]
    rows = rows[-limit:] if limit > 0 else rows
    if ns.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("No events recorded yet.")
        return 0
    for r in rows:
        kind = r.get("kind")
        at = r.get("at", "")
        if kind == "consult":
            message = r.get("error_message") or ""
            err = f" err={message if ns.errors else message[:60]}" if message else ""
            print(
                f"{at}  consult  {r.get('advice_id','')}  "
                f"{r.get('caller','?')}->{r.get('advisor','?')} [{r.get('route','?')}]  "
                f"verdict={outcome_label(r.get('status', '?'), r.get('verdict'))} ({r.get('duration_ms',0)}ms){err}"
            )
        elif kind == "rating":
            note = f"  note={r['note']}" if r.get("note") else ""
            print(f"{at}  rating   {r.get('advice_id','')}  label={r.get('label','')}{note}")
        elif kind == "miss":
            print(f"{at}  miss     {r.get('miss_id','')}  {r.get('caller','?')}  {str(r.get('note',''))[:100]}")
        else:
            # Rows written by removed features (proposals, decisions) stay readable.
            ref = r.get("proposal_id") or r.get("advice_id") or ""
            print(f"{at}  {kind!s:<8} {ref}")
    return 0


def _cmd_rate(ns: argparse.Namespace, ledger: Ledger) -> int:
    path = ledger.record_rating(ns.advice_id, ns.label, note=ns.note)
    if ns.json:
        print(json.dumps({"ok": True, "advice_id": ns.advice_id, "label": ns.label, "path": str(path)}))
    elif not ns.quiet:
        print(f"Recorded rating {ns.label!r} for {ns.advice_id}.")
    return 0


def _cmd_miss(ns: argparse.Namespace, ledger: Ledger) -> int:
    note = " ".join(ns.note).strip()
    if not note:
        raise ConfigError('`summon miss` needs a note, e.g. summon miss "user: a review would have caught the stale lock".')
    detected = detect_caller_from_env()
    row = ledger.record_miss(
        caller=detected.caller or "human",
        caller_model=os.environ.get("SUMMON_CALLER_MODEL", "").strip() or detected.caller_model,
        session_id=detected.session_id,
        cwd=detected.cwd,
        note=note,
    )
    if ns.json:
        print(json.dumps({"ok": True, "miss_id": row["miss_id"], "session_id": row["session_id"]}))
    elif not ns.quiet:
        print(f"Recorded miss {row['miss_id']}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Fail-open before loading config so live Stop hooks registered on a machine never block agent turns.
    if raw_argv and raw_argv[0] == "hook":
        return _handle_legacy_hook_noop(raw_argv[1:])

    parser = _build_parser()
    if not raw_argv:
        parser.print_usage()
        print("Run `summon --help` or `summon routes` for details.")
        return 0

    try:
        ns = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not ns.subcommand:
        parser.print_usage()
        return 0

    try:
        cfg_path = Path(ns.config).expanduser() if ns.config else None
        config = load_config(cfg_path)
        ledger = Ledger()
        if ns.subcommand == "routes":
            return _cmd_routes(ns, config)
        if ns.subcommand == "doctor":
            return _cmd_doctor(ns, config)
        if ns.subcommand == "log":
            return _cmd_log(ns, ledger)
        if ns.subcommand == "rate":
            return _cmd_rate(ns, ledger)
        if ns.subcommand == "miss":
            return _cmd_miss(ns, ledger)
        return _cmd_review(ns, config, ledger)
    except (ConfigError, RoutingError) as exc:
        print(f"summon: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2


if __name__ == "__main__":
    raise SystemExit(main())
