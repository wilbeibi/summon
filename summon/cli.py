"""Command-line interface for summon."""

from __future__ import annotations

import argparse
import difflib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from . import __version__
from .adapters import (
    ADAPTERS,
    RUNNER_ORDER,
    DoctorCheck,
    collect_turn_facts,
    detect_caller_from_env,
)
from .bundle import MAX_PLAN_CHARS, CallerIdentity, TurnFacts
from .config import Config, ConfigError, config_dir, load_config
from .engine import ConsultRequest, PanelResult, build_bundle_and_contract, execute_consultation, outcome_label
from .failures import collect_failures
from .hook import handle_stop_hook
from .ledger import Ledger
from .router import RouteDecision, RoutingContext, RoutingError, parse_target_list, resolve_route

SUBCOMMANDS = ("review", "ask", "route", "routes", "hook", "doctor", "log", "rate", "miss")

TOP_HELP = """\
summon - ask another model family for a read-only review

Examples:
  # Ask the oracle route (Fable by default) about a plan, single pass
  summon review --topic plan --plan PLAN.md "Check invariants and simpler alternatives"

  # Ask two named advisors in parallel
  summon review --to fable,codex-astra "Stress-test the retry logic in queue.py"

  # Record what happened afterwards
  summon rate adv_20261219T101500Z_a1b2c3 noise --note "user: already handled by the claim file"
  summon miss "user: a review would have caught the stale lock before the deploy"
  summon log --failures

Subcommands:
  review    Run a read-only single or parallel review (default)
  route     Show which advisors a review would call, without calling them
  routes    List configured task routes, fanout, and advisor profiles
  hook      Stop-hook recorder (`summon hook stop`); flags turns, never blocks
  doctor    Verify subscription auth modes, CLI binaries, and config
  log       Show recent consultations, ratings, and misses (`--failures` for the failure report)
  rate      Record whether advice helped (`summon rate <advice_id> useful|noise`)
  miss      Record a consultation that should have happened (`summon miss "<what happened>"`)

Global options:
  -c, --config <path>   Path to config.toml (default: ~/.config/summon/config.toml)
      --json            Emit machine-readable JSON on stdout
      --plain           Emit plain tab/line output without decoration
  -q, --quiet           Suppress non-essential stderr messages
  -d, --debug           Print routing and subprocess diagnostics to stderr
  -h, --help            Show help
      --version         Show version
"""


def _eprint(msg: str, quiet: bool = False) -> None:
    if not quiet:
        print(msg, file=sys.stderr)


