"""Append-only event ledger (`$SUMMON_STATE_DIR/events.jsonl`) and failure report."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
from statistics import median
from typing import Any

from .config import state_dir

# Advice is short by contract (under 600 tokens); the cap only bounds a runaway advisor.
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
        caller: str,
        caller_model: str,
        session_id: str,
        cwd: str,
        route: str,
        matched_by: str,
        panel_size: int,
        panel_status: str = "",
        advisor: str,
        runner: str,
        advisor_model: str,
        advisor_effort: str = "",
        no_tools: bool,
        plan_path: str,
        question: str,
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
            "caller": caller,
            "caller_model": caller_model,
            "session_id": session_id,
            "cwd": cwd,
            "route": route,
            "matched_by": matched_by,
            "panel_size": panel_size,
            "advisor": advisor,
            "runner": runner,
            "advisor_model": advisor_model,
            "no_tools": no_tools,
            "plan_path": plan_path,
            "question": question,
            "status": status,
            "verdict": verdict,
            "duration_ms": duration_ms,
            "exit_code": exit_code,
            "output": output[:MAX_STORED_OUTPUT_CHARS],
        }
        if advisor_effort:
            row["advisor_effort"] = advisor_effort
        if panel_status:
            row["panel_status"] = panel_status
        if error_message:
            row["error_message"] = error_message[:400]
        if head_sha:
            row["head_sha"] = head_sha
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
            "note": note,
        }
        self.append(row)
        return row


def collect_failures(rows: list[dict[str, Any]], limit: int = 20) -> dict[str, list[dict[str, Any]]]:
    """Derive noise-rated advice and recorded misses from append-only ledger rows."""
    consults = {r.get("advice_id"): r for r in rows if r.get("kind") == "consult" and r.get("advice_id")}

    # The newest rating of an advice id is its label; an earlier `noise` can be corrected to `useful`.
    latest_rating: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("kind") == "rating" and r.get("advice_id"):
            latest_rating[r["advice_id"]] = r

    noise: list[dict[str, Any]] = []
    for advice_id, rating in latest_rating.items():
        if rating.get("label") != "noise":
            continue
        consult = consults.get(advice_id, {})
        noise.append(
            {
                "at": rating.get("at", ""),
                "advice_id": advice_id,
                "advisor": consult.get("advisor", ""),
                "route": consult.get("route", ""),
                "question": consult.get("question", ""),
                "output": consult.get("output", ""),
                "note": rating.get("note", ""),
            }
        )

    misses = [
        {k: r.get(k, "") for k in ("at", "miss_id", "caller", "session_id", "cwd", "note")}
        for r in rows
        if r.get("kind") == "miss"
    ]

    noise.sort(key=lambda e: e["at"], reverse=True)
    misses.sort(key=lambda e: e["at"], reverse=True)
    cap = limit if limit > 0 else None
    return {"noise": noise[:cap], "misses": misses[:cap]}


def _new_stats_bucket() -> dict[str, Any]:
    return {"ok": 0, "error": 0, "timeout": 0, "median_ms": None, "useful": 0, "noise": 0, "unrated": 0, "useful_rate": None}


def _tally_call(bucket: dict[str, Any], times: list[int], row: dict[str, Any], latest_rating: dict[str, str]) -> None:
    status = row["status"]
    bucket[status] += 1
    if status != "ok":
        return
    rating = latest_rating.get(str(row.get("advice_id") or ""))
    bucket[rating if rating in ("useful", "noise") else "unrated"] += 1
    if isinstance(row.get("duration_ms"), int):
        times.append(row["duration_ms"])


def _finalize_bucket(bucket: dict[str, Any], times: list[int]) -> None:
    if times:
        bucket["median_ms"] = round(median(times))
    rated = bucket["useful"] + bucket["noise"]
    if rated > 0:
        bucket["useful_rate"] = round(bucket["useful"] / rated, 4)


def advisor_stats(rows: list[dict[str, Any]], limit: int = 0) -> dict[str, dict[str, Any]]:
    """Aggregate counts, median duration, and useful/noise rates by advisor with (route, model, effort) breakdown."""
    latest_rating: dict[str, str] = {}
    for r in rows:
        if r.get("kind") == "rating" and r.get("advice_id"):
            label = str(r.get("label") or "").strip().lower()
            if label in ("useful", "noise"):
                latest_rating[str(r["advice_id"])] = label

    calls = [r for r in rows if r.get("kind") == "consult" and r.get("status") in ("ok", "error", "timeout")]
    if limit > 0:
        calls = calls[-limit:]

    stats: dict[str, dict[str, Any]] = {}
    durations: dict[str, list[int]] = {}
    sub_buckets: dict[str, dict[tuple[str, str, str], dict[str, Any]]] = {}
    sub_durations: dict[tuple[str, str, str, str], list[int]] = {}

    for row in calls:
        advisor = str(row.get("advisor") or "?")
        counts = stats.setdefault(advisor, _new_stats_bucket())
        _tally_call(counts, durations.setdefault(advisor, []), row, latest_rating)

        sub_key = (
            str(row.get("route") or ""),
            str(row.get("advisor_model") or ""),
            str(row.get("advisor_effort") or ""),
        )
        sub = sub_buckets.setdefault(advisor, {}).setdefault(
            sub_key,
            {"route": sub_key[0], "model": sub_key[1], "effort": sub_key[2], **_new_stats_bucket()},
        )
        _tally_call(sub, sub_durations.setdefault((advisor, *sub_key), []), row, latest_rating)

    for advisor, counts in stats.items():
        _finalize_bucket(counts, durations.get(advisor, []))
        breakdown: list[dict[str, Any]] = []
        for sub_key in sorted(sub_buckets.get(advisor, {})):
            sub = sub_buckets[advisor][sub_key]
            _finalize_bucket(sub, sub_durations.get((advisor, *sub_key), []))
            breakdown.append(sub)
        counts["breakdown"] = breakdown
    return stats
