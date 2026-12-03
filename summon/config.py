"""Configuration schema and loading for summon."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib
from typing import Any

VALID_RUNNERS = frozenset({"codex", "claude", "agy"})
VALID_CLASSIFIER_MODES = frozenset({"off", "jev"})
VALID_APPROVAL_MODES = frozenset({"propose", "auto"})
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
VALID_RUN_ACCESS = frozenset({"workspace", "full"})

DEFAULT_CONFIG_TOML = """\
version = 1

[defaults]
advisors = ["opus", "codex", "gemini"]
timeout_seconds = 90

[approval]
mode = "propose"

[budget]
max_calls_per_hour = 12

[classifier]
mode = "off"
model = "jev-latest"
min_confidence = 0.55
timeout_seconds = 2.0

[stop_gate]
enabled = false
min_edited_files = 2
review_unverified_edits = true
review_tail_failures = true
timeout_seconds = 75

[advisors.opus]
runner = "claude"
model = "opus"
effort = "high"
skip_callers = ["claude"]
skip_models = ["*opus*"]
timeout_seconds = 90
max_calls_per_5h = 10

[advisors.codex]
runner = "codex"
model = "gpt-5.4"
effort = "high"
skip_callers = ["codex"]
skip_models = []
timeout_seconds = 90
max_calls_per_5h = 15

[advisors.gemini]
runner = "agy"
model = "gemini-2.5-pro"
effort = "high"
skip_callers = ["agy"]
skip_models = ["*gemini-2.5-pro*"]
timeout_seconds = 180
max_calls_per_5h = 15

[[routes]]
name = "plan"
aliases = ["experiment", "exp", "proposal", "ablation", "research", "prd", "requirements", "rfc"]
description = "Upfront architecture plans, RFCs/PRDs, experiment design, ablations, and eval methodology (parallel panel)"
callers = []
advisors = ["opus", "codex", "gemini"]
fanout = 2
tools = []
paths = ["**/PLAN.md", "**/implementation_plan.md", "**/RFC*.md", "**/PRD*.md"]
keywords = ["experiment", "ablation", "hypothesis", "plan review", "tradeoff", "prd", "rfc"]
focus = "Challenge problem framing, single-writer state ownership, propose simpler mechanisms or stronger controls, and name concrete falsifiable checks before implementation begins."

[[routes]]
name = "computer-use"
aliases = ["cua", "gui", "browser", "ui-automation"]
description = "GUI desktop control, browser automation, AppleScript, screenshots, and mouse/keyboard actions"
callers = ["agy", "claude"]
advisors = ["codex", "gemini"]
fanout = 1
tools = ["*computer*", "*browser*", "*playwright*", "*screencapture*"]
paths = ["**/browser*", "**/e2e/**"]
keywords = ["computer use", "computer-use", "playwright", "osascript", "applescript", "screenshot", "ui automation"]
focus = "Verify window/focus races, HiDPI coordinate scaling, selector stability, and idempotent post-action state checks."

[[routes]]
name = "infra"
aliases = ["systems", "arch", "architecture", "design"]
description = "Systems and infrastructure design, state machines, daemons, launchd/systemd, networking, storage, concurrency, hooks, CLI contracts"
callers = []
advisors = ["opus", "codex", "gemini"]
fanout = 1
tools = []
paths = ["**/DESIGN.md", "**/SPEC.md", "**/ARCH.md", "**/launchd/**", "**/systemd/**", "**/Dockerfile*", "**/*.service", "**/*.plist"]
keywords = ["infra", "architecture", "state machine", "single writer", "invariant", "daemon", "launchd", "systemd", "concurrency", "race condition", "rollout"]
focus = "Check layer ownership, single-writer invariants, state-machine exits (failures/timeouts/crashes), idempotent rerun convergence, and rollout compatibility."

[[routes]]
name = "prose"
aliases = ["writing", "docs", "copy", "text"]
description = "Prose writing, essays, blog posts, documentation clarity, wording, and tone polish"
callers = []
advisors = ["gemini", "opus", "codex"]
fanout = 1
tools = []
paths = ["**/README.md", "**/docs/**/*.md", "**/blog/**"]
keywords = ["prose", "writing", "essay", "blog", "tone", "wording", "polish", "rewrite"]
focus = "Evaluate argument structure, sentence rhythm, concision, and concrete wording. Flag throat-clearing, synonym rotation, and generic filler without flattening the author's voice."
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
    max_calls_per_5h: int = 15
    run_access: str = "workspace"


@dataclass(frozen=True)
class RouteSpec:
    name: str
    advisors: tuple[str, ...]
    fanout: int = 1
    aliases: tuple[str, ...] = ()
    description: str = ""
    callers: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    focus: str = ""
    run_access: str = ""


@dataclass(frozen=True)
class ApprovalConfig:
    mode: str = "propose"


@dataclass(frozen=True)
class BudgetConfig:
    max_calls_per_hour: int = 12


@dataclass(frozen=True)
class ClassifierConfig:
    mode: str = "off"
    model: str = "jev-latest"
    min_confidence: float = 0.55
    timeout_seconds: float = 2.0


@dataclass(frozen=True)
class StopGateConfig:
    enabled: bool = False
    min_edited_files: int = 2
    review_unverified_edits: bool = True
    review_tail_failures: bool = True
    timeout_seconds: int = 75


