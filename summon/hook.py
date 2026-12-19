"""Record-only Stop hook across Antigravity (agy), Claude Code, and Codex.

Every finished turn the hook sees leaves one `kind="gate"` row. A turn the thresholds flag
(`triggered`) is a possible missed consultation; `summon log --failures` lists the sessions
that had flagged turns and no consultation. The hook never blocks and never calls an advisor.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .adapters import collect_turn_facts, detect_caller_from_hook, get_adapter
from .bundle import TurnFacts
from .config import Config, StopHookConfig
from .ledger import Ledger


def flag_turn(facts: TurnFacts, cfg: StopHookConfig) -> tuple[bool, str]:
    edited_count = len(facts.turn_edited_files)
    if edited_count >= cfg.min_edited_files:
        return True, f"edited_files={edited_count}>={cfg.min_edited_files}"
    if cfg.flag_unverified_edits and edited_count >= 1 and not facts.turn_ran_verification:
        return True, f"edited_without_verification={edited_count}"
    if cfg.flag_tail_failures and facts.tail_consecutive_failures >= 1:
        return True, f"tail_failures={facts.tail_consecutive_failures}"
    return False, "clean_or_readonly_turn"


def handle_stop_hook(
    stdin_raw: str,
    config: Config,
    harness_override: str = "",
    sdir: Path | None = None,
    catchup_bin: str | None = None,
) -> tuple[str, int]:
    """Record one row for the finished turn and return (stdout_text, exit_code). Always allows the stop."""
    try:
        payload = json.loads(stdin_raw) if stdin_raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        return "", 0

    identity = detect_caller_from_hook(payload, harness_override=harness_override)
    adapter = get_adapter(identity.caller)
    allow = adapter.format_hook_allow()

    depth = os.environ.get("ADVISE_DEPTH", "").strip()
    if depth and depth != "0":
        return allow, 0
    if adapter.should_skip_hook(payload, identity):
        return allow, 0
    if payload.get("stop_hook_active") or payload.get("continuationActive"):
        return allow, 0
    if not identity.session_id:
        return allow, 0

    facts = collect_turn_facts(
        identity,
        last_assistant_override=str(payload.get("last_assistant_message") or ""),
        last_user_override=str(payload.get("lastUserInput") or ""),
        catchup_bin=catchup_bin,
    )
    triggered, reason = flag_turn(facts, config.stop_hook)
    Ledger(sdir).record_gate(
        caller=identity.caller,
        caller_model=facts.caller_model or identity.caller_model,
        session_id=identity.session_id,
        turn_key=identity.turn_key,
        cwd=identity.cwd,
        triggered=triggered,
        reason=reason,
        tools_used=facts.tools_used,
        edited_files=len(facts.turn_edited_files),
        ran_verification=facts.turn_ran_verification,
        tail_failures=facts.tail_consecutive_failures,
    )
    return allow, 0
