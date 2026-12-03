"""Command-line interface for summon."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import difflib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

from . import __version__
from .bundle import (
    CallerIdentity,
    assemble_bundle,
    assemble_plan_bundle,
    build_advisor_contract,
    collect_git_summary,
    collect_turn_facts,
    detect_caller_from_env,
    parent_is_interactive_shell,
)
from .config import Config, ConfigError, config_dir, load_config, state_dir
from .hook import handle_stop_hook
from .router import RoutingContext, RoutingError, parse_target_list, resolve_route
from .runners import (
    append_event,
    compute_budget_status,
    find_decision_for_proposal,
    find_proposal,
    new_advice_id,
    new_proposal_id,
    read_events,
    run_advisor_panel,
    run_deep_hc_advisor,
)

SUBCOMMANDS = ("review", "ask", "confirm", "skip", "route", "routes", "budget", "hook", "doctor", "log", "rate", "gc")

TOP_HELP = """\
summon - task-routed cross-model advisor for coding agents

Examples:
  # Propose consulting Fable + Carbon on an experiment/architecture plan (0 tokens until confirmed)
  summon review --propose --topic plan --plan PLAN.md "Check ablation controls before Neon runs training"

  # Confirm, retarget, or skip a pending proposal (logs supervised training label)
  summon confirm prop_20261201T173000Z_a1b2c3
  summon confirm prop_20261201T173000Z_a1b2c3 --to carbon
  summon skip prop_20261201T173000Z_a1b2c3 --reason "trivial config tweak"

  # Run immediately (-y bypasses propose gate) against multiple advisors in parallel
  summon review -y --to fable,carbon --plan DESIGN.md "Stress-test invariants and cost caps"

Subcommands:
  review    Propose or run single/multi-advisor consultation (default)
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


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    p.add_argument("--topic", help="Task domain route or alias (e.g. plan, experiment, computer-use, infra, prose)")
    p.add_argument("--to", action="append", default=[], help="Advisor ID(s), comma-separated or repeatable (e.g. fable,carbon)")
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
    args: argparse.Namespace, detected: CallerIdentity, include_ambient_session: bool = True,
) -> tuple[CallerIdentity, Any]:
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
    prompt_text = question if question else (facts.user_requests[-1] if facts.user_requests else "")
    bstat = compute_budget_status(config)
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


def _cmd_budget(rest: list[str], g: dict[str, Any], config: Config) -> int:
    if g["help"] or rest:
        print("Usage: summon budget [--json]\n\nShow rolling 1h and 5h advisor usage against configured caps.")
        return 0
    bstat = compute_budget_status(config)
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


def _enforce_budget_or_raise(config: Config, selected_ids: tuple[str, ...], force: bool) -> None:
    if force:
        return
    bstat = compute_budget_status(config)
    if bstat.over_1h:
        raise ConfigError(
            f"hourly budget cap reached ({bstat.calls_1h}/{bstat.max_1h} advisor calls in last 1h). "
            "Wait for the rolling window or pass --force to override."
        )
    over_5h = [a for a in selected_ids if a in bstat.exhausted_advisors]
    if over_5h:
        detail = ", ".join(f"{a} ({bstat.calls_5h[a]}/{config.advisors[a].max_calls_per_5h})" for a in over_5h)
        raise ConfigError(
            f"5h quota cap reached for {detail}. "
            "Choose another advisor via `--to <advisor>` or pass `--force` to override."
        )


