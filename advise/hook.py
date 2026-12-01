"""Unified Stop-hook gate across Antigravity (agy), Claude Code, and Codex."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from .bundle import (
    TurnFacts,
    assemble_bundle,
    build_advisor_contract,
    collect_git_summary,
    collect_turn_facts,
    detect_caller_from_hook,
)
from .config import Config, StopGateConfig, state_dir
from .router import RoutingContext, resolve_route
from .runners import append_event, new_advice_id, read_events, run_headless_advisor


def _allow_output(harness: str) -> str:
    if harness == "agy":
        return json.dumps({"decision": "allow"})
    return ""


def _block_output(harness: str, advisor_id: str, route_name: str, advice_text: str) -> str:
    reason = f"[Advisor ({advisor_id} via route:{route_name})]\n{advice_text.strip()}"
    if harness == "agy":
        return json.dumps({"decision": "continue", "reason": reason}, ensure_ascii=False)
    return json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False)


def _hc_terminal_is_advisor() -> bool:
    term_id = os.environ.get("HC_TERMINAL_ID", "").strip()
    if not term_id:
        return False
    hc_bin = shutil.which("hc") or str(Path.home() / ".local" / "bin" / "hc")
    if not os.path.isfile(hc_bin):
        return False
    try:
        proc = subprocess.run([hc_bin, "get", term_id, "--json"], capture_output=True, text=True, timeout=3)
        if proc.returncode != 0:
            return False
        info = json.loads(proc.stdout)
        labels = info.get("labels") if isinstance(info, dict) else None
        return isinstance(labels, dict) and labels.get("role") == "advisor"
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _already_consulted_this_turn(session_id: str, turn_key: str, sdir: Path) -> bool:
    if not session_id or not turn_key:
        return False
    for row in reversed(read_events(limit=100, base_dir=sdir)):
        if (
            row.get("kind") == "consult"
            and row.get("session_id") == session_id
            and row.get("turn_key") == turn_key
            and row.get("status") == "ok"
        ):
            return True
    return False


def should_trigger_stop_review(facts: TurnFacts, gate: StopGateConfig) -> tuple[bool, str]:
    edited_count = len(facts.turn_edited_files)
    if edited_count >= gate.min_edited_files:
        return True, f"edited_files={edited_count}>={gate.min_edited_files}"
    if gate.review_unverified_edits and edited_count >= 1 and not facts.turn_ran_verification:
        return True, f"edited_without_verification={edited_count}"
    if gate.review_tail_failures and facts.tail_consecutive_failures >= 1:
        return True, f"tail_failures={facts.tail_consecutive_failures}"
    return False, "clean_or_readonly_turn"


def try_claim_turn(harness: str, session_id: str, turn_key: str, sdir: Path) -> Path | None:
    claims_dir = sdir / "claims"
    claims_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{harness}:{session_id}:{turn_key}".encode("utf-8")).hexdigest()[:24]
    claim_path = claims_dir / f"{harness}_{digest}.claim"
    try:
        fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return None
    try:
        meta = json.dumps(
            {
                "harness": harness,
                "session_id": session_id,
                "turn_key": turn_key,
                "pid": os.getpid(),
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
        os.write(fd, (meta + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return claim_path


def handle_stop_hook(
    stdin_raw: str,
    config: Config,
    harness_override: str = "",
    sdir: Path | None = None,
    catchup_bin: str | None = None,
) -> tuple[str, int]:
    """Process Stop hook input and return (stdout_text, exit_code). Strictly fail-open (exit 0)."""
    state_root = sdir or state_dir()

    try:
        payload = json.loads(stdin_raw) if stdin_raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        return "", 0

    identity = detect_caller_from_hook(payload, harness_override=harness_override)
    harness = identity.caller

    if not config.stop_gate.enabled:
        return _allow_output(harness), 0

    depth = os.environ.get("ADVISE_DEPTH", "").strip()
    if depth and depth != "0":
        return _allow_output(harness), 0

    # Subagent & non-normal stop guards
    if payload.get("agent_id"):
        return _allow_output(harness), 0
    codex_env_tid = os.environ.get("CODEX_THREAD_ID", "").strip()
    if harness == "codex" and codex_env_tid and identity.session_id and codex_env_tid != identity.session_id:
        return _allow_output(harness), 0
    if harness == "agy":
        term_reason = payload.get("terminationReason")
        if term_reason is not None and term_reason != "NO_TOOL_CALL":
            return _allow_output(harness), 0

    # Single-review-per-turn continuation guards
    if payload.get("stop_hook_active") is True or payload.get("continuationActive") is True:
        return _allow_output(harness), 0

    if _hc_terminal_is_advisor():
        return _allow_output(harness), 0

    if not identity.session_id:
        return _allow_output(harness), 0

    if _already_consulted_this_turn(identity.session_id, identity.turn_key, state_root):
        return _allow_output(harness), 0

    last_asst = str(payload.get("last_assistant_message") or "")
    last_user = str(payload.get("lastUserInput") or "")
    facts = collect_turn_facts(
        identity,
        last_assistant_override=last_asst,
        last_user_override=last_user,
        catchup_bin=catchup_bin,
    )

    triggered, trigger_reason = should_trigger_stop_review(facts, config.stop_gate)
    if not triggered:
        return _allow_output(harness), 0

    claim_file = try_claim_turn(harness, identity.session_id, identity.turn_key, state_root)
    if claim_file is None:
        return _allow_output(harness), 0

    prompt_text = facts.user_requests[-1] if facts.user_requests else last_user
    all_touched = tuple(facts.turn_edited_files + facts.turn_read_files)
    rctx = RoutingContext(
        caller=harness,
        caller_model=facts.caller_model or identity.caller_model,
        tools_used=tuple(facts.tools_used),
        paths_touched=all_touched,
        cwd=identity.cwd,
        prompt_text=prompt_text,
    )
    decision = resolve_route(config, rctx)
    git_summary = collect_git_summary(identity.cwd, facts.turn_edited_files)
    contract = build_advisor_contract(decision.focus)
    stop_question = (
        f"The executor is attempting to finish its turn ({trigger_reason}). "
        "Verify whether the changes are complete, safe, and tested at the right layer. "
        "Reply VERDICT: PROCEED unless there is an actionable defect, missed requirement, or missing verification."
    )
    bundle = assemble_bundle(identity, facts, git_summary, question=stop_question)

    aid = new_advice_id()
    timeout_s = min(config.stop_gate.timeout_seconds, decision.advisor.timeout_seconds)
    result = run_headless_advisor(
        decision.advisor,
        contract,
        bundle,
        cwd=identity.cwd,
        timeout_s=timeout_s,
        advice_id=aid,
        strict_verdict=True,
    )

    append_event(
        {
            "kind": "consult",
            "advice_id": aid,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "trigger": f"hook:stop:{trigger_reason}",
            "caller": harness,
            "caller_model": facts.caller_model or identity.caller_model,
            "session_id": identity.session_id,
            "turn_key": identity.turn_key,
            "cwd": identity.cwd,
            "route": decision.route_name,
            "matched_by": decision.matched_by,
            "advisor": decision.advisor_id,
            "runner": decision.advisor.runner,
            "advisor_model": decision.advisor.model,
            "mode": result.mode,
            "status": result.status,
            "verdict": result.verdict,
            "duration_ms": result.duration_ms,
            "exit_code": result.exit_code,
        },
        base_dir=state_root,
    )

    if result.status != "ok" or result.verdict in (None, "PROCEED"):
        return _allow_output(harness), 0

    return _block_output(harness, decision.advisor_id, decision.route_name, result.raw_output), 0
