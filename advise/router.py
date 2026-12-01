"""Task-domain routing and orthogonal advisor selection."""

from __future__ import annotations

from dataclasses import dataclass
import difflib
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
from typing import Any, Callable
import urllib.error
import urllib.request

from .config import AdvisorSpec, Config, RouteSpec

JEV_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
_ASCII_WORD_RE = re.compile(r"^[A-Za-z0-9_ -]+$")


class RoutingError(ValueError):
    """Raised when explicit --to or --topic does not match known definitions."""


@dataclass(frozen=True)
class RoutingContext:
    caller: str = "human"
    caller_model: str = ""
    explicit_to: str | None = None
    explicit_topic: str | None = None
    tools_used: tuple[str, ...] = ()
    paths_touched: tuple[str, ...] = ()
    cwd: str = ""
    prompt_text: str = ""


@dataclass(frozen=True)
class RouteDecision:
    route_name: str
    matched_by: str
    advisor_id: str
    advisor: AdvisorSpec
    focus: str
    candidates: tuple[str, ...]
    skipped: tuple[str, ...]


HttpPostFn = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]


def _default_http_post(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _suggest(bad: str, choices: list[str]) -> str:
    near = difflib.get_close_matches(bad, choices, n=2, cutoff=0.45)
    if near:
        return f" Did you mean {', '.join(repr(x) for x in near)}?"
    return f" Available: {', '.join(choices)}." if choices else ""


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    expanded = os.path.expanduser(pattern).replace("\\", "/")
    out = ["^"]
    i = 0
    n = len(expanded)
    while i < n:
        ch = expanded[i]
        if ch == "*":
            if i + 1 < n and expanded[i + 1] == "*":
                if i + 2 < n and expanded[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out), re.IGNORECASE)


def _path_matches(pattern: str, target: str) -> bool:
    if not target:
        return False
    norm = os.path.expanduser(target).replace("\\", "/")
    rx = _glob_to_regex(pattern)
    if rx.match(norm):
        return True
    # Match directory prefix when pattern ends with /** and target is that directory itself.
    if pattern.endswith("/**"):
        base_rx = _glob_to_regex(pattern[:-3])
        if base_rx.match(norm.rstrip("/")):
            return True
    return False


def _keyword_matches(keyword: str, text: str) -> bool:
    if not keyword or not text:
        return False
    if _ASCII_WORD_RE.match(keyword):
        rx = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(keyword)}(?![A-Za-z0-9_])", re.IGNORECASE)
        return bool(rx.search(text))
    return keyword.lower() in text.lower()


def _is_self_excluded(advisor: AdvisorSpec, caller: str, caller_model: str) -> bool:
    caller_lc = caller.lower().strip()
    if caller_lc and caller_lc in advisor.skip_callers:
        return True
    model_lc = caller_model.lower().strip()
    if model_lc:
        for pat in advisor.skip_models:
            if fnmatchcase(model_lc, pat.lower()):
                return True
    return False


def _pick_orthogonal_advisor(
    candidates: tuple[str, ...],
    config: Config,
    caller: str,
    caller_model: str,
) -> tuple[str, tuple[str, ...]]:
    skipped: list[str] = []
    for adv_id in candidates:
        spec = config.advisors[adv_id]
        if not _is_self_excluded(spec, caller, caller_model):
            return adv_id, tuple(skipped)
        skipped.append(adv_id)

    for adv_id in config.default_advisors:
        if adv_id in skipped:
            continue
        spec = config.advisors[adv_id]
        if not _is_self_excluded(spec, caller, caller_model):
            return adv_id, tuple(skipped)
        skipped.append(adv_id)

    return candidates[0], tuple(skipped)


def _find_route_by_topic(topic: str, routes: tuple[RouteSpec, ...]) -> RouteSpec | None:
    needle = topic.strip().lower()
    for r in routes:
        if r.name == needle or needle in r.aliases:
            return r
    return None