def _execute_consultation(
    *,
    config: Config,
    g: dict[str, Any],
    identity: CallerIdentity,
    facts: Any,
    decision: Any,
    question: str,
    reconcile: str,
    plan_path_str: str,
    no_tools: bool,
    deep: bool,
    keep_session: bool,
    timeout_override: int,
    trigger_kind: str,
    proposal_id: str = "",
) -> int:
    if plan_path_str:
        plan_file = Path(plan_path_str).expanduser()
        if not plan_file.is_file():
            raise ConfigError(f"plan file not found at {plan_file}. Check the path passed to --plan.")
        bundle = assemble_plan_bundle(identity, facts, plan_file, question=question, reconcile_evidence=reconcile)
    else:
        git_summary = collect_git_summary(identity.cwd, facts.turn_edited_files)
        bundle = assemble_bundle(identity, facts, git_summary, question=question, reconcile_evidence=reconcile)

    contract = build_advisor_contract(decision.focus, no_tools=no_tools)
    adv_labels = ", ".join(f"{s.advisor_id}({s.runner}:{s.model})" for s in decision.advisors)
    mode_tag = "plan/no-tools" if no_tools else ("deep-hc" if deep else "repo-readonly")
    _eprint(
        f"[summon] route={decision.route_name} ({decision.matched_by}) -> [{adv_labels}] mode={mode_tag}",
        quiet=g["quiet"],
    )

    if deep and len(decision.advisors) == 1:
        t_sec = timeout_override if timeout_override > 0 else decision.advisor.timeout_seconds
        single = run_deep_hc_advisor(
            decision.advisor,
            contract,
            bundle,
            cwd=identity.cwd,
            timeout_s=t_sec,
            keep_session=keep_session,
        )
        from .runners import synthesize_panel_output
        panel = synthesize_panel_output([(decision.advisor, single)], single.duration_ms)
    else:
        panel = run_advisor_panel(
            decision.advisors,
            contract,
            bundle,
            cwd=identity.cwd,
            timeout_override=timeout_override,
            no_tools=no_tools,
        )

    for spec, res in zip(decision.advisors, panel.results):
        row: dict[str, Any] = {
            "kind": "consult",
            "advice_id": res.advice_id,
            "at": _utc_now(),
            "trigger": trigger_kind,
            "caller": identity.caller,
            "caller_model": facts.caller_model or identity.caller_model,
            "session_id": identity.session_id,
            "turn_key": identity.turn_key,
            "cwd": identity.cwd,
            "route": decision.route_name,
            "matched_by": decision.matched_by,
            "panel_size": len(decision.advisors),
            "panel_agreement": panel.agreement,
            "advisor": spec.advisor_id,
            "runner": spec.runner,
            "advisor_model": spec.model,
            "no_tools": no_tools,
            "plan_path": plan_path_str,
            "mode": res.mode,
            "status": res.status,
            "verdict": res.verdict,
            "duration_ms": res.duration_ms,
            "exit_code": res.exit_code,
        }
        if proposal_id:
            row["proposal_id"] = proposal_id
        append_event(row)

    all_failed = panel.agreement == "ERROR"
    if g["json"]:
        print(
            json.dumps(
                {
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
        _eprint(f"summon error: {panel.formatted_output}. Run `summon doctor` to check CLI auth.", quiet=False)
        return 1

    if not g["plain"]:
        ids = ",".join(r.advice_id for r in panel.results)
        _eprint(
            f"[summon] ids={ids} verdict={panel.verdict} agreement={panel.agreement} ({panel.duration_ms} ms)",
            quiet=g["quiet"],
        )
    print(panel.formatted_output)
    return 0


def _cmd_review(rest: list[str], g: dict[str, Any], config: Config) -> int:
    p = argparse.ArgumentParser(prog="summon review", add_help=False)
    _add_query_flags(p)
    p.add_argument("-y", "--yes", action="store_true", help="Execute immediately without waiting for proposal confirmation")
    p.add_argument("--propose", action="store_true", help="Emit a 0-token confirmation proposal even if approval.mode='auto'")
    p.add_argument("--no-tools", action="store_true", help="Single-pass critique with advisor repo tools disabled (lowest cost)")
    p.add_argument("--with-tools", action="store_true", help="Enable read-only repo tools even when --plan is passed")
    p.add_argument("--deep", action="store_true", help="Run interactive read-only hc background session when inside Herdr")
    p.add_argument("--keep-session", action="store_true", help="Keep --deep hc terminal alive after reading verdict")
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

    # Plan reviews default to low-cost single-pass (--no-tools) unless --with-tools is explicitly requested.
    no_tools = bool(ns.no_tools or (plan_path_str and not ns.with_tools))

    detected = detect_caller_from_env(cwd_override=ns.cwd)
    identity, facts = _resolve_caller_and_facts(ns, detected)
    latest_user = facts.user_requests[-1] if facts.user_requests else ""
    prompt_text = "\n".join(part for part in (question, ns.reconcile) if part).strip() or latest_user

    bstat = compute_budget_status(config)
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

    if ns.dry_run:
        if plan_path_str:
            bundle = assemble_plan_bundle(identity, facts, Path(plan_path_str), question=question, reconcile_evidence=ns.reconcile)
        else:
            bundle = assemble_bundle(identity, facts, collect_git_summary(identity.cwd, facts.turn_edited_files), question=question, reconcile_evidence=ns.reconcile)
        contract = build_advisor_contract(decision.focus, no_tools=no_tools)
        if g["json"]:
            print(
                json.dumps(
                    {
                        "route": decision.route_name,
                        "matched_by": decision.matched_by,
                        "advisors": list(decision.advisor_ids),
                        "no_tools": no_tools,
                        "contract": contract,
                        "bundle": bundle,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"# Route: {decision.route_name} ({decision.matched_by}) -> {','.join(decision.advisor_ids)} [no_tools={no_tools}]\n")
            print(contract)
            print()
            print(bundle)
        return 0

    _enforce_budget_or_raise(config, decision.advisor_ids, force=ns.force)

    held = "" if ns.yes else _why_not_typed_by_a_person(detected, identity)
    should_propose = ns.propose or (config.approval.mode == "propose" and bool(held))
    prop_id = ""
    if should_propose or config.approval.mode == "propose":
        prop_id = new_proposal_id()
        prop_row = {
            "kind": "proposal",
            "proposal_id": prop_id,
            "at": _utc_now(),
            "caller": identity.caller,
            "caller_model": rctx.caller_model,
            "session_id": identity.session_id,
            "turn_key": identity.turn_key,
            "cwd": identity.cwd,
            "route": decision.route_name,
            "matched_by": decision.matched_by,
            "proposed_advisors": list(decision.advisor_ids),
            "tools_used": list(facts.tools_used[:15]),
            "turn_edited_files": list(facts.turn_edited_files[:15]),
            "turn_ran_verification": facts.turn_ran_verification,
            "tail_failures": facts.tail_consecutive_failures,
            "prompt_excerpt": latest_user[:600],
            "question": question,
            "reconcile": ns.reconcile,
            "plan_path": plan_path_str,
            "no_tools": no_tools,
            "deep": bool(ns.deep),
        }
        append_event(prop_row)
    if should_propose:
        cost_mode = "single-pass (--no-tools)" if no_tools else "read-only repo tools"
        targets_str = ", ".join(
            f"{s.advisor_id} ({s.runner}:{s.model}, {bstat.calls_5h.get(s.advisor_id, 0)}/{s.max_calls_per_5h} used in 5h)"
            for s in decision.advisors
        )
        if g["json"]:
            print(
                json.dumps(
                    {
                        "status": "proposal_created",
                        "proposal_id": prop_id,
                        "route": decision.route_name,
                        "matched_by": decision.matched_by,
                        "proposed_advisors": list(decision.advisor_ids),
                        "cost_mode": cost_mode,
                        "confirm_cmd": f"summon confirm {prop_id}",
                        "skip_cmd": f"summon skip {prop_id}",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"[summon proposal {prop_id}] APPROVAL REQUIRED (0 tokens spent)")
            print(f"  route:    {decision.route_name} ({decision.matched_by})")
            print(f"  summon:   {targets_str}")
            print(f"  cost:     {cost_mode}" + (f", plan={plan_path_str}" if plan_path_str else ""))
            if question:
                print(f"  reason:   {question[:180]}")
            if held and not ns.propose:
                print(f"  held:     {held}")
            print("Ask the user to confirm before running:")
            print(f"  Approve as-is:    summon confirm {prop_id}")
            print(f"  Change advisor:   summon confirm {prop_id} --to <advisor[,advisor2]>")
            print(f"  Skip / decline:   summon skip {prop_id} --reason \"not needed\"")
        return 0

    if prop_id:
        # -y or a person at a shell prompt is the approval; record it so direct runs keep their training label.
        append_event(
            {
                "kind": "decision",
                "proposal_id": prop_id,
                "at": _utc_now(),
                "decision": "approved",
                "implicit": True,
                "proposed_advisors": list(decision.advisor_ids),
                "final_advisors": list(decision.advisor_ids),
                "route": decision.route_name,
            }
        )

    trigger_kind = "reconcile" if ns.reconcile.strip() else "ask:direct"
    return _execute_consultation(
        config=config,
        g=g,
        identity=identity,
        facts=facts,
        decision=decision,
        question=question,
        reconcile=ns.reconcile,
        plan_path_str=plan_path_str,
        no_tools=no_tools,
        deep=ns.deep,
        keep_session=ns.keep_session,
        timeout_override=ns.timeout,
        trigger_kind=trigger_kind,
        proposal_id=prop_id,
    )


def _cmd_confirm(rest: list[str], g: dict[str, Any], config: Config) -> int:
    p = argparse.ArgumentParser(prog="summon confirm", add_help=False)
    p.add_argument("proposal_id", help="Proposal ID from `summon` (e.g. prop_...)")
    p.add_argument("--to", action="append", default=[], help="Override target advisor(s), e.g. --to carbon or --to fable,carbon")
    p.add_argument("--no-tools", action="store_true", help="Force single-pass mode without repo tools")
    p.add_argument("--with-tools", action="store_true", help="Enable read-only repo tools")
    p.add_argument("--timeout", type=int, default=0, help="Override timeout in seconds")
    p.add_argument("-f", "--force", action="store_true", help="Re-run even if already decided or at budget cap")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)

    prop = find_proposal(ns.proposal_id)
    if prop is None:
        raise ConfigError(f"proposal {ns.proposal_id!r} not found in events.jsonl. Run `summon log` to list recent proposals.")
    full_pid = str(prop["proposal_id"])
    existing = find_decision_for_proposal(full_pid)
    if existing is not None and not ns.force:
        raise ConfigError(
            f"proposal {full_pid} was already decided ({existing.get('decision')}). Pass --force to run it again."
        )

    proposed_ids = tuple(prop.get("proposed_advisors") or ())
    override_ids = parse_target_list(ns.to)
    target_ids = override_ids if override_ids else proposed_ids
    if not target_ids:
        raise ConfigError(f"proposal {full_pid} has no advisors recorded; pass `--to <advisor>`.")

    rctx = RoutingContext(
        caller=str(prop.get("caller") or "human"),
        caller_model=str(prop.get("caller_model") or ""),
        explicit_to=target_ids,
        explicit_topic=str(prop.get("route") or "") if prop.get("route") not in ("explicit", "default", "") else None,
        cwd=str(prop.get("cwd") or os.getcwd()),
    )
    decision = resolve_route(config, rctx)
    _enforce_budget_or_raise(config, decision.advisor_ids, force=ns.force)

    decision_label = "redirected" if tuple(decision.advisor_ids) != proposed_ids else "approved"
    append_event(
        {
            "kind": "decision",
            "proposal_id": full_pid,
            "at": _utc_now(),
            "decision": decision_label,
            "proposed_advisors": list(proposed_ids),
            "final_advisors": list(decision.advisor_ids),
            "route": str(prop.get("route") or decision.route_name),
        }
    )

    identity = CallerIdentity(
        caller=str(prop.get("caller") or "human"),
        session_id=str(prop.get("session_id") or ""),
        caller_model=str(prop.get("caller_model") or ""),
        turn_key=str(prop.get("turn_key") or ""),
        cwd=str(prop.get("cwd") or os.getcwd()),
    )
    plan_path_str = str(prop.get("plan_path") or "")
    if plan_path_str:
        from .bundle import TurnFacts
        excerpt = str(prop.get("prompt_excerpt") or "").strip()
        facts = TurnFacts(
            user_requests=[excerpt] if excerpt else [],
            caller_model=identity.caller_model,
        )
    else:
        facts = collect_turn_facts(identity)
    no_tools = bool(ns.no_tools or (prop.get("no_tools") and not ns.with_tools))

    # Preserve original route name & matched_by on the decision record for clean log attribution.
    from dataclasses import replace
    attributed_decision = replace(
        decision,
        route_name=str(prop.get("route") or decision.route_name),
        matched_by=str(prop.get("matched_by") or decision.matched_by),
    )

    return _execute_consultation(
        config=config,
        g=g,
        identity=identity,
        facts=facts,
        decision=attributed_decision,
        question=str(prop.get("question") or ""),
        reconcile=str(prop.get("reconcile") or ""),
        plan_path_str=plan_path_str,
        no_tools=no_tools,
        deep=bool(prop.get("deep")),
        keep_session=False,
        timeout_override=ns.timeout,
        trigger_kind=f"confirm:{decision_label}",
        proposal_id=full_pid,
    )


def _cmd_skip(rest: list[str], g: dict[str, Any]) -> int:
    p = argparse.ArgumentParser(prog="summon skip", add_help=False)
    p.add_argument("proposal_id", help="Proposal ID from `summon` (e.g. prop_...)")
    p.add_argument("--reason", default="", help="Optional reason why the consultation was skipped")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)

    prop = find_proposal(ns.proposal_id)
    if prop is None:
        raise ConfigError(f"proposal {ns.proposal_id!r} not found in events.jsonl.")
    full_pid = str(prop["proposal_id"])
    append_event(
        {
            "kind": "decision",
            "proposal_id": full_pid,
            "at": _utc_now(),
            "decision": "rejected",
            "proposed_advisors": list(prop.get("proposed_advisors") or ()),
            "final_advisors": [],
            "route": str(prop.get("route") or ""),
            "reason": ns.reason,
        }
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


def _cmd_doctor(rest: list[str], g: dict[str, Any], config: Config) -> int:
    if g["help"]:
        print("Usage: summon doctor [--json]\n\nVerify CLI binaries, subscription authentication, and config health.")
        return 0
    checks: list[dict[str, Any]] = []
    ok_all = True

    def record(name: str, ok: bool, detail: str, fix: str = "") -> None:
        nonlocal ok_all
        if not ok:
            ok_all = False
        checks.append({"check": name, "ok": ok, "detail": detail, "fix": fix})

    cfg_src = str(config.source_path) if config.source_path else f"built-in defaults ({config_dir() / 'config.toml'} absent)"
    record(
        "config",
        True,
        f"loaded {len(config.routes)} routes, {len(config.advisors)} advisors, approval={config.approval.mode} from {cfg_src}",
    )

    claude_bin = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
    if os.path.isfile(claude_bin):
        env_clean = dict(os.environ)
        env_clean.pop("ANTHROPIC_API_KEY", None)
        try:
            proc = subprocess.run([claude_bin, "auth", "status"], capture_output=True, text=True, env=env_clean, timeout=8)
            auth = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
            method = str(auth.get("authMethod") or "")
            logged_in = bool(auth.get("loggedIn"))
            sub = str(auth.get("subscriptionType") or auth.get("planTier") or "")
            is_sub = logged_in and method != "api_key"
            ambient_leak = " (ambient ANTHROPIC_API_KEY stripped + nested /advisor disabled)" if "ANTHROPIC_API_KEY" in os.environ else ""
            record(
                "claude_auth",
                is_sub,
                f"loggedIn={logged_in}, authMethod={method}, plan={sub}{ambient_leak}",
                fix="Run `claude auth login` to authenticate with Claude subscription." if not is_sub else "",
            )
        except Exception as exc:
            record("claude_auth", False, f"failed to inspect claude auth: {exc}", fix="Run `claude auth status`.")
    else:
        record("claude_bin", False, "claude binary not found", fix="Install Claude Code CLI in ~/.local/bin/claude.")

    codex_bin = shutil.which("codex") or "/opt/homebrew/bin/codex"
    if os.path.isfile(codex_bin):
        try:
            proc = subprocess.run([codex_bin, "login", "status"], capture_output=True, text=True, timeout=8)
            out = (proc.stdout + " " + proc.stderr).strip()
            is_chatgpt = proc.returncode == 0 and "ChatGPT" in out
            record("codex_auth", is_chatgpt, out, fix="Run `codex login` with ChatGPT account." if not is_chatgpt else "")
        except Exception as exc:
            record("codex_auth", False, f"failed to inspect codex login: {exc}", fix="Run `codex login status`.")
    else:
        record("codex_bin", False, "codex binary not found", fix="Install codex via Homebrew.")

    agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
    record("agy_bin", os.path.isfile(agy_bin), f"found {agy_bin}" if os.path.isfile(agy_bin) else "agy not found", fix="Ensure ~/.local/bin/agy is installed.")

    catchup_bin = shutil.which("catchup") or "/opt/homebrew/bin/catchup"
    record("catchup_bin", os.path.isfile(catchup_bin), f"found {catchup_bin}" if os.path.isfile(catchup_bin) else "catchup not found")

    bstat = compute_budget_status(config)
    record("budget_1h", not bstat.over_1h, f"{bstat.calls_1h}/{bstat.max_1h} calls used in last 1h")

    if g["json"]:
        print(json.dumps({"ok": ok_all, "checks": checks}, ensure_ascii=False, indent=2))
    else:
        for item in checks:
            mark = "OK  " if item["ok"] else "FAIL"
            print(f"[{mark}] {item['check']}: {item['detail']}")
            if not item["ok"] and item["fix"]:
                print(f"       Next: {item['fix']}")
    return 0 if ok_all else 1


def _cmd_log(rest: list[str], g: dict[str, Any]) -> int:
    p = argparse.ArgumentParser(prog="summon log", add_help=False)
    p.add_argument("-n", "--limit", type=int, default=20, help="Number of recent events to show (default: 20)")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    rows = read_events(limit=ns.limit)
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
        else:
            print(
                f"{r.get('at','')}  consult  {r.get('advice_id','')}  "
                f"{r.get('caller','?')}->{r.get('advisor','?')} [{r.get('route','?')}]  "
                f"verdict={r.get('verdict') or r.get('status','?')} ({r.get('duration_ms',0)}ms)"
            )
    return 0


def _cmd_rate(rest: list[str], g: dict[str, Any]) -> int:
    p = argparse.ArgumentParser(prog="summon rate", add_help=False)
    p.add_argument("advice_id", help="Consultation ID from `summon log` (e.g. adv_...)")
    p.add_argument("label", choices=["useful", "noise"], help="Quality rating (`useful` or `noise`)")
    p.add_argument("--note", default="", help="Optional short note")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    path = append_event(
        {
            "kind": "rating",
            "advice_id": ns.advice_id,
            "at": _utc_now(),
            "label": ns.label,
            "note": ns.note,
        }
    )
    if g["json"]:
        print(json.dumps({"ok": True, "advice_id": ns.advice_id, "label": ns.label, "path": str(path)}))
    elif not g["quiet"]:
        print(f"Recorded rating {ns.label!r} for {ns.advice_id}.")
    return 0


def _cmd_gc(rest: list[str], g: dict[str, Any]) -> int:
    p = argparse.ArgumentParser(prog="summon gc", add_help=False)
    p.add_argument("--days", type=float, default=7.0, help="Delete claim files older than N days (default: 7)")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    claims_dir = state_dir() / "claims"
    removed = 0
    cutoff = time.time() - (ns.days * 86400.0)
    if claims_dir.is_dir():
        for f in claims_dir.glob("*.claim"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    removed += 1
            except OSError:
                continue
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
        if first == "run":
            print("summon: execution is not implemented. Use `summon review` for read-only consultation.", file=sys.stderr)
            return 2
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
        if sub == "confirm":
            return _cmd_confirm(rest, g, config)
        if sub == "skip":
            return _cmd_skip(rest, g)
        if sub == "route":
            return _cmd_route(rest, g, config)
        if sub == "routes":
            return _cmd_routes(rest, g, config)
        if sub == "budget":
            return _cmd_budget(rest, g, config)
        if sub == "hook":
            return _cmd_hook(rest, g, config)
        if sub == "doctor":
            return _cmd_doctor(rest, g, config)
        if sub == "log":
            return _cmd_log(rest, g)
        if sub == "rate":
            return _cmd_rate(rest, g)
        if sub == "gc":
            return _cmd_gc(rest, g)
        return _cmd_review(rest, g, config)
    except (ConfigError, RoutingError) as exc:
        print(f"summon: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2


if __name__ == "__main__":
    raise SystemExit(main())
