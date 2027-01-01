"""Configuration schema and loading for summon."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import tomllib
from typing import Any

VALID_RUNNERS = frozenset({"codex", "claude", "agy"})
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

DEFAULT_CONFIG_TOML = """\
version = 1

[defaults]
advisors = ["opus", "codex-astra", "neon"]
timeout_seconds = 120

[advisors.opus]
runner = "claude"
model = "opus"
effort = "high"
skip_callers = []
skip_models = ["*opus*"]
timeout_seconds = 240

[advisors.sonnet]
runner = "claude"
model = "sonnet"
effort = "medium"
skip_callers = []
skip_models = ["*sonnet*"]
timeout_seconds = 90

[advisors.fable]
runner = "claude"
model = "fable"
effort = "high"
skip_callers = []
skip_models = ["*fable*"]
timeout_seconds = 360

[advisors.codex-astra]
runner = "codex"
model = "gpt-6.3-astra"
effort = "high"
skip_callers = ["codex"]
skip_models = []
timeout_seconds = 240

[advisors.codex]
runner = "codex"
model = "gpt-6.2-sol"
effort = "high"
skip_callers = ["codex"]
skip_models = []
timeout_seconds = 120

[advisors.neon]
runner = "agy"
model = "gemini-4-neon"
effort = "xhigh"
skip_callers = ["agy"]
skip_models = []
timeout_seconds = 300

[advisors.carbon]
runner = "agy"
model = "gemini-4-carbon"
effort = "high"
skip_callers = ["agy"]
skip_models = []
timeout_seconds = 300

[[routes]]
name = "oracle"
aliases = ["plan", "infra", "design", "architecture", "rfc", "prd"]
description = "Upfront architecture and design critique before an approach crystallizes"
advisors = ["opus", "neon", "codex-astra"]
fanout = 1
focus = "Challenge problem framing and layer ownership, check single-writer invariants and state-machine exits, propose simpler mechanisms, and name concrete falsifiable checks."

[[routes]]
name = "review"
aliases = ["diff", "pr", "pre-commit", "audit"]
description = "Single-advisor cross-family code review for diffs and pre-commit checks"
advisors = ["neon", "codex-astra", "opus"]
fanout = 1
focus = "Find regressions, edge-case bugs, broken callers, concurrency/error-handling flaws, and missing tests introduced by this change. Cite path:line for every finding."

[[routes]]
name = "critic"
aliases = ["adversarial", "red-team", "stress-test", "panel"]
description = "Adversarial parallel review by two advisors from different providers"
advisors = ["codex-astra", "neon", "opus"]
fanout = 2
effort = "xhigh"
focus = "Assume the work is wrong and find where: missed failure paths, unproven premises, security or performance regressions, and invariants a crash or retry breaks. Cite path:line for every finding."

[[routes]]
name = "debug"
aliases = ["stuck", "root-cause", "deep", "incident"]
description = "Deep root-cause analysis when stuck in a debugging loop or chasing subtle regressions"
advisors = ["fable", "codex-astra", "neon"]
fanout = 1
focus = "Question inherited assumptions, separate symptoms from root causes, identify subtle state or timing defects, and propose the smallest falsifying experiment."

[[routes]]
name = "frontend"
aliases = ["ui", "css", "web", "layout"]
description = "Frontend UI, layout, CSS, accessibility, and interactive component review"
advisors = ["opus", "codex-astra", "carbon"]
fanout = 1
focus = "Inspect layout geometry, responsive overflow, visual hierarchy, accessibility, state synchronization, and console/runtime edge cases."

[[routes]]
name = "prose"
aliases = ["writing", "docs", "copy", "text", "polish"]
description = "Writing and polishing text: structure, rhythm, concision, wording"
advisors = ["carbon", "opus", "codex-astra"]
fanout = 1
focus = "Evaluate argument structure, sentence rhythm, concision, and concrete wording. Flag throat-clearing, synonym rotation, and generic filler without flattening the author's voice."

