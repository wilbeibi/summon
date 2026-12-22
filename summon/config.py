"""Configuration schema and loading for summon."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib
from typing import Any

VALID_RUNNERS = frozenset({"codex", "claude", "agy"})
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

DEFAULT_CONFIG_TOML = """\
version = 1

[defaults]
advisors = ["fable", "codex-astra", "carbon"]
timeout_seconds = 90

[stop_hook]
min_edited_files = 2
flag_unverified_edits = true
flag_tail_failures = true

[advisors.fable]
runner = "claude"
model = "fable"
effort = "high"
skip_callers = []
skip_models = ["*fable*"]
timeout_seconds = 300

[advisors.codex]
runner = "codex"
model = "gpt-6.2-sol"
effort = "high"
skip_callers = ["codex"]
skip_models = []
timeout_seconds = 90

[advisors.codex-astra]
runner = "codex"
model = "gpt-6.2-astra"
effort = "high"
skip_callers = ["codex"]
skip_models = []
timeout_seconds = 300

[advisors.carbon]
runner = "agy"
model = "gemini-4-carbon"
effort = "high"
skip_callers = ["agy"]
skip_models = []
timeout_seconds = 300

[advisors.neon]
runner = "agy"
model = "gemini-4-neon"
effort = "high"
skip_callers = ["agy"]
skip_models = []
timeout_seconds = 300

[[routes]]
name = "oracle"
aliases = ["plan", "infra", "design", "architecture", "rfc", "prd", "stuck", "debug"]
description = "Deep reasoning before an approach crystallizes, when stuck, or before declaring done"
advisors = ["fable"]
fanout = 1
focus = "Challenge problem framing and layer ownership, check single-writer invariants and state-machine exits, propose simpler mechanisms, and name concrete falsifiable checks."

[[routes]]
name = "critic"
aliases = ["adversarial", "red-team", "stress-test", "review"]
description = "Adversarial review by two advisors from different providers, independently"
advisors = ["codex-astra", "carbon"]
fanout = 2
focus = "Assume the work is wrong and find where: missed failure paths, unproven premises, invariants a crash or retry breaks. Cite path:line for every finding."

[[routes]]
name = "prose"
aliases = ["writing", "docs", "copy", "text", "polish"]
description = "Writing and polishing text: structure, rhythm, concision, wording"
advisors = ["neon"]
fanout = 1
focus = "Evaluate argument structure, sentence rhythm, concision, and concrete wording. Flag throat-clearing, synonym rotation, and generic filler without flattening the author's voice."

[[routes]]
name = "computer-use"
aliases = ["cua", "gui", "browser", "ui-automation"]
description = "Review GUI desktop control, browser automation, AppleScript, screenshots, and mouse/keyboard actions"
advisors = ["codex"]
fanout = 1
focus = "Verify window/focus races, HiDPI coordinate scaling, selector stability, and idempotent post-action state checks."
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


@dataclass(frozen=True)
class StopHookConfig:
    """Thresholds that flag a finished turn as a possible missed consultation."""

    min_edited_files: int = 2
    flag_unverified_edits: bool = True
    flag_tail_failures: bool = True


@dataclass(frozen=True)
class Config:
    advisors: dict[str, AdvisorSpec]
    routes: tuple[RouteSpec, ...]
    default_advisors: tuple[str, ...]
    default_timeout_seconds: int = 90
    stop_hook: StopHookConfig = field(default_factory=StopHookConfig)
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

    raw_advisors = data.get("advisors")
    if not isinstance(raw_advisors, dict) or not raw_advisors:
        raise ConfigError("[advisors] must define at least one advisor profile.")

    advisors: dict[str, AdvisorSpec] = {}
    for adv_id, spec in raw_advisors.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"[advisors.{adv_id}] must be a table.")
        runner = str(spec.get("runner", "")).strip().lower()
        if runner not in VALID_RUNNERS:
            allowed = ", ".join(sorted(VALID_RUNNERS))
            raise ConfigError(f"advisors.{adv_id}.runner={runner!r} is invalid. Expected one of: {allowed}.")
        model = str(spec.get("model", "")).strip()
        if not model:
            raise ConfigError(f"advisors.{adv_id}.model must be a non-empty string.")
        effort = str(spec.get("effort", "high")).strip().lower()
        if effort not in VALID_EFFORTS:
            allowed = ", ".join(sorted(VALID_EFFORTS))
            raise ConfigError(f"advisors.{adv_id}.effort={effort!r} is invalid. Expected one of: {allowed}.")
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

    default_advisors = _str_tuple(defaults_tbl.get("advisors"), "defaults.advisors")
    if not default_advisors:
        raise ConfigError("defaults.advisors must list at least one advisor ID.")
    for adv_id in default_advisors:
        if adv_id not in advisors:
            known = ", ".join(sorted(advisors))
            raise ConfigError(f"defaults.advisors references unknown advisor {adv_id!r}. Known: {known}.")

    raw_stop = data.get("stop_hook") or {}
    stop_hook = StopHookConfig(
        min_edited_files=max(1, int(raw_stop.get("min_edited_files", 2))),
        flag_unverified_edits=bool(raw_stop.get("flag_unverified_edits", True)),
        flag_tail_failures=bool(raw_stop.get("flag_tail_failures", True)),
    )

    routes: list[RouteSpec] = []
    seen_names: set[str] = set()
    for idx, r in enumerate(data.get("routes") or []):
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
        if not route_advisors:
            raise ConfigError(f"routes[{name}].advisors must list at least one advisor ID.")
        for adv_id in route_advisors:
            if adv_id not in advisors:
                known = ", ".join(sorted(advisors))
                raise ConfigError(f"routes[{name}].advisors references unknown advisor {adv_id!r}. Known: {known}.")
        fanout = max(1, int(r.get("fanout", 1)))
        routes.append(
            RouteSpec(
                name=name,
                advisors=route_advisors,
                fanout=fanout,
                aliases=aliases,
                description=str(r.get("description", "")).strip(),
                focus=str(r.get("focus", "")).strip(),
            )
        )

    return Config(
        advisors=advisors,
        routes=tuple(routes),
        default_advisors=default_advisors,
        default_timeout_seconds=default_timeout,
        stop_hook=stop_hook,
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
