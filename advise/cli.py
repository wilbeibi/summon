"""Command-line interface for advise."""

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
    build_advisor_contract,
    collect_git_summary,
    collect_turn_facts,
    detect_caller_from_env,
)
from .config import Config, ConfigError, config_dir, load_config, state_dir
from .hook import handle_stop_hook
from .router import RoutingContext, RoutingError, resolve_route
from .runners import (
    append_event,
    new_advice_id,
    read_events,
    run_deep_hc_advisor,
    run_headless_advisor,
)

SUBCOMMANDS = ("ask", "route", "routes", "hook", "doctor", "log", "rate", "gc")

TOP_HELP = """\
advise - task-routed cross-model advisor for coding agents

Examples:
  advise --topic infra "Check state transitions and failure exits"
  advise --topic computer-use "Coordinate clicks miss on Retina display"
  advise --topic prose --cwd ~/Vault "Check rhythm and cut throat-clearing"
  advise route --caller agy "Automate Chrome tab via Hammerspoon"
  advise doctor

Subcommands:
  ask       Consult the routed (or --to) cross-model advisor (default)
  route     Dry-run task routing for a prompt without calling an advisor
  routes    List configured task routes and advisor profiles
  hook      Run lifecycle hook integration (`advise hook stop`)
  doctor    Verify subscription auth modes, CLI binaries, and config
  log       Show recent consultations from events.jsonl
  rate      Record human feedback (`advise rate <advice_id> useful|noise`)
  gc        Remove stale Stop-hook claim files (`advise gc --days 7`)

Global options:
  -c, --config <path>   Path to config.toml (default: ~/.config/advise/config.toml)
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
    p.add_argument("--topic", help="Task domain route or alias (e.g. computer-use, infra, prose)")
    p.add_argument("--to", help="Explicit advisor profile ID override (e.g. codex, fable, gemini)")
    p.add_argument("--reconcile", default="", help="Primary empirical evidence resolving a conflict with prior advice")
    p.add_argument("--caller", default="", help="Override auto-detected caller (agy, claude, codex, human)")
    p.add_argument("--model-hint", default="", help="Override caller's model name for self-exclusion checks")
    p.add_argument("--session", default="", help="Override auto-detected session UUID")
    p.add_argument("--cwd", default="", help="Workspace directory to inspect (default: current directory)")
    p.add_argument("--tool", action="append", default=[], dest="tools", help="Record a tool name used in this turn (repeatable)")
    p.add_argument("--path", action="append", default=[], dest="paths", help="Record a file path touched in this turn (repeatable)")


def _resolve_caller_and_facts(args: argparse.Namespace, include_ambient_session: bool = True) -> tuple[CallerIdentity, Any]:
    detected = detect_caller_from_env(cwd_override=args.cwd)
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
    for p in args.paths:
        if p not in facts.turn_edited_files:
            facts.turn_edited_files.append(p)
    return identity, facts


def _cmd_route(rest: list[str], g: dict[str, Any], config: Config) -> int:
    p = argparse.ArgumentParser(prog="advise route", add_help=False)
    _add_query_flags(p)
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)
    question = " ".join(ns.question).strip()
    # When a hypothetical question or --caller is given without --session, do not bleed ambient session transcript.
    use_ambient = bool(ns.session) or (not question and not ns.caller)
    identity, facts = _resolve_caller_and_facts(ns, include_ambient_session=use_ambient)
    prompt_text = question if question else (facts.user_requests[-1] if facts.user_requests else "")
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=ns.model_hint.strip() or facts.caller_model or identity.caller_model,
        explicit_to=ns.to,
        explicit_topic=ns.topic,
        tools_used=tuple(facts.tools_used),
        paths_touched=tuple(facts.turn_edited_files + facts.turn_read_files),
        cwd=identity.cwd,
        prompt_text=prompt_text,
    )
    decision = resolve_route(config, rctx)
    payload = {
        "caller": identity.caller,
        "caller_model": rctx.caller_model,
        "session_id": identity.session_id,
        "route": decision.route_name,
        "matched_by": decision.matched_by,
        "advisor": decision.advisor_id,
        "runner": decision.advisor.runner,
        "advisor_model": decision.advisor.model,
        "candidates": list(decision.candidates),
        "skipped": list(decision.skipped),
        "focus": decision.focus,
    }
    if g["json"]:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif g["plain"]:
        print(f"{decision.route_name}\t{decision.matched_by}\t{decision.advisor_id}\t{decision.advisor.runner}\t{decision.advisor.model}")
    else:
        print(f"route:      {decision.route_name} (matched by {decision.matched_by})")
        print(f"advisor:    {decision.advisor_id} -> {decision.advisor.runner} ({decision.advisor.model})")
        print(f"caller:     {identity.caller}" + (f" [{rctx.caller_model}]" if rctx.caller_model else ""))
        if decision.skipped:
            print(f"skipped:    {', '.join(decision.skipped)} (self-exclusion)")
        if decision.focus:
            print(f"focus:      {decision.focus}")
    return 0


def _cmd_routes(rest: list[str], g: dict[str, Any], config: Config) -> int:
    if g["help"] or rest:
        if rest and not g["help"]:
            raise ConfigError(f"unexpected arguments for `advise routes`: {' '.join(rest)}")
        print("Usage: advise routes [--json|--plain]\n\nList configured task routes and advisor profiles.")
        return 0
    data = {
        "config_source": str(config.source_path) if config.source_path else "builtin-defaults",
        "defaults": list(config.default_advisors),
        "classifier": config.classifier.mode,
        "advisors": {
            k: {
                "runner": v.runner,
                "model": v.model,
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
            print(f"{r.name}\t{callers}\t{','.join(r.advisors)}\t{r.description}")
        return 0

    src = str(config.source_path) if config.source_path else "built-in defaults (~/.config/advise/config.toml not present)"
    print(f"Config: {src}")
    print(f"Default fallback chain: {' -> '.join(config.default_advisors)} (classifier={config.classifier.mode})\n")
    print("Task Routes:")
    for r in config.routes:
        callers = f"callers={','.join(r.callers)}" if r.callers else "callers=any"
        aliases = f" (aliases: {', '.join(r.aliases)})" if r.aliases else ""
        print(f"  - {r.name}{aliases}: {' -> '.join(r.advisors)} [{callers}]")
        if r.description:
            print(f"      {r.description}")
    print("\nAdvisor Profiles:")
    for k, v in config.advisors.items():
        print(f"  - {k}: runner={v.runner}, model={v.model}, timeout={v.timeout_seconds}s")
    return 0


def _cmd_ask(rest: list[str], g: dict[str, Any], config: Config) -> int:
    p = argparse.ArgumentParser(prog="advise ask", add_help=False)
    _add_query_flags(p)
    p.add_argument("--deep", action="store_true", help="Run interactive read-only hc background session when inside Herdr")
    p.add_argument("--keep-session", action="store_true", help="Keep --deep hc terminal alive after reading verdict")
    p.add_argument("--timeout", type=int, default=0, help="Override advisor timeout in seconds")
    p.add_argument("--dry-run", action="store_true", help="Build context bundle and resolve route without calling advisor")
    p.add_argument("-f", "--force", action="store_true", help="Allow running even when ADVISE_DEPTH is set")
    if g["help"]:
        p.print_help()
        return 0
    ns = p.parse_args(rest)

    depth = os.environ.get("ADVISE_DEPTH", "").strip()
    if depth and depth != "0" and not ns.force:
        _eprint("advise: skipped recursive call because ADVISE_DEPTH is set (pass --force to override).", g["quiet"])
        return 0

    question = " ".join(ns.question).strip()
    if not question and not sys.stdin.isatty():
        question = sys.stdin.read().strip()

    identity, facts = _resolve_caller_and_facts(ns)
    latest_user = facts.user_requests[-1] if facts.user_requests else ""
    prompt_text = "\n".join(p for p in (question, ns.reconcile) if p).strip() or latest_user
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=ns.model_hint.strip() or facts.caller_model or identity.caller_model,
        explicit_to=ns.to,
        explicit_topic=ns.topic,
        tools_used=tuple(facts.tools_used),
        paths_touched=tuple(facts.turn_edited_files + facts.turn_read_files),
        cwd=identity.cwd,
        prompt_text=prompt_text,
    )
    decision = resolve_route(config, rctx)
    git_summary = collect_git_summary(identity.cwd, facts.turn_edited_files)
    contract = build_advisor_contract(decision.focus)
    bundle = assemble_bundle(
        identity,
        facts,
        git_summary,
        question=question,
        reconcile_evidence=ns.reconcile,
    )

    if ns.dry_run:
        if g["json"]:
            print(
                json.dumps(
                    {
                        "route": decision.route_name,
                        "matched_by": decision.matched_by,
                        "advisor": decision.advisor_id,
                        "runner": decision.advisor.runner,
                        "model": decision.advisor.model,
                        "contract": contract,
                        "bundle": bundle,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"# Route: {decision.route_name} ({decision.matched_by}) -> {decision.advisor_id} [{decision.advisor.runner}:{decision.advisor.model}]\n")
            print(contract)
            print()
            print(bundle)
        return 0

    timeout_s = ns.timeout if ns.timeout > 0 else decision.advisor.timeout_seconds
    aid = new_advice_id()
    _eprint(
        f"[advise] route={decision.route_name} ({decision.matched_by}) -> {decision.advisor_id} "
        f"({decision.advisor.runner}:{decision.advisor.model}, timeout={timeout_s}s)",
        quiet=g["quiet"],
    )

    if ns.deep:
        res = run_deep_hc_advisor(
            decision.advisor,
            contract,
            bundle,
            cwd=identity.cwd,
            timeout_s=timeout_s,
            keep_session=ns.keep_session,
            advice_id=aid,
        )
    else:
        res = run_headless_advisor(
            decision.advisor,
            contract,
            bundle,
            cwd=identity.cwd,
            timeout_s=timeout_s,
            advice_id=aid,
        )

    trigger_kind = "reconcile" if ns.reconcile.strip() else "ask"
    append_event(
        {
            "kind": "consult",
            "advice_id": res.advice_id,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "trigger": trigger_kind,
            "caller": identity.caller,
            "caller_model": rctx.caller_model,
            "session_id": identity.session_id,
            "turn_key": identity.turn_key,
            "cwd": identity.cwd,
            "route": decision.route_name,
            "matched_by": decision.matched_by,
            "advisor": decision.advisor_id,
            "runner": decision.advisor.runner,
            "advisor_model": decision.advisor.model,
            "mode": res.mode,
            "status": res.status,
            "verdict": res.verdict,
            "duration_ms": res.duration_ms,
            "exit_code": res.exit_code,
        }
    )

    if g["json"]:
        print(
            json.dumps(
                {
                    "advice_id": res.advice_id,
                    "route": decision.route_name,
                    "matched_by": decision.matched_by,
                    "advisor": decision.advisor_id,
                    "runner": decision.advisor.runner,
                    "model": decision.advisor.model,
                    "status": res.status,
                    "verdict": res.verdict,
                    "duration_ms": res.duration_ms,
                    "output": res.raw_output,
                    "error": res.error_message,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if res.status == "ok" else 1

    if res.status != "ok":
        _eprint(
            f"advise error ({res.status}): {res.error_message}. "
            f"Run `advise doctor` to verify {decision.advisor.runner} authentication and binary availability.",
            quiet=False,
        )
        return 1

    if not g["plain"]:
        _eprint(f"[advise] id={res.advice_id} verdict={res.verdict} ({res.duration_ms} ms)", quiet=g["quiet"])
    print(res.raw_output)
    return 0


def _cmd_hook(rest: list[str], g: dict[str, Any], config: Config) -> int:
    p = argparse.ArgumentParser(prog="advise hook", add_help=False)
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
            _eprint(f"[advise hook debug] fail-open on error: {exc}", quiet=False)
        return 0
    if out:
        print(out)
    return code


def _cmd_doctor(rest: list[str], g: dict[str, Any], config: Config) -> int:
    if g["help"]:
        print("Usage: advise doctor [--json]\n\nVerify CLI binaries, subscription authentication, and config health.")
        return 0
    checks: list[dict[str, Any]] = []
    ok_all = True

    def record(name: str, ok: bool, detail: str, fix: str = "") -> None:
        nonlocal ok_all
        if not ok:
            ok_all = False
        checks.append({"check": name, "ok": ok, "detail": detail, "fix": fix})

    cfg_src = str(config.source_path) if config.source_path else f"built-in defaults ({config_dir() / 'config.toml'} absent)"
    record("config", True, f"loaded {len(config.routes)} routes and {len(config.advisors)} advisors from {cfg_src}")

    # 1. Claude binary + subscription check (verifying env -u ANTHROPIC_API_KEY prevents API key billing)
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
            ambient_leak = " (note: ambient ANTHROPIC_API_KEY is set in current shell; advise strips it)" if "ANTHROPIC_API_KEY" in os.environ else ""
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

    # 2. Codex binary + ChatGPT OAuth check
    codex_bin = shutil.which("codex") or "/opt/homebrew/bin/codex"
    if os.path.isfile(codex_bin):
        try:
            proc = subprocess.run([codex_bin, "login", "status"], capture_output=True, text=True, timeout=8)
            out = (proc.stdout + " " + proc.stderr).strip()
            is_chatgpt = proc.returncode == 0 and "ChatGPT" in out
            record(
                "codex_auth",
                is_chatgpt,
                out,
                fix="Run `codex login` with ChatGPT account." if not is_chatgpt else "",
            )
        except Exception as exc:
            record("codex_auth", False, f"failed to inspect codex login: {exc}", fix="Run `codex login status`.")
    else:
        record("codex_bin", False, "codex binary not found", fix="Install codex via Homebrew (`brew install --cask codex`).")

    # 3. Antigravity (agy) binary check
    agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
    if os.path.isfile(agy_bin):
        record("agy_bin", True, f"found {agy_bin}")
    else:
        record("agy_bin", False, "agy binary not found", fix="Ensure ~/.local/bin/agy is installed.")

    # 4. Catchup binary check
    catchup_bin = shutil.which("catchup") or "/opt/homebrew/bin/catchup"
    record(
        "catchup_bin",
        os.path.isfile(catchup_bin),
        f"found {catchup_bin}" if os.path.isfile(catchup_bin) else "catchup not found (falling back to raw JSONL reader)",
        fix="Install catchup via Homebrew if structured multi-agent tool parsing is needed.",
    )

    # 5. Optional Jev classifier key check
    if config.classifier.mode == "jev":
        has_jev = bool((os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY") or "").strip())
        record(
            "jev_classifier",
            has_jev,
            "JEV_API_KEY present" if has_jev else "classifier.mode='jev' but JEV_API_KEY is unset",
            fix="Export JEV_API_KEY in ~/.config/env.conf or set classifier.mode='off'." if not has_jev else "",
        )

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
    p = argparse.ArgumentParser(prog="advise log", add_help=False)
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
        if r.get("kind") == "rating":
            print(f"{r.get('at','')}  rating   {r.get('advice_id','')}  label={r.get('label','')}")
        else:
            print(
                f"{r.get('at','')}  consult  {r.get('advice_id','')}  "
                f"{r.get('caller','?')}->{r.get('advisor','?')} [{r.get('route','?')}]  "
                f"verdict={r.get('verdict') or r.get('status','?')} ({r.get('duration_ms',0)}ms)"
            )
    return 0


def _cmd_rate(rest: list[str], g: dict[str, Any]) -> int:
    p = argparse.ArgumentParser(prog="advise rate", add_help=False)
    p.add_argument("advice_id", help="Consultation ID from `advise log` (e.g. adv_...)")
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
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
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
    p = argparse.ArgumentParser(prog="advise gc", add_help=False)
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
        print(f"advise config error: {exc}", file=sys.stderr)
        return 2

    if g["version"]:
        print(f"advise {__version__}")
        return 0

    if not rest and g["help"]:
        print(TOP_HELP, end="")
        return 0

    if not rest and sys.stdin.isatty():
        print("Usage: advise [--topic <route>] [--to <advisor>] \"<question>\"\n"
              "Example: advise --topic infra \"Verify single-writer invariants\"\n"
              "Run `advise --help` or `advise routes` for details.")
        return 0

    sub = "ask"
    if rest and not rest[0].startswith("-"):
        first = rest[0]
        if first in SUBCOMMANDS:
            sub = first
            rest = rest[1:]
        else:
            # Check if user mistyped a subcommand when passing a single bare word with no spaces
            near = difflib.get_close_matches(first, list(SUBCOMMANDS), n=1, cutoff=0.75)
            if near and len(rest) == 1:
                print(
                    f"advise: unknown subcommand {first!r}. Did you mean `advise {near[0]}`? "
                    f"To ask a single-word question, run `advise ask {first!r}`.",
                    file=sys.stderr,
                )
                return 2

    try:
        config = load_config(g["config"])
        if sub == "route":
            return _cmd_route(rest, g, config)
        if sub == "routes":
            return _cmd_routes(rest, g, config)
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
        return _cmd_ask(rest, g, config)
    except (ConfigError, RoutingError) as exc:
        print(f"advise: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        # argparse parse error
        return int(exc.code) if isinstance(exc.code, int) else 2


if __name__ == "__main__":
    raise SystemExit(main())