@dataclass(frozen=True)
class Config:
    advisors: dict[str, AdvisorSpec]
    routes: tuple[RouteSpec, ...]
    default_advisors: tuple[str, ...]
    default_timeout_seconds: int = 90
    approval: ApprovalConfig = field(default_factory=ApprovalConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    classifier: ClassifierConfig = field(default_factory=ClassifierConfig)
    stop_gate: StopGateConfig = field(default_factory=StopGateConfig)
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

    raw_app = data.get("approval") or {}
    app_mode = str(raw_app.get("mode", "propose")).strip().lower()
    if app_mode not in VALID_APPROVAL_MODES:
        allowed = ", ".join(sorted(VALID_APPROVAL_MODES))
        raise ConfigError(f"approval.mode={app_mode!r} is invalid. Expected one of: {allowed}.")
    approval = ApprovalConfig(mode=app_mode)

    raw_budget = data.get("budget") or {}
    max_hourly = int(raw_budget.get("max_calls_per_hour", 12))
    if max_hourly <= 0:
        raise ConfigError("budget.max_calls_per_hour must be positive.")
    budget = BudgetConfig(max_calls_per_hour=max_hourly)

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
        max_5h = int(spec.get("max_calls_per_5h", 15))
        if max_5h <= 0:
            raise ConfigError(f"advisors.{adv_id}.max_calls_per_5h must be positive.")
        adv_run_access = str(spec.get("run_access", "workspace")).strip().lower()
        if adv_run_access not in VALID_RUN_ACCESS:
            allowed = ", ".join(sorted(VALID_RUN_ACCESS))
            raise ConfigError(f"advisors.{adv_id}.run_access={adv_run_access!r} is invalid. Expected one of: {allowed}.")
        advisors[adv_id] = AdvisorSpec(
            advisor_id=adv_id,
            runner=runner,
            model=model,
            effort=effort,
            skip_callers=tuple(x.lower() for x in _str_tuple(spec.get("skip_callers"), f"advisors.{adv_id}.skip_callers")),
            skip_models=_str_tuple(spec.get("skip_models"), f"advisors.{adv_id}.skip_models"),
            timeout_seconds=timeout_s,
            max_calls_per_5h=max_5h,
            run_access=adv_run_access,
        )

    default_advisors = _str_tuple(defaults_tbl.get("advisors"), "defaults.advisors")
    if not default_advisors:
        raise ConfigError("defaults.advisors must list at least one advisor ID.")
    for adv_id in default_advisors:
        if adv_id not in advisors:
            known = ", ".join(sorted(advisors))
            raise ConfigError(f"defaults.advisors references unknown advisor {adv_id!r}. Known: {known}.")

    raw_cls = data.get("classifier") or {}
    cls_mode = str(raw_cls.get("mode", "off")).strip().lower()
    if cls_mode not in VALID_CLASSIFIER_MODES:
        allowed = ", ".join(sorted(VALID_CLASSIFIER_MODES))
        raise ConfigError(f"classifier.mode={cls_mode!r} is invalid. Expected one of: {allowed}.")
    classifier = ClassifierConfig(
        mode=cls_mode,
        model=str(raw_cls.get("model", "jev-latest")).strip() or "jev-latest",
        min_confidence=float(raw_cls.get("min_confidence", 0.55)),
        timeout_seconds=float(raw_cls.get("timeout_seconds", 2.0)),
    )

    raw_stop = data.get("stop_gate") or {}
    stop_gate = StopGateConfig(
        enabled=bool(raw_stop.get("enabled", False)),
        min_edited_files=max(1, int(raw_stop.get("min_edited_files", 2))),
        review_unverified_edits=bool(raw_stop.get("review_unverified_edits", True)),
        review_tail_failures=bool(raw_stop.get("review_tail_failures", True)),
        timeout_seconds=max(5, int(raw_stop.get("timeout_seconds", 75))),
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
        route_run_access = str(r.get("run_access", "")).strip().lower()
        if route_run_access and route_run_access not in VALID_RUN_ACCESS:
            allowed = ", ".join(sorted(VALID_RUN_ACCESS))
            raise ConfigError(f"routes[{name}].run_access={route_run_access!r} is invalid. Expected one of: {allowed}.")
        routes.append(
            RouteSpec(
                name=name,
                advisors=route_advisors,
                fanout=fanout,
                aliases=aliases,
                description=str(r.get("description", "")).strip(),
                callers=tuple(c.lower() for c in _str_tuple(r.get("callers"), f"routes[{name}].callers")),
                tools=_str_tuple(r.get("tools"), f"routes[{name}].tools"),
                paths=_str_tuple(r.get("paths"), f"routes[{name}].paths"),
                keywords=_str_tuple(r.get("keywords"), f"routes[{name}].keywords"),
                focus=str(r.get("focus", "")).strip(),
                run_access=route_run_access,
            )
        )

    return Config(
        advisors=advisors,
        routes=tuple(routes),
        default_advisors=default_advisors,
        default_timeout_seconds=default_timeout,
        approval=approval,
        budget=budget,
        classifier=classifier,
        stop_gate=stop_gate,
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
