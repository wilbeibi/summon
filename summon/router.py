"""Task-domain routing by topic or explicit target, with multi-advisor fan-out and self-exclusion."""

from __future__ import annotations

from dataclasses import dataclass, replace
import difflib
from fnmatch import fnmatchcase

from .config import VALID_EFFORTS, AdvisorSpec, Config, RouteSpec


class RoutingError(ValueError):
    """Raised when explicit --to, --topic, or --effort does not match known definitions."""


@dataclass(frozen=True)
class RoutingContext:
    caller: str = "human"
    caller_model: str = ""
    explicit_to: str | tuple[str, ...] | None = None
    explicit_topic: str | None = None
    effort_override: str = ""


@dataclass(frozen=True)
class RouteDecision:
    route_name: str
    matched_by: str
    advisor_ids: tuple[str, ...]
    advisors: tuple[AdvisorSpec, ...]
    focus: str
    candidates: tuple[str, ...]
    skipped: tuple[str, ...]


def _suggest(bad: str, choices: list[str]) -> str:
    near = difflib.get_close_matches(bad, choices, n=2, cutoff=0.45)
    if near:
        return f" Did you mean {', '.join(repr(x) for x in near)}?"
    return f" Available: {', '.join(choices)}." if choices else ""


def parse_target_list(raw: str | tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if not raw:
        return ()
    items = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for chunk in items:
        for part in chunk.split(","):
            clean = part.strip()
            if clean and clean not in out:
                out.append(clean)
    return tuple(out)


def _is_self_excluded(advisor: AdvisorSpec, caller: str, caller_model: str) -> bool:
    caller_lc = caller.lower().strip()
    if caller_lc and caller_lc in advisor.skip_callers:
        return True
    model_lc = caller_model.lower().strip()
    if model_lc:
        return any(fnmatchcase(model_lc, pat.lower()) for pat in advisor.skip_models)
    return False


def _pick_advisors(
    candidates: tuple[str, ...],
    config: Config,
    caller: str,
    caller_model: str,
    fanout: int = 1,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Select up to `fanout` advisors, skipping the caller's own family and preferring distinct providers."""
    eligible: list[str] = []
    seen_backends: set[tuple[str, str]] = set()
    skipped_self: list[str] = []

    pool = list(candidates) + [a for a in config.default_advisors if a not in candidates]
    for adv_id in pool:
        spec = config.advisors[adv_id]
        backend_key = (spec.runner, spec.model)
        if backend_key in seen_backends:
            continue
        if _is_self_excluded(spec, caller, caller_model):
            if adv_id not in skipped_self:
                skipped_self.append(adv_id)
            continue
        eligible.append(adv_id)
        seen_backends.add(backend_key)

    if not eligible:
        return (candidates[0],), tuple(skipped_self)

    selected: list[str] = []
    if fanout > 1:
        seen_runners: set[str] = set()
        for adv_id in eligible:
            if len(selected) >= fanout:
                break
            runner = config.advisors[adv_id].runner
            if runner in seen_runners:
                continue
            selected.append(adv_id)
            seen_runners.add(runner)

    # Safe fallback: fill remaining slots with distinct (runner, model) pairs if fewer distinct runners exist.
    for adv_id in eligible:
        if len(selected) >= fanout:
            break
        if adv_id not in selected:
            selected.append(adv_id)

    return tuple(selected), tuple(skipped_self)


def _require_route(topic: str, config: Config) -> RouteSpec:
    needle = topic.strip().lower()
    for r in config.routes:
        if r.name == needle or needle in r.aliases:
            return r
    hint = _suggest(needle, [r.name for r in config.routes])
    raise RoutingError(f"unknown topic {topic!r}.{hint}")


def _build_decision(
    route_name: str,
    matched_by: str,
    selected_ids: tuple[str, ...],
    config: Config,
    focus: str,
    candidates: tuple[str, ...],
    skipped: tuple[str, ...] = (),
    *,
    cli_effort: str = "",
) -> RouteDecision:
    advisors = tuple(
        replace(config.advisors[a], effort=cli_effort) if cli_effort and cli_effort != config.advisors[a].effort else config.advisors[a]
        for a in selected_ids
    )
    return RouteDecision(
        route_name=route_name,
        matched_by=matched_by,
        advisor_ids=selected_ids,
        advisors=advisors,
        focus=focus,
        candidates=candidates,
        skipped=skipped,
    )


def resolve_route(config: Config, ctx: RoutingContext) -> RouteDecision:
    caller = (ctx.caller or "human").strip().lower()
    cli_effort = (ctx.effort_override or "").strip().lower()
    if cli_effort and cli_effort not in VALID_EFFORTS:
        raise RoutingError(
            f"unknown effort {ctx.effort_override!r}. Expected one of: {', '.join(sorted(VALID_EFFORTS))}."
        )
    explicit_targets = parse_target_list(ctx.explicit_to)

    if explicit_targets:
        dedup_ids: list[str] = []
        seen_backends: set[tuple[str, str]] = set()
        for target in explicit_targets:
            if target not in config.advisors:
                hint = _suggest(target, sorted(config.advisors))
                raise RoutingError(f"unknown advisor {target!r}.{hint}")
            spec = config.advisors[target]
            bkey = (spec.runner, spec.model)
            if bkey not in seen_backends:
                dedup_ids.append(target)
                seen_backends.add(bkey)
        focus = _require_route(ctx.explicit_topic, config).focus if ctx.explicit_topic else ""
        chosen = tuple(dedup_ids)
        return _build_decision(
            route_name="explicit",
            matched_by=f"--to:{','.join(chosen)}",
            selected_ids=chosen,
            config=config,
            focus=focus,
            candidates=chosen,
            cli_effort=cli_effort,
        )

    if ctx.explicit_topic:
        route = _require_route(ctx.explicit_topic, config)
        chosen, skipped = _pick_advisors(
            route.advisors,
            config,
            caller,
            ctx.caller_model,
            fanout=route.fanout,
        )
        return _build_decision(
            route_name=route.name,
            matched_by=f"topic:{ctx.explicit_topic.strip().lower()}",
            selected_ids=chosen,
            config=config,
            focus=route.focus,
            candidates=route.advisors,
            skipped=skipped,
            cli_effort=cli_effort,
        )

    chosen, skipped = _pick_advisors(config.default_advisors, config, caller, ctx.caller_model, fanout=1)
    return _build_decision(
        route_name="default",
        matched_by="default",
        selected_ids=chosen,
        config=config,
        focus="",
        candidates=config.default_advisors,
        skipped=skipped,
        cli_effort=cli_effort,
    )
