"""Append-only event ledger (`$SUMMON_STATE_DIR/events.jsonl`)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
from typing import Any

from .config import state_dir

# Advice is short by contract (under 400 tokens); the cap only bounds a runaway advisor.
MAX_STORED_OUTPUT_CHARS = 8_000


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}_{ts}_{secrets.token_hex(3)}"


class Ledger:
    """Single writer for `$SUMMON_STATE_DIR/events.jsonl`. Rows are appended, never rewritten."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._base_dir = base_dir

    @property
    def root(self) -> Path:
        return self._base_dir if self._base_dir is not None else state_dir()

    @property
    def events_path(self) -> Path:
        return self.root / "events.jsonl"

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

    def record_consult(
        self,
        *,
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
        question: str,
        reconcile: str,
        status: str,
        verdict: str | None,
        output: str,
        duration_ms: int,
        exit_code: int,
        error_message: str = "",
        head_sha: str = "",
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "kind": "consult",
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
            "question": question,
            "status": status,
            "verdict": verdict,
            "duration_ms": duration_ms,
            "exit_code": exit_code,
            "output": output[:MAX_STORED_OUTPUT_CHARS],
        }
        if reconcile:
            row["reconcile"] = reconcile
        if error_message:
            row["error_message"] = error_message[:400]
        if head_sha:
            row["head_sha"] = head_sha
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
        tools_used: list[str],
        edited_files: int,
        ran_verification: bool,
        tail_failures: int,
    ) -> dict[str, Any]:
        """One row per finished turn the Stop hook saw; `triggered` marks a possible missed consultation."""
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
            "tools_used": list(tools_used[:15]),
            "edited_files": edited_files,
            "ran_verification": ran_verification,
            "tail_failures": tail_failures,
        }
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

    def record_miss(
        self,
        *,
        caller: str,
        caller_model: str,
        session_id: str,
        cwd: str,
        transcript_path: str,
        note: str,
    ) -> dict[str, Any]:
        """A consultation that should have happened and did not, as the user or agent describes it."""
        row: dict[str, Any] = {
            "kind": "miss",
            "miss_id": new_id("miss"),
            "at": utc_now(),
            "caller": caller,
            "caller_model": caller_model,
            "session_id": session_id,
            "cwd": cwd,
            "transcript_path": transcript_path,
            "note": note,
        }
        self.append(row)
        return row
