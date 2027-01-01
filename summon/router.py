"""Task-domain routing by topic or explicit target, with multi-advisor fan-out and self-exclusion."""

from __future__ import annotations

from dataclasses import dataclass, replace
import difflib
from fnmatch import fnmatchcase

from .adapters import cli_effort as cli_effort_for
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


def _runner_count(config: Config, advisor_ids: list[str]) -> int:
    return len({config.advisors[adv_id].runner for adv_id in advisor_ids})


def _collect_eligible(
    advisor_ids: tuple[str, ...] | list[str],
    config: Config,
    caller: str,
    caller_model: str,
    seen_backends: set[tuple[str, str]],
    skipped_self: list[str],
    *,
    stop_when: object = None,
    already: list[str] | None = None,
) -> list[str]:
    """Append eligible advisors from `advisor_ids`, recording self-exclusions actually evaluated."""
    eligible: list[str] = []
    prior = already or []
    for adv_id in advisor_ids:
        combined = prior + eligible
        if callable(stop_when) and stop_when(combined):
            break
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
    return eligible


def _select_panel(config: Config, route_eligible: list[str], default_eligible: list[str], fanout: int) -> list[str]:
    """Fill `fanout` from the route first, preferring distinct runners, then spill into defaults."""
    selected: list[str] = []
    if fanout > 1:
        seen_runners: set[str] = set()
        for pool in (route_eligible, default_eligible):
            for adv_id in pool:
                if len(selected) >= fanout:
                    return selected
                runner = config.advisors[adv_id].runner
                if runner in seen_runners:
                    continue
                selected.append(adv_id)
                seen_runners.add(runner)
    for pool in (route_eligible, default_eligible):
        for adv_id in pool:
            if len(selected) >= fanout:
                return selected
            if adv_id not in selected:
                selected.append(adv_id)
    return selected


def _pick_advisors(
    candidates: tuple[str, ...],
    config: Config,
    caller: str,
    caller_model: str,
    fanout: int = 1,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Select up to `fanout` advisors from the route, spilling to defaults only when the route cannot fill."""
    seen_backends: set[tuple[str, str]] = set()
    skipped_self: list[str] = []
    route_stop = (lambda ids: len(ids) >= 1) if fanout == 1 else None
    route_eligible = _collect_eligible(
        candidates, config, caller, caller_model, seen_backends, skipped_self, stop_when=route_stop
    )

    default_eligible: list[str] = []
    if len(route_eligible) < fanout:
        defaults = [adv_id for adv_id in config.default_advisors if adv_id not in candidates]

        def defaults_done(combined: list[str]) -> bool:
            if len(combined) < fanout:
                return False
            return fanout == 1 or _runner_count(config, combined) >= fanout

        default_eligible = _collect_eligible(
            defaults,
            config,
            caller,
            caller_model,
            seen_backends,
            skipped_self,
            stop_when=defaults_done,
            already=route_eligible,
        )

    eligible = route_eligible + default_eligible
    if not eligible:
        return (candidates[0],), tuple(skipped_self)
    return tuple(_select_panel(config, route_eligible, default_eligible, fanout)), tuple(skipped_self)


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
    advisors = []
    for advisor_id in selected_ids:
        spec = config.advisors[advisor_id]
        requested = cli_effort or spec.effort
        sent = cli_effort_for(spec.runner, requested)
        advisors.append(replace(spec, effort=sent) if sent != spec.effort else spec)
    advisors = tuple(advisors)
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