def _extract_global_flags(argv: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Parse global flags anywhere on the command line for order-independent invocation."""
    globals_out: dict[str, Any] = {
        "config": None,
        "json": False,
        "plain": False,
        "quiet": False,
        "debug": False,
        "help": False,
        "version": False,
    }
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            rest.extend(argv[i:])
            break
        if tok in ("-c", "--config"):
            if i + 1 >= len(argv):
                raise ConfigError("--config requires a file path argument.")
            globals_out["config"] = Path(argv[i + 1]).expanduser()
            i += 2
        elif tok.startswith("--config="):
            globals_out["config"] = Path(tok.split("=", 1)[1]).expanduser()
            i += 1
        elif tok == "--json":
            globals_out["json"] = True
            i += 1
        elif tok == "--plain":
            globals_out["plain"] = True
            i += 1
        elif tok in ("-q", "--quiet"):
            globals_out["quiet"] = True
            i += 1
        elif tok in ("-d", "--debug"):
            globals_out["debug"] = True
            i += 1
        elif tok in ("-h", "--help"):
            globals_out["help"] = True
            i += 1
        elif tok == "--version":
            globals_out["version"] = True
            i += 1
        else:
            rest.append(tok)
            i += 1
    return globals_out, rest


def _add_query_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("question", nargs="*", help="Question or review focus for the advisor")
    p.add_argument("--topic", help="Task domain route or alias (e.g. oracle, critic, prose, computer-use, or an alias such as plan or adversarial)")
    p.add_argument("--to", action="append", default=[], help="Advisor ID(s), comma-separated or repeatable (e.g. fable,codex-astra)")
    p.add_argument("--plan", default="", help="Path to plan Markdown file (uses compact low-cost single-pass bundle)")
    p.add_argument("--reconcile", default="", help="Primary empirical evidence resolving a conflict with prior advice")
    p.add_argument("--caller", default="", help="Override auto-detected caller (agy, claude, codex, human)")
    p.add_argument("--model-hint", default="", help="Override caller's model name for self-exclusion checks")
    p.add_argument("--session", default="", help="Override auto-detected session UUID")
    p.add_argument("--cwd", default="", help="Workspace directory to inspect (default: current directory)")
    p.add_argument("--tool", action="append", default=[], dest="tools", help="Record a tool name used in this turn (repeatable)")
    p.add_argument("--path", action="append", default=[], dest="paths", help="Record a file path touched in this turn (repeatable)")


def _resolve_caller_and_facts(
    args: argparse.Namespace,
    detected: CallerIdentity,
    include_ambient_session: bool = True,
) -> tuple[CallerIdentity, TurnFacts]:
    explicit_caller = args.caller.strip().lower() if args.caller else ""
    caller = explicit_caller or detected.caller or "human"
    same_caller = include_ambient_session and ((not explicit_caller) or (explicit_caller == detected.caller))
    sid = args.session.strip() if args.session else (detected.session_id if same_caller else "")
    tp = detected.transcript_path if (same_caller and not args.session) else ""
    cwd = os.path.abspath(os.path.expanduser(args.cwd)) if args.cwd else detected.cwd
    identity = CallerIdentity(
        caller=caller,
        session_id=sid,
        caller_model=args.model_hint.strip() or (detected.caller_model if same_caller else ""),
        turn_key=detected.turn_key if same_caller else "",
        transcript_path=tp,
        cwd=cwd,
    )
    facts = collect_turn_facts(identity) if (sid or tp) else collect_turn_facts(CallerIdentity(caller=caller, cwd=cwd))
    for t in args.tools:
        if t not in facts.tools_used:
            facts.tools_used.append(t)
    for path_item in args.paths:
        if path_item not in facts.turn_edited_files:
            facts.turn_edited_files.append(path_item)
    if getattr(args, "plan", ""):
        plan_abs = str(Path(args.plan).expanduser())
        if plan_abs not in facts.turn_read_files:
            facts.turn_read_files.append(plan_abs)
    return identity, facts


def _print_panel_result(panel: PanelResult, decision: RouteDecision, g: dict[str, Any]) -> int:
    all_failed = panel.agreement == "ERROR"
    if g["json"]:
        print(
            json.dumps(
                {
                    "panel_id": panel.panel_id,
                    "route": decision.route_name,
                    "matched_by": decision.matched_by,
                    "advisors": list(decision.advisor_ids),
                    "agreement": panel.agreement,
                    "verdict": panel.verdict,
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

    if all_failed:
        hint = "" if all(r.status == "timeout" for r in panel.results) else " Run `summon doctor` to check CLI auth."
        _eprint(f"summon error: {panel.formatted_output}.{hint}", quiet=False)
        return 1

    if not g["plain"]:
        ids = ",".join(r.advice_id for r in panel.results)
        _eprint(
            f"[summon] panel={panel.panel_id} ids={ids} verdict={panel.verdict or 'none'} agreement={panel.agreement} ({panel.duration_ms} ms)",
            quiet=g["quiet"],
        )
    print(panel.formatted_output)
    return 0


def _run_and_print(ledger: Ledger, req: ConsultRequest, g: dict[str, Any]) -> int:
    adv_labels = ", ".join(f"{s.advisor_id}({s.runner}:{s.model})" for s in req.decision.advisors)
    mode_tag = "plan/no-tools" if req.access == "no_tools" else "repo-readonly"
    _eprint(
        f"[summon] route={req.decision.route_name} ({req.decision.matched_by}) -> [{adv_labels}] mode={mode_tag} context={req.context} cwd={req.identity.cwd}",
        quiet=g["quiet"],
    )
    panel = execute_consultation(ledger, req)
    return _print_panel_result(panel, req.decision, g)


def _cmd_route(rest: list[str], g: dict[str, Any], config: Config) -> int:
    p = argparse.ArgumentParser(prog="summon route", add_help=False)
    _add_query_flags(p)
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    question = " ".join(ns.question).strip()
    use_ambient = bool(ns.session) or (not question and not ns.caller and not ns.plan)
    detected = detect_caller_from_env(cwd_override=ns.cwd)
    identity, facts = _resolve_caller_and_facts(ns, detected, include_ambient_session=use_ambient)
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=ns.model_hint.strip() or facts.caller_model or identity.caller_model,
        explicit_to=parse_target_list(ns.to),
        explicit_topic=ns.topic,
    )
    decision = resolve_route(config, rctx)
    payload = {
        "caller": identity.caller,
        "caller_model": rctx.caller_model,
        "session_id": identity.session_id,
        "route": decision.route_name,
        "matched_by": decision.matched_by,
        "advisor": decision.advisor_id,
        "advisors": list(decision.advisor_ids),
        "fanout": len(decision.advisor_ids),
        "targets": [{"id": s.advisor_id, "runner": s.runner, "model": s.model, "effort": s.effort} for s in decision.advisors],
        "candidates": list(decision.candidates),
        "skipped": list(decision.skipped),
        "focus": decision.focus,
    }
    if g["json"]:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif g["plain"]:
        print(f"{decision.route_name}\t{decision.matched_by}\t{','.join(decision.advisor_ids)}")
    else:
        adv_desc = ", ".join(f"{s.advisor_id} ({s.runner}:{s.model})" for s in decision.advisors)
        print(f"route:      {decision.route_name} (matched by {decision.matched_by}, fanout={len(decision.advisors)})")
        print(f"advisors:   {adv_desc}")
        print(f"caller:     {identity.caller}" + (f" [{rctx.caller_model}]" if rctx.caller_model else ""))
        if decision.skipped:
            print(f"skipped:    {', '.join(decision.skipped)} (self-exclusion)")
        if decision.focus:
            print(f"focus:      {decision.focus}")
    return 0


def _cmd_routes(rest: list[str], g: dict[str, Any], config: Config) -> int:
    if g["help"] or rest:
        if rest and not g["help"]:
            raise ConfigError(f"unexpected arguments for `summon routes`: {' '.join(rest)}")
        print("Usage: summon routes [--json|--plain]\n\nList configured task routes, fanout, and advisor profiles.")
        return 0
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
    if g["json"]:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if g["plain"]:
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


def _cmd_review(rest: list[str], g: dict[str, Any], config: Config, ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon review", add_help=False)
    _add_query_flags(p)
    p.add_argument("--no-tools", action="store_true", help="Single-pass critique with advisor repo tools disabled (lowest cost)")
    p.add_argument("--with-tools", action="store_true", help="Enable read-only repo tools even when --plan is passed")
    p.add_argument("--timeout", type=int, default=0, help="Override advisor timeout in seconds")
    p.add_argument("--context", choices=["fresh", "summary"], default="fresh",
                   help="What to send: only the question, evidence, and --plan file (fresh, default), or also a session and Git summary")
    p.add_argument("--dry-run", action="store_true", help="Build context bundle and resolve route without calling advisor")
    p.add_argument("-f", "--force", action="store_true", help="Run even when ADVISE_DEPTH marks a nested call")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)

    depth = os.environ.get("ADVISE_DEPTH", "").strip()
    if depth and depth != "0" and not ns.force:
        _eprint("summon: skipped recursive call because ADVISE_DEPTH is set (pass --force to override).", g["quiet"])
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
        size = len(pfile.read_text(encoding="utf-8", errors="replace"))
        if size > MAX_PLAN_CHARS:
            _eprint(f"[summon] {pfile} has {size} characters; advisors see only the first {MAX_PLAN_CHARS}.")

    if ns.context == "fresh":
        if not (question or plan_path_str or ns.reconcile.strip()):
            raise ConfigError("nothing to review. Pass a question or --plan <file>, or use --context summary to review the current turn.")
        if ns.session or ns.tools or ns.paths:
            raise ConfigError("--session, --tool, and --path describe the session, which is sent only with --context summary.")

    access = "no_tools" if (ns.no_tools or (plan_path_str and not ns.with_tools)) else "readonly"

    detected = detect_caller_from_env(cwd_override=ns.cwd)
    identity, facts = _resolve_caller_and_facts(ns, detected)
    if ns.context == "fresh":
        # The session still names the caller's model, so skip_models can exclude it. Nothing else is kept.
        facts = TurnFacts(caller_model=facts.caller_model)
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=ns.model_hint.strip() or facts.caller_model or identity.caller_model,
        explicit_to=parse_target_list(ns.to),
        explicit_topic=ns.topic,
    )
    decision = resolve_route(config, rctx)
    req = ConsultRequest(
        identity=identity,
        facts=facts,
        decision=decision,
        question=question,
        reconcile=ns.reconcile,
        plan_path=plan_path_str,
        access=access,
        context=ns.context,
        timeout_override=ns.timeout,
        trigger="reconcile" if ns.reconcile.strip() else "ask:direct",
    )

    if ns.dry_run:
        bundle, contract = build_bundle_and_contract(req)
        if g["json"]:
            print(
                json.dumps(
                    {
                        "route": decision.route_name,
                        "matched_by": decision.matched_by,
                        "advisors": list(decision.advisor_ids),
                        "access": access,
                        "no_tools": access == "no_tools",
                        "context": req.context,
                        "cwd": identity.cwd,
                        "contract": contract,
                        "bundle": bundle,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"# Route: {decision.route_name} ({decision.matched_by}) -> {','.join(decision.advisor_ids)} [access={access}]\n# Context: {req.context}; cwd: {identity.cwd}\n")
            print(contract)
            print()
            print(bundle)
        return 0

    return _run_and_print(ledger, req, g)


def _cmd_hook(rest: list[str], g: dict[str, Any], config: Config) -> int:
    p = argparse.ArgumentParser(prog="summon hook", add_help=False)
    p.add_argument("event", nargs="?", default="stop", choices=["stop"], help="Lifecycle event (`stop`)")
    p.add_argument("--harness", default="", choices=["", "agy", "claude", "codex"], help="Explicit harness name")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    stdin_raw = sys.stdin.read() if not sys.stdin.isatty() else "{}"
    try:
        out, code = handle_stop_hook(stdin_raw, config, harness_override=ns.harness)
    except Exception as exc:
        if g["debug"]:
            _eprint(f"[summon hook debug] fail-open on error: {exc}", quiet=False)
        return 0
    if out:
        print(out)
    return code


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


def _cmd_doctor(rest: list[str], g: dict[str, Any], config: Config) -> int:
    if g["help"]:
        print("Usage: summon doctor [--json]\n\nVerify CLI binaries, subscription authentication, and config health.")
        return 0

    strict_runners = config.source_path is not None
    configured_runners = {spec.runner for spec in config.advisors.values()}
    checks: list[DoctorCheck] = []
    ready_runners = 0

    cfg_src = str(config.source_path) if config.source_path else f"built-in defaults ({config_dir() / 'config.toml'} absent)"
    checks.append(
        DoctorCheck(
            "config",
            True,
            f"loaded {len(config.routes)} routes, {len(config.advisors)} advisors from {cfg_src}",
        )
    )

    for runner in RUNNER_ORDER:
        if runner not in configured_runners:
            continue
        check, ready = ADAPTERS[runner].check_health(strict=strict_runners)
        checks.append(check)
        if ready:
            ready_runners += 1
            models = {spec.model for spec in config.advisors.values() if spec.runner == runner}
            if (model_check := ADAPTERS[runner].check_models(models)) is not None:
                checks.append(model_check)

    if ready_runners == 0:
        checks.append(
            DoctorCheck(
                "advisors_ready",
                False,
                "no configured advisor CLI is installed and authenticated",
                fix="Install and sign in to at least one supported CLI (`claude`, `codex`, or `agy`).",
            )
        )

    catchup_bin = shutil.which("catchup") or "/opt/homebrew/bin/catchup"
    checks.append(
        DoctorCheck(
            "catchup_bin",
            True,
            f"found {catchup_bin}" if os.path.isfile(catchup_bin) else "not found (optional; using built-in JSONL transcript parser)",
        )
    )

    checks.append(_update_check())

    ok_all = all(c.ok for c in checks)
    if g["json"]:
        print(json.dumps({"ok": ok_all, "checks": [c.as_dict() for c in checks]}, ensure_ascii=False, indent=2))
    else:
        for item in checks:
            mark = "OK  " if item.ok else "FAIL"
            print(f"[{mark}] {item.check}: {item.detail}")
            if not item.ok and item.fix:
                print(f"       Next: {item.fix}")
    return 0 if ok_all else 1


def _print_failures(report: dict[str, list[dict[str, Any]]]) -> None:
    noise, misses, sessions = report["noise"], report["misses"], report["unconsulted_sessions"]
    print(f"Noise-rated advice ({len(noise)}):")
    for r in noise:
        q = f'  "{r["question"][:80]}"' if r["question"] else ""
        note = f"  note={r['note']}" if r["note"] else ""
        print(f"  {r['at']}  {r['advice_id']}  {r['advisor']} [{r['route']}]{q}{note}")
    print(f"\nRecorded misses ({len(misses)}):")
    for r in misses:
        print(f"  {r['at']}  {r['miss_id']}  {r['caller']}  {r['cwd']}  {r['note'][:120]}")
    print(f"\nSessions with flagged turns and no consultation ({len(sessions)}):")
    for r in sessions:
        reasons = ", ".join(r["reasons"][:3])
        print(f"  {r['last_at']}  {r['caller']}  {r['cwd']}  {r['flagged_turns']} flagged ({reasons})  session={r['session_id']}")


def _cmd_log(rest: list[str], g: dict[str, Any], ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon log", add_help=False)
    p.add_argument("-n", "--limit", type=int, default=20, help="Number of recent events (or failures per section) to show (default: 20)")
    p.add_argument("--gates", action="store_true", help="Include per-turn Stop-hook rows (hidden by default)")
    p.add_argument(
        "--failures",
        action="store_true",
        help="Report noise-rated advice, recorded misses, and sessions with flagged turns but no consultation",
    )
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    rows = ledger.read_events(limit=0)
    if ns.failures:
        report = collect_failures(rows, limit=ns.limit)
        if g["json"]:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            _print_failures(report)
        return 0
    if not ns.gates:
        rows = [r for r in rows if r.get("kind") != "gate"]
    rows = rows[-ns.limit:] if ns.limit > 0 else rows
    if g["json"]:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("No events recorded yet.")
        return 0
    for r in rows:
        kind = r.get("kind")
        at = r.get("at", "")
        if kind == "consult":
            err = f" err={r['error_message'][:60]}" if r.get("error_message") else ""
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
        elif kind == "gate":
            state = "flagged" if r.get("triggered") else "clean"
            print(f"{at}  gate     {r.get('caller','?')} {state} ({r.get('reason','')})")
        else:
            # Rows written by features summon no longer has (proposals, decisions) stay readable.
            ref = r.get("proposal_id") or r.get("advice_id") or ""
            print(f"{at}  {str(kind):<8} {ref}")
    return 0


def _cmd_rate(rest: list[str], g: dict[str, Any], ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon rate", add_help=False)
    p.add_argument("advice_id", help="Consultation ID from `summon log` (e.g. adv_...)")
    p.add_argument("label", choices=["useful", "noise"], help="Quality rating (`useful` or `noise`)")
    p.add_argument("--note", default="", help="Optional short note")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    path = ledger.record_rating(ns.advice_id, ns.label, note=ns.note)
    if g["json"]:
        print(json.dumps({"ok": True, "advice_id": ns.advice_id, "label": ns.label, "path": str(path)}))
    elif not g["quiet"]:
        print(f"Recorded rating {ns.label!r} for {ns.advice_id}.")
    return 0


def _cmd_miss(rest: list[str], g: dict[str, Any], ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon miss", add_help=False)
    p.add_argument("note", nargs="*", help="What happened that a consultation should have caught; start with `user:` or `agent:`")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    note = " ".join(ns.note).strip()
    if not note:
        raise ConfigError('`summon miss` needs a note, e.g. summon miss "user: a review would have caught the stale lock".')
    detected = detect_caller_from_env()
    row = ledger.record_miss(
        caller=detected.caller or "human",
        caller_model=detected.caller_model,
        session_id=detected.session_id,
        cwd=detected.cwd,
        transcript_path=detected.transcript_path,
        note=note,
    )
    if g["json"]:
        print(json.dumps({"ok": True, "miss_id": row["miss_id"], "session_id": row["session_id"]}))
    elif not g["quiet"]:
        print(f"Recorded miss {row['miss_id']}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        g, rest = _extract_global_flags(raw_argv)
    except ConfigError as exc:
        print(f"summon config error: {exc}", file=sys.stderr)
        return 2

    if g["version"]:
        print(f"summon {__version__}")
        return 0

    if not rest and g["help"]:
        print(TOP_HELP, end="")
        return 0

    if not rest and sys.stdin.isatty():
        print(
            "Usage: summon review [--topic <route>] [--to <advisor[,advisor2]>] [--plan <file>] \"<question>\"\n"
            "Example: summon review --topic plan --plan PLAN.md \"Check ablation design before running\"\n"
            "Run `summon --help` or `summon routes` for details."
        )
        return 0

    sub = "review"
    if rest and not rest[0].startswith("-"):
        first = rest[0]
        if first in SUBCOMMANDS:
            sub = first
            rest = rest[1:]
        else:
            near = difflib.get_close_matches(first, list(SUBCOMMANDS), n=1, cutoff=0.75)
            if near and len(rest) == 1:
                print(
                    f"summon: unknown subcommand {first!r}. Did you mean `summon {near[0]}`? "
                    f"To ask a single-word question, run `summon review {first!r}`.",
                    file=sys.stderr,
                )
                return 2

    try:
        try:
            config = load_config(g["config"])
        except ConfigError as exc:
            if sub != "hook":
                raise
            # A Stop hook that exits non-zero can block the agent's turn; a broken config must not.
            if g["debug"]:
                _eprint(f"[summon hook debug] fail-open on config error: {exc}", quiet=False)
            return 0
        ledger = Ledger()
        if sub == "route":
            return _cmd_route(rest, g, config)
        if sub == "routes":
            return _cmd_routes(rest, g, config)
        if sub == "hook":
            return _cmd_hook(rest, g, config)
        if sub == "doctor":
            return _cmd_doctor(rest, g, config)
        if sub == "log":
            return _cmd_log(rest, g, ledger)
        if sub == "rate":
            return _cmd_rate(rest, g, ledger)
        if sub == "miss":
            return _cmd_miss(rest, g, ledger)
        return _cmd_review(rest, g, config, ledger)
    except (ConfigError, RoutingError) as exc:
        print(f"summon: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2


if __name__ == "__main__":
    raise SystemExit(main())
