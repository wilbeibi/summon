"""Unified Stop-hook gate across Antigravity (agy), Claude Code, and Codex."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path

from .adapters import collect_turn_facts, detect_caller_from_hook, get_adapter
from .bundle import TurnFacts
from .config import Config, ConfigError, StopGateConfig
from .engine import ConsultRequest, execute_consultation
from .ledger import Ledger
from .router import RoutingContext, resolve_route


def should_trigger_stop_review(facts: TurnFacts, gate: StopGateConfig) -> tuple[bool, str]:
    edited_count = len(facts.turn_edited_files)
    if edited_count >= gate.min_edited_files:
        return True, f"edited_files={edited_count}>={gate.min_edited_files}"
    if gate.review_unverified_edits and edited_count >= 1 and not facts.turn_ran_verification:
        return True, f"edited_without_verification={edited_count}"
    if gate.review_tail_failures and facts.tail_consecutive_failures >= 1:
        return True, f"tail_failures={facts.tail_consecutive_failures}"
    return False, "clean_or_readonly_turn"


def handle_stop_hook(
    stdin_raw: str,
    config: Config,
    harness_override: str = "",
    sdir: Path | None = None,
    catchup_bin: str | None = None,
) -> tuple[str, int]:
    """Process Stop hook input and return (stdout_text, exit_code). Strictly fail-open (exit 0)."""
    ledger = Ledger(sdir)

    try:
        payload = json.loads(stdin_raw) if stdin_raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        return "", 0

    identity = detect_caller_from_hook(payload, harness_override=harness_override)
    adapter = get_adapter(identity.caller)

    depth = os.environ.get("ADVISE_DEPTH", "").strip()
    if depth and depth != "0":
        return adapter.format_hook_allow(), 0

    if adapter.should_skip_hook(payload, identity):
        return adapter.format_hook_allow(), 0

    if payload.get("stop_hook_active") or payload.get("continuationActive"):
        return adapter.format_hook_allow(), 0

    if not identity.session_id or ledger.already_consulted_turn(identity.session_id, identity.turn_key):
        return adapter.format_hook_allow(), 0

    facts = collect_turn_facts(
        identity,
        last_assistant_override=str(payload.get("last_assistant_message") or ""),
        last_user_override=str(payload.get("lastUserInput") or ""),
        catchup_bin=catchup_bin,
    )
    triggered, trigger_reason = should_trigger_stop_review(facts, config.stop_gate)

    def record_gate(outcome: str, advice_id: str = "") -> None:
        ledger.record_gate(
            caller=identity.caller,
            caller_model=facts.caller_model or identity.caller_model,
            session_id=identity.session_id,
            turn_key=identity.turn_key,
            cwd=identity.cwd,
            triggered=triggered,
            reason=trigger_reason,
            outcome=outcome,
            tools_used=facts.tools_used,
            edited_files=len(facts.turn_edited_files),
            ran_verification=facts.turn_ran_verification,
            tail_failures=facts.tail_consecutive_failures,
            advice_id=advice_id,
        )

    if not config.stop_gate.enabled:
        record_gate("disabled")
        return adapter.format_hook_allow(), 0

    if not triggered:
        record_gate("not_triggered")
        return adapter.format_hook_allow(), 0

    bstat = ledger.budget_status(config)
    if bstat.over_1h:
        record_gate("over_budget")
        return adapter.format_hook_allow(), 0

    prompt_text = facts.user_requests[-1] if facts.user_requests else str(payload.get("lastUserInput") or "")
    rctx = RoutingContext(
        caller=identity.caller,
        caller_model=facts.caller_model or identity.caller_model,
        tools_used=tuple(facts.tools_used),
        paths_touched=tuple(facts.turn_edited_files + facts.turn_read_files),
        cwd=identity.cwd,
        prompt_text=prompt_text,
        exhausted_advisors=bstat.exhausted_advisors,
    )
    decision = resolve_route(config, rctx)
    if decision.advisor_id in bstat.exhausted_advisors:
        record_gate("advisor_exhausted")
        return adapter.format_hook_allow(), 0

    if ledger.try_claim_turn(identity.caller, identity.session_id, identity.turn_key) is None:
        record_gate("claim_lost")
        return adapter.format_hook_allow(), 0

    # Stop hooks always run a single advisor to keep turn-end latency bounded.
    single_decision = replace(
        decision,
        advisor_ids=(decision.advisor_id,),
        advisors=(decision.advisor,),
    )
    stop_question = (
        f"The executor is attempting to finish its turn ({trigger_reason}). "
        "Verify whether the changes are complete, safe, and tested at the right layer. "
        "Reply VERDICT: PROCEED unless there is an actionable defect, missed requirement, or missing verification."
    )
    timeout_s = min(config.stop_gate.timeout_seconds, decision.advisor.timeout_seconds)
    req = ConsultRequest(
        identity=identity,
        facts=facts,
        decision=single_decision,
        action="review",
        question=stop_question,
        access="readonly",
        timeout_override=timeout_s,
        trigger=f"hook:stop:{trigger_reason}",
        strict_verdict=True,
    )
    try:
        panel = execute_consultation(config, ledger, req)
    except ConfigError:
        record_gate("config_error")
        return adapter.format_hook_allow(), 0

    result = panel.results[0]
    record_gate("consulted", advice_id=result.advice_id)
    if result.status != "ok" or result.verdict in (None, "PROCEED"):
        return adapter.format_hook_allow(), 0
    return adapter.format_hook_block(decision.advisor_id, decision.route_name, result.raw_output), 0
