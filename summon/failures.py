"""Failure report derived from the ledger: advice that did not help and consultations that never happened.

Nothing here is stored. Every list is recomputed from append-only rows on each call, so a later
rating or consultation changes the report without rewriting any row.
"""

from __future__ import annotations

from typing import Any


def collect_failures(rows: list[dict[str, Any]], limit: int = 20) -> dict[str, list[dict[str, Any]]]:
    consults = {r.get("advice_id"): r for r in rows if r.get("kind") == "consult" and r.get("advice_id")}
    consulted_sessions = {r.get("session_id") for r in consults.values() if r.get("session_id")}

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
        {k: r.get(k, "") for k in ("at", "miss_id", "caller", "session_id", "cwd", "transcript_path", "note")}
        for r in rows
        if r.get("kind") == "miss"
    ]

    flagged: dict[str, dict[str, Any]] = {}
    for r in rows:
        sid = r.get("session_id")
        if r.get("kind") != "gate" or not r.get("triggered") or not sid or sid in consulted_sessions:
            continue
        entry = flagged.setdefault(
            sid,
            {
                "session_id": sid,
                "caller": r.get("caller", ""),
                "cwd": r.get("cwd", ""),
                "flagged_turns": 0,
                "reasons": [],
                "first_at": r.get("at", ""),
                "last_at": r.get("at", ""),
            },
        )
        entry["flagged_turns"] += 1
        entry["last_at"] = r.get("at", "")
        reason = str(r.get("reason", ""))
        if reason and reason not in entry["reasons"]:
            entry["reasons"].append(reason)
    sessions = sorted(flagged.values(), key=lambda e: e["last_at"], reverse=True)

    noise.sort(key=lambda e: e["at"], reverse=True)
    misses.sort(key=lambda e: e["at"], reverse=True)
    cap = limit if limit > 0 else None
    return {"noise": noise[:cap], "misses": misses[:cap], "unconsulted_sessions": sessions[:cap]}
