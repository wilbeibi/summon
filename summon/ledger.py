"""Append-only event ledger, rolling quota accounting, and turn claim fences."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any

from .config import Config, state_dir


@dataclass(frozen=True)
class BudgetStatus:
    calls_1h: int
    max_1h: int
    over_1h: bool
    calls_5h: dict[str, int]
    exhausted_advisors: frozenset[str]


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}_{ts}_{secrets.token_hex(3)}"


def _parse_utc_epoch(iso_str: str) -> float | None:
    if not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class Ledger:
    """Single writer for `$SUMMON_STATE_DIR` (`events.jsonl` and `claims/`)."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._base_dir = base_dir

    @property
    def root(self) -> Path:
        return self._base_dir if self._base_dir is not None else state_dir()

    @property
    def events_path(self) -> Path:
        return self.root / "events.jsonl"

    @property
    def claims_dir(self) -> Path:
        return self.root / "claims"

    def append(self, record: dict[str, Any]) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        fd = os.open(self.events_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        return self.events_path

    def read_events(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.events_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows[-limit:] if limit > 0 else rows

    def record_proposal(
        self,
        *,
        action: str,
        caller: str,
        caller_model: str,
        session_id: str,
        turn_key: str,
        cwd: str,
        route: str,
        matched_by: str,
        proposed_advisors: tuple[str, ...],
        tools_used: list[str],
        turn_edited_files: list[str],
        turn_ran_verification: bool,
        tail_failures: int,
        prompt_excerpt: str,
        question: str,
        reconcile: str,
        plan_path: str,
        access: str,
    ) -> dict[str, Any]:
        row = {
            "kind": "proposal",
            "action": action,
            "proposal_id": new_id("prop"),
            "at": utc_now(),
            "caller": caller,
            "caller_model": caller_model,
            "session_id": session_id,
            "turn_key": turn_key,
            "cwd": cwd,
            "route": route,
            "matched_by": matched_by,
            "proposed_advisors": list(proposed_advisors),
            "tools_used": list(tools_used[:15]),
            "turn_edited_files": list(turn_edited_files[:15]),
            "turn_ran_verification": turn_ran_verification,
            "tail_failures": tail_failures,
            "prompt_excerpt": prompt_excerpt[:600],
            "question": question,
            "reconcile": reconcile,
            "plan_path": plan_path,
            "access": access,
            "no_tools": access == "no_tools",
        }
        self.append(row)
        return row

    def record_decision(
        self,
        *,
        proposal_id: str,
        decision: str,
        proposed_advisors: tuple[str, ...],
        final_advisors: tuple[str, ...],
        route: str,
        reason: str = "",
        implicit: bool = False,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "kind": "decision",
            "proposal_id": proposal_id,
            "at": utc_now(),
            "decision": decision,
            "proposed_advisors": list(proposed_advisors),
            "final_advisors": list(final_advisors),
            "route": route,
        }
        if implicit:
            row["implicit"] = True
        if reason:
            row["reason"] = reason
        self.append(row)
        return row

    def record_consult(
        self,
        *,
        action: str,
        advice_id: str,
        panel_id: str,
        trigger: str,
        caller: str,
        caller_model: str,
        session_id: str,
        turn_key: str,
        cwd: str,
        route: str,
        matched_by: str,
        panel_size: int,
        panel_agreement: str,
        advisor: str,
        runner: str,
        advisor_model: str,
        access: str,
        plan_path: str,
        status: str,
        verdict: str | None,
        duration_ms: int,
        exit_code: int,
        error_message: str = "",
        proposal_id: str = "",
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "kind": "consult",
            "action": action,
            "advice_id": advice_id,
            "panel_id": panel_id,
            "at": utc_now(),
            "trigger": trigger,
            "caller": caller,
            "caller_model": caller_model,
            "session_id": session_id,
            "turn_key": turn_key,
            "cwd": cwd,
            "route": route,
            "matched_by": matched_by,
            "panel_size": panel_size,
            "panel_agreement": panel_agreement,
            "advisor": advisor,
            "runner": runner,
            "advisor_model": advisor_model,
            "access": access,
            "no_tools": access == "no_tools",
            "plan_path": plan_path,
            "status": status,
            "verdict": verdict,
            "duration_ms": duration_ms,
            "exit_code": exit_code,
        }
        if error_message:
            row["error_message"] = error_message[:400]
        if proposal_id:
            row["proposal_id"] = proposal_id
        self.append(row)
        return row

    def record_gate(
        self,
        *,
        caller: str,
        caller_model: str,
        session_id: str,
        turn_key: str,
        cwd: str,
        triggered: bool,
        reason: str,
        outcome: str,
        tools_used: list[str],
        edited_files: int,
        ran_verification: bool,
        tail_failures: int,
        advice_id: str = "",
    ) -> dict[str, Any]:
        """One row per Stop-hook turn evaluation, including turns that were not reviewed."""
        row: dict[str, Any] = {
            "kind": "gate",
            "at": utc_now(),
            "caller": caller,
            "caller_model": caller_model,
            "session_id": session_id,
            "turn_key": turn_key,
            "cwd": cwd,
            "triggered": triggered,
            "reason": reason,
            "outcome": outcome,
            "tools_used": list(tools_used[:15]),
            "edited_files": edited_files,
            "ran_verification": ran_verification,
            "tail_failures": tail_failures,
        }
        if advice_id:
            row["advice_id"] = advice_id
        self.append(row)
        return row

    def record_rating(self, advice_id: str, label: str, note: str = "") -> Path:
        return self.append(
            {
                "kind": "rating",
                "advice_id": advice_id,
                "at": utc_now(),
                "label": label,
                "note": note,
            }
        )

    def find_proposal(self, prop_id: str) -> dict[str, Any] | None:
        needle = prop_id.strip()
        if not needle:
            return None
        matches: list[dict[str, Any]] = []
        for row in self.read_events(limit=0):
            if row.get("kind") != "proposal":
                continue
            pid = str(row.get("proposal_id") or "")
            if pid == needle:
                return row
            if pid.startswith(needle):
                matches.append(row)
        return matches[-1] if len(matches) == 1 else None

    def find_decision(self, prop_id: str) -> dict[str, Any] | None:
        for row in reversed(self.read_events(limit=0)):
            if row.get("kind") == "decision" and row.get("proposal_id") == prop_id:
                return row
        return None

    def already_consulted_turn(self, session_id: str, turn_key: str) -> bool:
        if not session_id or not turn_key:
            return False
        consults = [row for row in self.read_events(limit=0) if row.get("kind") == "consult"]
        for row in reversed(consults[-100:]):
            if (
                row.get("session_id") == session_id
                and row.get("turn_key") == turn_key
                and row.get("status") == "ok"
            ):
                return True
        return False

    def budget_status(self, config: Config, now_epoch: float | None = None) -> BudgetStatus:
        now = now_epoch if now_epoch is not None else time.time()
        calls_1h = 0
        backend_counts_5h: dict[tuple[str, str], int] = {}

        for row in self.read_events(limit=0):
            if row.get("kind") != "consult" or row.get("status") != "ok":
                continue
            ts = _parse_utc_epoch(str(row.get("at") or ""))
            if ts is None:
                continue
            age = now - ts
            if age < 0 or age > 18000:
                continue
            if age <= 3600:
                calls_1h += 1
            runner = str(row.get("runner") or "")
            model = str(row.get("advisor_model") or "")
            adv_name = str(row.get("advisor") or "")
            if not (runner and model) and adv_name in config.advisors:
                runner = config.advisors[adv_name].runner
                model = config.advisors[adv_name].model
            if runner and model:
                bkey = (runner, model)
                backend_counts_5h[bkey] = backend_counts_5h.get(bkey, 0) + 1

        calls_5h: dict[str, int] = {}
        exhausted: set[str] = set()
        for adv_id, spec in config.advisors.items():
            cnt = backend_counts_5h.get((spec.runner, spec.model), 0)
            calls_5h[adv_id] = cnt
            if cnt >= spec.max_calls_per_5h:
                exhausted.add(adv_id)

        return BudgetStatus(
            calls_1h=calls_1h,
            max_1h=config.budget.max_calls_per_hour,
            over_1h=(calls_1h >= config.budget.max_calls_per_hour),
            calls_5h=calls_5h,
            exhausted_advisors=frozenset(exhausted),
        )

    def try_claim_turn(self, harness: str, session_id: str, turn_key: str) -> Path | None:
        self.claims_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(f"{harness}:{session_id}:{turn_key}".encode("utf-8")).hexdigest()[:24]
        claim_path = self.claims_dir / f"{harness}_{digest}.claim"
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
                    "at": utc_now(),
                }
            )
            os.write(fd, (meta + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return claim_path

    def gc_claims(self, days: float = 7.0) -> int:
        if not self.claims_dir.is_dir():
            return 0
        removed = 0
        cutoff = time.time() - (days * 86400.0)
        for path in self.claims_dir.glob("*.claim"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
        return removed
