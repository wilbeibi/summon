"""Command-line interface for summon."""

from __future__ import annotations

import argparse
from dataclasses import replace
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
    parent_is_interactive_shell,
)
from .bundle import CallerIdentity, TurnFacts
from .config import Config, ConfigError, config_dir, load_config
from .engine import (
    ConsultRequest,
    PanelResult,
    build_bundle_and_contract,
    enforce_budget,
    execute_consultation,
    propose_consultation,
    resolve_run_access,
)
from .hook import handle_stop_hook
from .ledger import Ledger
from .router import RouteDecision, RoutingContext, RoutingError, parse_target_list, resolve_route

SUBCOMMANDS = ("review", "ask", "run", "confirm", "skip", "route", "routes", "budget", "hook", "doctor", "log", "rate", "gc")

TOP_HELP = """\
summon - task-routed cross-model review and delegated execution for coding agents

Examples:
  # Propose a read-only parallel review on a plan (0 tokens until confirmed)
  summon review --propose --topic plan --plan PLAN.md "Check invariants and simpler alternatives"

  # Propose delegating a single-writer action (e.g. computer-use to codex)
  summon run --topic computer-use "Click Export in Safari and verify ~/Downloads/report.csv"

  # Confirm, retarget, or skip a pending proposal
  summon confirm prop_20261201T173000Z_a1b2c3
  summon confirm prop_20261201T173000Z_a1b2c3 --to codex
  summon skip prop_20261201T173000Z_a1b2c3 --reason "trivial config tweak"

  # Run immediately (-y bypasses propose gate)
  summon review -y --to fable,codex-astra --plan DESIGN.md "Stress-test invariants and cost caps"

Subcommands:
  review    Propose or run read-only single/parallel review (default)
  run       Propose or run single-writer delegated execution (e.g. computer-use)
  confirm   Approve (or retarget with --to) a proposal and execute it
  skip      Reject a proposal and record negative training label
  route     Dry-run task routing and rolling budget checks
  routes    List configured task routes, fanout, and advisor caps
  budget    Inspect rolling 1h / 5h advisor call usage vs caps
  hook      Run lifecycle hook integration (`summon hook stop`)
  doctor    Verify subscription auth modes, CLI binaries, and config
  log       Show recent proposals, decisions, consultations, and ratings
  rate      Record post-hoc quality rating (`summon rate <advice_id> useful|noise`)
  gc        Remove stale Stop-hook claim files (`summon gc --days 7`)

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


def _why_not_typed_by_a_person(detected: CallerIdentity, identity: CallerIdentity) -> str:
    """Return "" when a person typed this command at a shell prompt, otherwise the missing evidence."""
    if detected.caller != "human":
        return f"called from {detected.caller}"
    if identity.caller != "human":
        return f"--caller {identity.caller}"
    if not sys.stdin.isatty():
        return "stdin is not a terminal"
    if not parent_is_interactive_shell():
        return "not started from an interactive shell prompt; if you typed this yourself, rerun with -y"
    return ""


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


def _print_panel_result(panel: PanelResult, decision: RouteDecision, g: dict[str, Any], *, action: str = "review", proposal_id: str = "") -> int:
    all_failed = panel.agreement == "ERROR"
    if g["json"]:
        print(
            json.dumps(
                {
                    "action": action,
                    "panel_id": panel.panel_id,
                    "proposal_id": proposal_id or None,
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
        label = "status" if action == "run" else "verdict"
        _eprint(
            f"[summon] action={action} panel={panel.panel_id} ids={ids} {label}={panel.verdict} agreement={panel.agreement} ({panel.duration_ms} ms)",
            quiet=g["quiet"],
        )
    print(panel.formatted_output)
    return 0


def _run_and_print(config: Config, ledger: Ledger, req: ConsultRequest, g: dict[str, Any]) -> int:
    adv_labels = ", ".join(f"{s.advisor_id}({s.runner}:{s.model})" for s in req.decision.advisors)
    if req.action == "run":
        mode_tag = f"run:{req.access}"
    else:
        mode_tag = "plan/no-tools" if req.access == "no_tools" else "repo-readonly"
    _eprint(
        f"[summon] route={req.decision.route_name} ({req.decision.matched_by}) -> [{adv_labels}] mode={mode_tag}",
        quiet=g["quiet"],
    )
    panel = execute_consultation(config, ledger, req)
    return _print_panel_result(panel, req.decision, g, action=req.action, proposal_id=req.proposal_id)


def _dispatch_with_approval(
    config: Config,
    ledger: Ledger,
    req: ConsultRequest,
    detected: CallerIdentity,
    g: dict[str, Any],
    *,
    yes: bool,
    propose: bool,
) -> int:
    held = "" if yes else _why_not_typed_by_a_person(detected, req.identity)
    should_propose = propose or (config.approval.mode == "propose" and bool(held))
    prop_id = ""
    cur_bstat = None
    if should_propose or config.approval.mode == "propose":
        prop_row, cur_bstat = propose_consultation(config, ledger, req)
        prop_id = str(prop_row["proposal_id"])

    if should_propose:
        held_reason = "" if propose else held
        decision = req.decision
        assert cur_bstat is not None
        if req.action == "run":
            cost_mode = f"run (single-writer, access={req.access})"
        else:
            cost_mode = "single-pass (--no-tools)" if req.access == "no_tools" else "read-only repo tools"
        targets_str = ", ".join(
            f"{s.advisor_id} ({s.runner}:{s.model}, {cur_bstat.calls_5h.get(s.advisor_id, 0)}/{s.max_calls_per_5h} used in 5h)"
            for s in decision.advisors
        )
        if g["json"]:
            payload: dict[str, Any] = {
                "status": "proposal_created",
                "proposal_id": prop_id,
                "action": req.action,
                "access": req.access,
                "route": decision.route_name,
                "matched_by": decision.matched_by,
                "proposed_advisors": list(decision.advisor_ids),
                "cost_mode": cost_mode,
                "confirm_cmd": f"summon confirm {prop_id}",
                "skip_cmd": f"summon skip {prop_id}",
            }
            if held_reason:
                payload["held"] = held_reason
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        print(f"[summon proposal {prop_id}] APPROVAL REQUIRED (0 tokens spent)")
        print(f"  action:   {req.action}")
        print(f"  route:    {decision.route_name} ({decision.matched_by})")
        print(f"  summon:   {targets_str}")
        print(f"  mode:     {cost_mode}" + (f", plan={req.plan_path}" if req.plan_path else ""))
        if req.question:
            print(f"  task:     {req.question[:180]}")
        if held_reason:
            print(f"  held:     {held_reason}")
        print("Ask the user to confirm before running:")
        print(f"  Approve as-is:    summon confirm {prop_id}")
        print(f"  Change target:    summon confirm {prop_id} --to <advisor>")
        print(f"  Skip / decline:   summon skip {prop_id} --reason \"not needed\"")
        return 0

    if prop_id:
        ledger.record_decision(
            proposal_id=prop_id,
            decision="approved",
            proposed_advisors=req.decision.advisor_ids,
            final_advisors=req.decision.advisor_ids,
            route=req.decision.route_name,
            implicit=True,
        )
        req = replace(req, proposal_id=prop_id)

    return _run_and_print(config, ledger, req, g)


def _cmd_route(rest: list[str], g: dict[str, Any], config: Config, ledger: Ledger) -> int:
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
    prompt_text = question if question else (facts.user_requests[-1] if facts.user_requests else "")
    bstat = ledger.budget_status(config)
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=ns.model_hint.strip() or facts.caller_model or identity.caller_model,
        explicit_to=parse_target_list(ns.to),
        explicit_topic=ns.topic,
        tools_used=tuple(facts.tools_used),
        paths_touched=tuple(facts.turn_edited_files + facts.turn_read_files),
        cwd=identity.cwd,
        prompt_text=prompt_text,
        exhausted_advisors=bstat.exhausted_advisors,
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
        "budget_skipped": list(decision.budget_skipped),
        "approval_mode": config.approval.mode,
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
        print(f"approval:   {config.approval.mode}")
        if decision.skipped:
            print(f"skipped:    {', '.join(decision.skipped)} (self-exclusion)")
        if decision.budget_skipped:
            print(f"budget_cap: {', '.join(decision.budget_skipped)} (at 5h cap)")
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
        "approval_mode": config.approval.mode,
        "max_calls_per_hour": config.budget.max_calls_per_hour,
        "defaults": list(config.default_advisors),
        "classifier": config.classifier.mode,
        "advisors": {
            k: {
                "runner": v.runner,
                "model": v.model,
                "effort": v.effort,
                "max_calls_per_5h": v.max_calls_per_5h,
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
                "callers": list(r.callers),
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
            callers = ",".join(r.callers) if r.callers else "*"
            print(f"{r.name}\tfanout={r.fanout}\t{callers}\t{','.join(r.advisors)}\t{r.description}")
        return 0

    src = str(config.source_path) if config.source_path else "built-in defaults"
    print(f"Config: {src} (approval={config.approval.mode}, max_calls_per_hour={config.budget.max_calls_per_hour})\n")
    print("Task Routes:")
    for r in config.routes:
        callers = f"callers={','.join(r.callers)}" if r.callers else "callers=any"
        aliases = f" (aliases: {', '.join(r.aliases)})" if r.aliases else ""
        print(f"  - {r.name}{aliases}: {' -> '.join(r.advisors)} [fanout={r.fanout}, {callers}]")
        if r.description:
            print(f"      {r.description}")
    print("\nAdvisor Profiles:")
    for k, v in config.advisors.items():
        print(f"  - {k}: runner={v.runner}, model={v.model}, effort={v.effort}, cap={v.max_calls_per_5h}/5h")
    return 0


def _cmd_budget(rest: list[str], g: dict[str, Any], config: Config, ledger: Ledger) -> int:
    if g["help"] or rest:
        print("Usage: summon budget [--json]\n\nShow rolling 1h and 5h advisor usage against configured caps.")
        return 0
    bstat = ledger.budget_status(config)
    payload = {
        "calls_last_1h": bstat.calls_1h,
        "max_calls_per_hour": bstat.max_1h,
        "over_1h_cap": bstat.over_1h,
        "advisors_5h": {
            k: {"used": bstat.calls_5h.get(k, 0), "max_5h": spec.max_calls_per_5h}
            for k, spec in config.advisors.items()
        },
    }
    if g["json"]:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"Global 1h window: {bstat.calls_1h}/{bstat.max_1h} calls")
    for k, spec in config.advisors.items():
        used = bstat.calls_5h.get(k, 0)
        flag = " [AT CAP]" if k in bstat.exhausted_advisors else ""
        print(f"  {k:<8} ({spec.runner}:{spec.model}): {used}/{spec.max_calls_per_5h} in last 5h{flag}")
    return 0


def _cmd_review(rest: list[str], g: dict[str, Any], config: Config, ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon review", add_help=False)
    _add_query_flags(p)
    p.add_argument("-y", "--yes", action="store_true", help="Execute immediately without waiting for proposal confirmation")
    p.add_argument("--propose", action="store_true", help="Emit a 0-token confirmation proposal even if approval.mode='auto'")
    p.add_argument("--no-tools", action="store_true", help="Single-pass critique with advisor repo tools disabled (lowest cost)")
    p.add_argument("--with-tools", action="store_true", help="Enable read-only repo tools even when --plan is passed")
    p.add_argument("--timeout", type=int, default=0, help="Override advisor timeout in seconds")
    p.add_argument("--dry-run", action="store_true", help="Build context bundle and resolve route without calling advisor")
    p.add_argument("-f", "--force", action="store_true", help="Bypass recursion and rolling budget caps")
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

    access = "no_tools" if (ns.no_tools or (plan_path_str and not ns.with_tools)) else "readonly"

    detected = detect_caller_from_env(cwd_override=ns.cwd)
    identity, facts = _resolve_caller_and_facts(ns, detected)
    latest_user = facts.user_requests[-1] if facts.user_requests else ""
    prompt_text = "\n".join(part for part in (question, ns.reconcile) if part).strip() or latest_user

    bstat = ledger.budget_status(config)
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=ns.model_hint.strip() or facts.caller_model or identity.caller_model,
        explicit_to=parse_target_list(ns.to),
        explicit_topic=ns.topic,
        tools_used=tuple(facts.tools_used),
        paths_touched=tuple(facts.turn_edited_files + facts.turn_read_files),
        cwd=identity.cwd,
        prompt_text=prompt_text,
        exhausted_advisors=frozenset() if ns.force else bstat.exhausted_advisors,
    )
    decision = resolve_route(config, rctx)
    req = ConsultRequest(
        identity=identity,
        facts=facts,
        decision=decision,
        action="review",
        question=question,
        reconcile=ns.reconcile,
        plan_path=plan_path_str,
        access=access,
        timeout_override=ns.timeout,
        trigger="reconcile" if ns.reconcile.strip() else "ask:direct",
        force=ns.force,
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
                        "contract": contract,
                        "bundle": bundle,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"# Route: {decision.route_name} ({decision.matched_by}) -> {','.join(decision.advisor_ids)} [access={access}]\n")
            print(contract)
            print()
            print(bundle)
        return 0

    return _dispatch_with_approval(config, ledger, req, detected, g, yes=ns.yes, propose=ns.propose)


def _cmd_run(rest: list[str], g: dict[str, Any], config: Config, ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon run", add_help=False)
    _add_query_flags(p)
    p.add_argument("-y", "--yes", action="store_true", help="Execute immediately without waiting for proposal confirmation")
    p.add_argument("--propose", action="store_true", help="Emit a 0-token confirmation proposal even if approval.mode='auto'")
    p.add_argument("--access", default="", choices=["", "workspace", "full"], help="Execution access policy (workspace|full)")
    p.add_argument("--timeout", type=int, default=0, help="Override executor timeout in seconds")
    p.add_argument("--dry-run", action="store_true", help="Resolve route, access policy, and bundle without calling CLI")
    p.add_argument("-f", "--force", action="store_true", help="Bypass recursion, rolling budget caps, and run_access policy")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)

    depth = os.environ.get("ADVISE_DEPTH", "").strip()
    if depth and depth != "0" and not ns.force:
        _eprint("summon: skipped recursive call because ADVISE_DEPTH is set (pass --force to override).", g["quiet"])
        return 0

    explicit_to = parse_target_list(ns.to)
    if len(explicit_to) > 1:
        raise ConfigError("`summon run` accepts at most one target executor (single-writer invariant).")

    task = " ".join(ns.question).strip()
    if not task and not sys.stdin.isatty():
        task = sys.stdin.read().strip()

    plan_path_str = ""
    if ns.plan:
        pfile = Path(ns.plan).expanduser()
        if not pfile.is_file():
            raise ConfigError(f"plan file not found at {pfile}. Pass an existing file to --plan.")
        plan_path_str = str(pfile.resolve())
    if not task and not plan_path_str:
        raise ConfigError("`summon run` requires a task description or `--plan <file>`.")

    detected = detect_caller_from_env(cwd_override=ns.cwd)
    identity, facts = _resolve_caller_and_facts(ns, detected)
    bstat = ledger.budget_status(config)
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=ns.model_hint.strip() or facts.caller_model or identity.caller_model,
        explicit_to=explicit_to,
        explicit_topic=ns.topic,
        tools_used=tuple(facts.tools_used),
        paths_touched=tuple(facts.turn_edited_files + facts.turn_read_files),
        cwd=identity.cwd,
        prompt_text=task or (facts.user_requests[-1] if facts.user_requests else ""),
        exhausted_advisors=frozenset() if ns.force else bstat.exhausted_advisors,
    )
    raw_decision = resolve_route(config, rctx)
    decision = replace(
        raw_decision,
        advisor_ids=(raw_decision.advisor_id,),
        advisors=(raw_decision.advisor,),
    )
    access = resolve_run_access(config, decision, requested=ns.access, force=ns.force)
    req = ConsultRequest(
        identity=identity,
        facts=facts,
        decision=decision,
        action="run",
        question=task,
        plan_path=plan_path_str,
        access=access,
        timeout_override=ns.timeout,
        trigger="run:direct",
        force=ns.force,
    )

    if ns.dry_run:
        bundle, contract = build_bundle_and_contract(req)
        if g["json"]:
            print(
                json.dumps(
                    {
                        "action": "run",
                        "route": decision.route_name,
                        "matched_by": decision.matched_by,
                        "advisor": decision.advisor_id,
                        "access": access,
                        "contract": contract,
                        "bundle": bundle,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"# Run: {decision.route_name} ({decision.matched_by}) -> {decision.advisor_id} [access={access}]\n")
            print(contract)
            print()
            print(bundle)
        return 0

    return _dispatch_with_approval(config, ledger, req, detected, g, yes=ns.yes, propose=ns.propose)


def _cmd_confirm(rest: list[str], g: dict[str, Any], config: Config, ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon confirm", add_help=False)
    p.add_argument("proposal_id", help="Proposal ID from `summon` (e.g. prop_...)")
    p.add_argument("--to", action="append", default=[], help="Override target advisor(s), e.g. --to codex or --to fable,codex-astra")
    p.add_argument("--no-tools", action="store_true", help="Force single-pass mode without repo tools (review only)")
    p.add_argument("--with-tools", action="store_true", help="Enable read-only repo tools (review only)")
    p.add_argument("--access", default="", choices=["", "workspace", "full"], help="Override execution access policy (run only)")
    p.add_argument("--timeout", type=int, default=0, help="Override timeout in seconds")
    p.add_argument("-f", "--force", action="store_true", help="Re-run even if already decided or at budget cap")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)

    prop = ledger.find_proposal(ns.proposal_id)
    if prop is None:
        raise ConfigError(f"proposal {ns.proposal_id!r} not found in events.jsonl. Run `summon log` to list recent proposals.")
    full_pid = str(prop["proposal_id"])
    existing = ledger.find_decision(full_pid)
    if existing is not None and not ns.force:
        raise ConfigError(
            f"proposal {full_pid} was already decided ({existing.get('decision')}). Pass --force to run it again."
        )

    action = str(prop.get("action") or "review")
    proposed_ids = tuple(prop.get("proposed_advisors") or ())
    target_ids = parse_target_list(ns.to) or proposed_ids
    if not target_ids:
        raise ConfigError(f"proposal {full_pid} has no advisors recorded; pass `--to <advisor>`.")
    if action == "run" and len(target_ids) > 1:
        raise ConfigError("`summon run` proposals accept at most one target executor (single-writer invariant).")

    route_name = str(prop.get("route") or "")
    rctx = RoutingContext(
        caller=str(prop.get("caller") or "human"),
        caller_model=str(prop.get("caller_model") or ""),
        explicit_to=target_ids,
        explicit_topic=route_name if route_name not in ("explicit", "default", "") else None,
        cwd=str(prop.get("cwd") or os.getcwd()),
    )
    decision = resolve_route(config, rctx)
    attributed = replace(
        decision,
        route_name=route_name or decision.route_name,
        matched_by=str(prop.get("matched_by") or decision.matched_by),
    )

    decision_label = "redirected" if decision.advisor_ids != proposed_ids else "approved"
    identity = CallerIdentity(
        caller=str(prop.get("caller") or "human"),
        session_id=str(prop.get("session_id") or ""),
        caller_model=str(prop.get("caller_model") or ""),
        turn_key=str(prop.get("turn_key") or ""),
        cwd=str(prop.get("cwd") or os.getcwd()),
    )
    plan_path_str = str(prop.get("plan_path") or "")
    if plan_path_str and action == "review":
        excerpt = str(prop.get("prompt_excerpt") or "").strip()
        facts = TurnFacts(user_requests=[excerpt] if excerpt else [], caller_model=identity.caller_model)
    else:
        facts = collect_turn_facts(identity)

    if action == "run":
        requested_access = ns.access or str(prop.get("access") or "")
        access = resolve_run_access(config, attributed, requested=requested_access, force=ns.force)
    else:
        prop_access = str(prop.get("access") or ("no_tools" if prop.get("no_tools") else "readonly"))
        if ns.no_tools:
            access = "no_tools"
        elif ns.with_tools:
            access = "readonly"
        else:
            access = prop_access

    req = ConsultRequest(
        identity=identity,
        facts=facts,
        decision=attributed,
        action=action,
        question=str(prop.get("question") or ""),
        reconcile=str(prop.get("reconcile") or ""),
        plan_path=plan_path_str,
        access=access,
        timeout_override=ns.timeout,
        trigger=f"confirm:{decision_label}",
        proposal_id=full_pid,
        force=ns.force,
    )
    # Check budget before recording decision so a budget refusal does not lock out the proposal.
    enforce_budget(config, decision.advisor_ids, ledger, force=ns.force)
    ledger.record_decision(
        proposal_id=full_pid,
        decision=decision_label,
        proposed_advisors=proposed_ids,
        final_advisors=decision.advisor_ids,
        route=attributed.route_name,
    )
    return _run_and_print(config, ledger, req, g)


def _cmd_skip(rest: list[str], g: dict[str, Any], ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon skip", add_help=False)
    p.add_argument("proposal_id", help="Proposal ID from `summon` (e.g. prop_...)")
    p.add_argument("--reason", default="", help="Optional reason why the consultation was skipped")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)

    prop = ledger.find_proposal(ns.proposal_id)
    if prop is None:
        raise ConfigError(f"proposal {ns.proposal_id!r} not found in events.jsonl.")
    full_pid = str(prop["proposal_id"])
    ledger.record_decision(
        proposal_id=full_pid,
        decision="rejected",
        proposed_advisors=tuple(prop.get("proposed_advisors") or ()),
        final_advisors=(),
        route=str(prop.get("route") or ""),
        reason=ns.reason,
    )
    if g["json"]:
        print(json.dumps({"ok": True, "proposal_id": full_pid, "decision": "rejected", "reason": ns.reason}))
    elif not g["quiet"]:
        print(f"Skipped proposal {full_pid} (recorded decision='rejected' for training log).")
    return 0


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


def _cmd_doctor(rest: list[str], g: dict[str, Any], config: Config, ledger: Ledger) -> int:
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
            f"loaded {len(config.routes)} routes, {len(config.advisors)} advisors, approval={config.approval.mode} from {cfg_src}",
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

    bstat = ledger.budget_status(config)
    checks.append(DoctorCheck("budget_1h", not bstat.over_1h, f"{bstat.calls_1h}/{bstat.max_1h} calls used in last 1h"))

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


def _cmd_log(rest: list[str], g: dict[str, Any], ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon log", add_help=False)
    p.add_argument("-n", "--limit", type=int, default=20, help="Number of recent events to show (default: 20)")
    p.add_argument("--gates", action="store_true", help="Include per-turn Stop-hook gate rows (hidden by default)")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    rows = ledger.read_events(limit=0)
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
        if kind == "proposal":
            advs = ",".join(r.get("proposed_advisors") or [])
            print(f"{r.get('at','')}  proposal {r.get('proposal_id','')}  {r.get('caller','?')}->[{advs}] [{r.get('route','?')}]")
        elif kind == "decision":
            fin = ",".join(r.get("final_advisors") or []) or "-"
            print(f"{r.get('at','')}  decision {r.get('proposal_id','')}  {r.get('decision','?')} -> [{fin}]")
        elif kind == "rating":
            print(f"{r.get('at','')}  rating   {r.get('advice_id','')}  label={r.get('label','')}")
        elif kind == "gate":
            adv = f"  {r['advice_id']}" if r.get("advice_id") else ""
            print(f"{r.get('at','')}  gate     {r.get('caller','?')} {r.get('outcome','?')} ({r.get('reason','')}){adv}")
        else:
            err = f" err={r['error_message'][:60]}" if r.get("error_message") else ""
            act = r.get("action") or "review"
            tag = "run     " if act == "run" else "consult "
            label = "status" if act == "run" else "verdict"
            print(
                f"{r.get('at','')}  {tag} {r.get('advice_id','')}  "
                f"{r.get('caller','?')}->{r.get('advisor','?')} [{r.get('route','?')}]  "
                f"{label}={r.get('verdict') or r.get('status','?')} ({r.get('duration_ms',0)}ms){err}"
            )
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


def _cmd_gc(rest: list[str], g: dict[str, Any], ledger: Ledger) -> int:
    p = argparse.ArgumentParser(prog="summon gc", add_help=False)
    p.add_argument("--days", type=float, default=7.0, help="Delete claim files older than N days (default: 7)")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    removed = ledger.gc_claims(days=ns.days)
    if g["json"]:
        print(json.dumps({"removed_claims": removed, "older_than_days": ns.days}))
    elif not g["quiet"]:
        print(f"Removed {removed} claim file(s) older than {ns.days:g} days.")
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
        config = load_config(g["config"])
        ledger = Ledger()
        if sub == "run":
            return _cmd_run(rest, g, config, ledger)
        if sub == "confirm":
            return _cmd_confirm(rest, g, config, ledger)
        if sub == "skip":
            return _cmd_skip(rest, g, ledger)
        if sub == "route":
            return _cmd_route(rest, g, config, ledger)
        if sub == "routes":
            return _cmd_routes(rest, g, config)
        if sub == "budget":
            return _cmd_budget(rest, g, config, ledger)
        if sub == "hook":
            return _cmd_hook(rest, g, config)
        if sub == "doctor":
            return _cmd_doctor(rest, g, config, ledger)
        if sub == "log":
            return _cmd_log(rest, g, ledger)
        if sub == "rate":
            return _cmd_rate(rest, g, ledger)
        if sub == "gc":
            return _cmd_gc(rest, g, ledger)
        return _cmd_review(rest, g, config, ledger)
    except (ConfigError, RoutingError) as exc:
        print(f"summon: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2


if __name__ == "__main__":
    raise SystemExit(main())