[[routes]]
name = "computer-use"
aliases = ["cua", "gui", "browser", "ui-automation"]
description = "Review GUI desktop control, browser automation, AppleScript, screenshots, and mouse/keyboard actions"
advisors = ["opus", "codex-astra", "neon", "codex"]
fanout = 1
focus = "Verify window/focus races, HiDPI coordinate scaling, selector stability, and idempotent post-action state checks."

[[routes]]
name = "quick"
aliases = ["fast", "sanity", "triage"]
description = "Fast, low-latency sanity check for scoped changes or quick questions"
advisors = ["sonnet", "codex", "neon"]
fanout = 1
effort = "medium"
focus = "Give a fast, high-signal sanity check: flag only clear bugs, broken assumptions, or missing edge cases."
"""


class ConfigError(ValueError):
    """Raised when config.toml has invalid syntax or references."""


@dataclass(frozen=True)
class AdvisorSpec:
    advisor_id: str
    runner: str
    model: str
    effort: str = "high"
    skip_callers: tuple[str, ...] = ()
    skip_models: tuple[str, ...] = ()
    timeout_seconds: int = 90


@dataclass(frozen=True)
class RouteSpec:
    name: str
    advisors: tuple[str, ...]
    fanout: int = 1
    aliases: tuple[str, ...] = ()
    description: str = ""
    focus: str = ""
    effort: str = ""
    distinct_runners: bool = True


@dataclass(frozen=True)
class Config:
    advisors: dict[str, AdvisorSpec]
    routes: tuple[RouteSpec, ...]
    default_advisors: tuple[str, ...]
    default_timeout_seconds: int = 90
    source_path: Path | None = None


def _data_dir(kind: str, parent: Path, marker: str) -> Path:
    for prefix in ("SUMMON", "ADVISE"):
        raw = os.environ.get(f"{prefix}_{kind}_DIR", "").strip()
        if raw:
            return Path(raw).expanduser()
    current = parent / "summon"
    legacy = parent / "advise"
    if not (current / marker).exists() and (legacy / marker).exists():
        return legacy
    return current


def config_dir() -> Path:
    return _data_dir("CONFIG", Path.home() / ".config", "config.toml")


def state_dir() -> Path:
    return _data_dir("STATE", Path.home() / ".local" / "state", "events.jsonl")


def _str_tuple(val: Any, field_name: str) -> tuple[str, ...]:
    if val is None:
        return ()
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfigError(f"{field_name} must be a list of strings in config.toml.")
    return tuple(x.strip() for x in val if x.strip())


def _require_advisor_refs(adv_ids: tuple[str, ...], advisors: dict[str, AdvisorSpec], field_name: str) -> None:
    if not adv_ids:
        raise ConfigError(f"{field_name} must list at least one advisor ID.")
    for adv_id in adv_ids:
        if adv_id not in advisors:
            known = ", ".join(sorted(advisors))
            raise ConfigError(f"{field_name} references unknown advisor {adv_id!r}. Known: {known}.")


def _parse_advisors(raw_advisors: Any, default_timeout: int) -> dict[str, AdvisorSpec]:
    if not isinstance(raw_advisors, dict) or not raw_advisors:
        raise ConfigError("[advisors] must define at least one advisor profile.")

    advisors: dict[str, AdvisorSpec] = {}
    for adv_id, spec in raw_advisors.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"[advisors.{adv_id}] must be a table.")
        runner = str(spec.get("runner", "")).strip().lower()
        if runner not in VALID_RUNNERS:
            raise ConfigError(
                f"advisors.{adv_id}.runner={runner!r} is invalid. Expected one of: {', '.join(sorted(VALID_RUNNERS))}."
            )
        model = str(spec.get("model", "")).strip()
        if not model:
            raise ConfigError(f"advisors.{adv_id}.model must be a non-empty string.")
        effort = str(spec.get("effort", "high")).strip().lower()
        if effort not in VALID_EFFORTS:
            raise ConfigError(
                f"advisors.{adv_id}.effort={effort!r} is invalid. Expected one of: {', '.join(sorted(VALID_EFFORTS))}."
            )
        timeout_s = int(spec.get("timeout_seconds", default_timeout))
        if timeout_s <= 0:
            raise ConfigError(f"advisors.{adv_id}.timeout_seconds must be positive.")
        advisors[adv_id] = AdvisorSpec(
            advisor_id=adv_id,
            runner=runner,
            model=model,
            effort=effort,
            skip_callers=tuple(x.lower() for x in _str_tuple(spec.get("skip_callers"), f"advisors.{adv_id}.skip_callers")),
            skip_models=_str_tuple(spec.get("skip_models"), f"advisors.{adv_id}.skip_models"),
            timeout_seconds=timeout_s,
        )
    return advisors


def _parse_routes(raw_routes: Any, advisors: dict[str, AdvisorSpec]) -> tuple[RouteSpec, ...]:
    routes: list[RouteSpec] = []
    seen_names: set[str] = set()
    for idx, r in enumerate(raw_routes or []):
        if not isinstance(r, dict):
            raise ConfigError(f"routes[{idx}] must be a table.")
        name = str(r.get("name", "")).strip().lower()
        if not name:
            raise ConfigError(f"routes[{idx}].name must be non-empty.")
        if name in seen_names:
            raise ConfigError(f"duplicate route name {name!r} in config.toml.")
        seen_names.add(name)
        aliases = tuple(a.lower() for a in _str_tuple(r.get("aliases"), f"routes[{name}].aliases"))
        for alias in aliases:
            if alias in seen_names:
                raise ConfigError(f"route alias {alias!r} collides with an existing route name or alias.")
            seen_names.add(alias)
        route_advisors = _str_tuple(r.get("advisors"), f"routes[{name}].advisors")
        _require_advisor_refs(route_advisors, advisors, f"routes[{name}].advisors")
        raw_effort = str(r.get("effort", "")).strip().lower()
        if raw_effort and raw_effort not in VALID_EFFORTS:
            raise ConfigError(
                f"routes[{name}].effort={raw_effort!r} is invalid. Expected one of: {', '.join(sorted(VALID_EFFORTS))}."
            )
        raw_distinct = r.get("distinct_runners", True)
        if not isinstance(raw_distinct, bool):
            raise ConfigError(f"routes[{name}].distinct_runners must be a boolean in config.toml.")
        routes.append(
            RouteSpec(
                name=name,
                advisors=route_advisors,
                fanout=max(1, int(r.get("fanout", 1))),
                aliases=aliases,
                description=str(r.get("description", "")).strip(),
                focus=str(r.get("focus", "")).strip(),
                effort=raw_effort,
                distinct_runners=raw_distinct,
            )
        )
    return tuple(routes)


def parse_config(raw_toml: str, source_path: Path | None = None) -> Config:
    try:
        data = tomllib.loads(raw_toml)
    except tomllib.TOMLDecodeError as exc:
        loc = f" in {source_path}" if source_path else ""
        raise ConfigError(f"invalid TOML syntax{loc}: {exc}. Fix syntax or inspect config.example.toml.") from exc

    defaults_tbl = data.get("defaults") or {}
    default_timeout = int(defaults_tbl.get("timeout_seconds", 90))
    if default_timeout <= 0:
        raise ConfigError("defaults.timeout_seconds must be positive.")

    advisors = _parse_advisors(data.get("advisors"), default_timeout)
    default_advisors = _str_tuple(defaults_tbl.get("advisors"), "defaults.advisors")
    _require_advisor_refs(default_advisors, advisors, "defaults.advisors")
    routes = _parse_routes(data.get("routes"), advisors)

    return Config(
        advisors=advisors,
        routes=routes,
        default_advisors=default_advisors,
        default_timeout_seconds=default_timeout,
        source_path=source_path,
    )


def load_config(explicit_path: Path | None = None) -> Config:
    if explicit_path is not None:
        if not explicit_path.is_file():
            raise ConfigError(
                f"config file not found at {explicit_path}. Copy config.example.toml there or omit --config."
            )
        return parse_config(explicit_path.read_text(encoding="utf-8"), source_path=explicit_path)

    candidate = config_dir() / "config.toml"
    if candidate.is_file():
        return parse_config(candidate.read_text(encoding="utf-8"), source_path=candidate)
    return parse_config(DEFAULT_CONFIG_TOML, source_path=None)