def _classify_with_jev(
    eligible_routes: list[RouteSpec],
    config: Config,
    ctx: RoutingContext,
    http_post: HttpPostFn,
) -> tuple[RouteSpec, str] | None:
    api_key = (os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY") or "").strip()
    if not api_key or not eligible_routes:
        return None

    criteria: dict[str, str] = {
        r.name: (r.description or f"Tasks matching {r.name}") for r in eligible_routes
    }
    criteria["default"] = "General coding or tasks that do not clearly belong to any specialized category above"

    state = {
        "caller": ctx.caller,
        "cwd_name": Path(ctx.cwd).name if ctx.cwd else "",
        "tools_used": list(ctx.tools_used[:12]),
        "file_names": [Path(p).name for p in ctx.paths_touched[:12]],
        "prompt_excerpt": ctx.prompt_text[:1500],
    }
    payload = {
        "model": config.classifier.model,
        "state": state,
        "questions": {
            "route": {
                "type": "choice",
                "instructions": "Which task domain best describes this agent turn?",
                "criteria": criteria,
            }
        },
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        resp = http_post(JEV_ENDPOINT, headers, payload, config.classifier.timeout_seconds)
    except (OSError, urllib.error.URLError, TimeoutError, ValueError):
        return None

    answers = resp.get("answers") if isinstance(resp, dict) else None
    route_ans = answers.get("route") if isinstance(answers, dict) else None
    if not isinstance(route_ans, dict):
        return None
    choice = str(route_ans.get("choice") or "").strip().lower()
    try:
        confidence = float(route_ans.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    if not choice or choice == "default" or confidence < config.classifier.min_confidence:
        return None
    for r in eligible_routes:
        if r.name == choice:
            return r, f"jev:{choice}:{confidence:.2f}"
    return None


def resolve_route(
    config: Config,
    ctx: RoutingContext,
    http_post: HttpPostFn = _default_http_post,
) -> RouteDecision:
    caller = (ctx.caller or "human").strip().lower()

    if ctx.explicit_to:
        target = ctx.explicit_to.strip()
        if target not in config.advisors:
            hint = _suggest(target, sorted(config.advisors))
            raise RoutingError(f"unknown advisor {target!r}.{hint}")
        spec = config.advisors[target]
        focus = ""
        if ctx.explicit_topic:
            matched_route = _find_route_by_topic(ctx.explicit_topic, config.routes)
            if matched_route is None:
                all_topics = [r.name for r in config.routes]
                hint = _suggest(ctx.explicit_topic.strip().lower(), all_topics)
                raise RoutingError(f"unknown topic {ctx.explicit_topic!r}.{hint}")
            focus = matched_route.focus
        return RouteDecision(
            route_name="explicit",
            matched_by=f"--to:{target}",
            advisor_id=target,
            advisor=spec,
            focus=focus,
            candidates=(target,),
            skipped=(),
        )

    if ctx.explicit_topic:
        matched_route = _find_route_by_topic(ctx.explicit_topic, config.routes)
        if matched_route is None:
            all_topics = [r.name for r in config.routes]
            hint = _suggest(ctx.explicit_topic.strip().lower(), all_topics)
            raise RoutingError(f"unknown topic {ctx.explicit_topic!r}.{hint}")
        adv_id, skipped = _pick_orthogonal_advisor(matched_route.advisors, config, caller, ctx.caller_model)
        return RouteDecision(
            route_name=matched_route.name,
            matched_by=f"topic:{ctx.explicit_topic.strip().lower()}",
            advisor_id=adv_id,
            advisor=config.advisors[adv_id],
            focus=matched_route.focus,
            candidates=matched_route.advisors,
            skipped=skipped,
        )

    all_paths = tuple([ctx.cwd] + list(ctx.paths_touched)) if ctx.cwd else ctx.paths_touched
    eligible_for_jev: list[RouteSpec] = []

    for route in config.routes:
        if route.callers and caller not in route.callers:
            continue
        eligible_for_jev.append(route)

        matched_reason: str | None = None
        for tool_pat in route.tools:
            pat_lc = tool_pat.lower()
            if any(fnmatchcase(t.lower(), pat_lc) for t in ctx.tools_used):
                matched_reason = f"tool:{tool_pat}"
                break

        if matched_reason is None:
            for path_pat in route.paths:
                if any(_path_matches(path_pat, p) for p in all_paths):
                    matched_reason = f"path:{path_pat}"
                    break

        if matched_reason is None:
            for kw in route.keywords:
                if _keyword_matches(kw, ctx.prompt_text):
                    matched_reason = f"keyword:{kw}"
                    break

        if matched_reason is not None:
            adv_id, skipped = _pick_orthogonal_advisor(route.advisors, config, caller, ctx.caller_model)
            return RouteDecision(
                route_name=route.name,
                matched_by=matched_reason,
                advisor_id=adv_id,
                advisor=config.advisors[adv_id],
                focus=route.focus,
                candidates=route.advisors,
                skipped=skipped,
            )

    if config.classifier.mode == "jev":
        jev_hit = _classify_with_jev(eligible_for_jev, config, ctx, http_post)
        if jev_hit is not None:
            route, matched_reason = jev_hit
            adv_id, skipped = _pick_orthogonal_advisor(route.advisors, config, caller, ctx.caller_model)
            return RouteDecision(
                route_name=route.name,
                matched_by=matched_reason,
                advisor_id=adv_id,
                advisor=config.advisors[adv_id],
                focus=route.focus,
                candidates=route.advisors,
                skipped=skipped,
            )

    adv_id, skipped = _pick_orthogonal_advisor(config.default_advisors, config, caller, ctx.caller_model)
    return RouteDecision(
        route_name="default",
        matched_by="default",
        advisor_id=adv_id,
        advisor=config.advisors[adv_id],
        focus="",
        candidates=config.default_advisors,
        skipped=skipped,
    )
