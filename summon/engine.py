"""Unified consultation execution engine: process isolation, panel synthesis, budgets, and logging."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any

from .adapters import get_adapter
from .bundle import (
    CallerIdentity,
    TurnFacts,
    assemble_bundle,
    assemble_plan_bundle,
    assemble_task_bundle,
    build_advisor_contract,
    build_runner_contract,
    collect_git_summary,
)
from .config import VALID_RUN_ACCESS, AdvisorSpec, Config, ConfigError
from .ledger import BudgetStatus, Ledger, new_id
from .router import RouteDecision

_VERDICT_RE = re.compile(
    r"^\s*(?:\*\*)?VERDICT(?:\*\*)?\s*[:：]\s*(PROCEED|ADJUST|RETHINK)\b",
    re.IGNORECASE | re.MULTILINE,
)
_RUN_STATUS_RE = re.compile(
    r"^\s*(?:\*\*)?STATUS(?:\*\*)?\s*[:：]\s*(DONE|BLOCKED|FAILED)\b",
    re.IGNORECASE | re.MULTILINE,
)
_VERDICT_RANK = {"PROCEED": 1, "ADJUST": 2, "RETHINK": 3}


@dataclass(frozen=True)
class AdvisorResult:
    advice_id: str
    advisor_id: str
    status: str  # "ok" | "timeout" | "error"
    verdict: str | None  # "PROCEED" | "ADJUST" | "RETHINK" | None
    raw_output: str
    error_message: str
    duration_ms: int
    exit_code: int


@dataclass(frozen=True)
class PanelResult:
    panel_id: str
    verdict: str | None
    agreement: str  # "SINGLE" | "UNANIMOUS" | "SPLIT" | "PARTIAL" | "ERROR"
    formatted_output: str
    results: tuple[AdvisorResult, ...]
    duration_ms: int


@dataclass(frozen=True)
class ConsultRequest:
    identity: CallerIdentity
    facts: TurnFacts
    decision: RouteDecision
    action: str = "review"
    question: str = ""
    reconcile: str = ""
    plan_path: str = ""
    access: str = "readonly"
    timeout_override: int = 0
    trigger: str = "ask:direct"
    proposal_id: str = ""
    strict_verdict: bool = False
    force: bool = False


def parse_verdict(text: str, default_when_nonempty: str | None = "ADJUST") -> str | None:
    if not text or not text.strip():
        return None
    m = _VERDICT_RE.search(text)
    if m:
        return m.group(1).upper()
    return default_when_nonempty


def parse_run_status(text: str, default_when_nonempty: str | None = "DONE") -> str | None:
    if not text or not text.strip():
        return None
    m = _RUN_STATUS_RE.search(text)
    if m:
        return m.group(1).upper()
    return default_when_nonempty


def resolve_run_access(
    config: Config,
    decision: RouteDecision,
    *,
    requested: str = "",
    force: bool = False,
) -> str:
    """Resolve effective execution access ('workspace' | 'full') under config policy."""
    route = next((r for r in config.routes if r.name == decision.route_name), None)
    route_access = route.run_access if route else ""
    advisor_access = decision.advisor.run_access
    allowed_full = (route_access == "full") or (advisor_access == "full")

    req = requested.strip().lower()
    if req:
        if req not in VALID_RUN_ACCESS:
            allowed = ", ".join(sorted(VALID_RUN_ACCESS))
            raise ConfigError(f"--access={req!r} is invalid. Expected one of: {allowed}.")
        if req == "full" and not allowed_full and not force:
            raise ConfigError(
                f"access='full' is not enabled for route={decision.route_name!r} / advisor={decision.advisor_id!r}. "
                "Set `run_access = \"full\"` in config.toml or pass `--force`."
            )
        return req
    return "full" if allowed_full else "workspace"


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def run_bounded_process(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout_s: int,
    stdin_text: str | None = None,
) -> tuple[str, str, int, bool]:
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd if cwd and os.path.isdir(cwd) else None,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout_s)
        return stdout or "", stderr or "", int(proc.returncode or 0), False
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=1)
        except Exception:
            stdout, stderr = "", ""
        return stdout or "", stderr or "", 124, True
    except BaseException:
        _kill_process_group(proc)
        raise


def run_advisor(
    advisor: AdvisorSpec,
    contract: str,
    bundle: str,
    cwd: str,
    timeout_s: int,
    *,
    action: str = "review",
    access: str = "readonly",
    advice_id: str | None = None,
    strict_verdict: bool = False,
) -> AdvisorResult:
    aid = advice_id or new_id("adv")
    adapter = get_adapter(advisor.runner)
    t0 = time.monotonic()
    tmp_out: str | None = None
    scratch_cwd: str | None = None

    if adapter.uses_output_file:
        fd, tmp_out = tempfile.mkstemp(prefix=f"{aid}_{adapter.name}_", suffix=".txt")
        os.close(fd)
    if adapter.use_scratch_cwd_on_no_tools and access == "no_tools":
        scratch_cwd = tempfile.mkdtemp(prefix=f"{aid}_{adapter.name}_empty_")

    exec_cwd = scratch_cwd or cwd
    try:
        argv, stdin_text, env = adapter.build_command(
            advisor,
            contract,
            bundle,
            exec_cwd,
            timeout_s,
            access=access,
            output_file=tmp_out,
        )
        stdout, stderr, code, timed_out = run_bounded_process(
            argv, cwd=exec_cwd, env=env, timeout_s=timeout_s, stdin_text=stdin_text
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        if timed_out:
            return AdvisorResult(
                advice_id=aid,
                advisor_id=advisor.advisor_id,
                status="timeout",
                verdict=None,
                raw_output=stdout.strip(),
                error_message=f"advisor {advisor.advisor_id} timed out after {timeout_s}s",
                duration_ms=elapsed_ms,
                exit_code=124,
            )

        output_text = stdout.strip()
        if tmp_out and os.path.isfile(tmp_out):
            file_txt = Path(tmp_out).read_text(encoding="utf-8", errors="replace").strip()
            if file_txt:
                output_text = file_txt

        if code != 0 or not output_text:
            err = (stderr.strip() or stdout.strip() or f"exit code {code}")[:400]
            return AdvisorResult(
                advice_id=aid,
                advisor_id=advisor.advisor_id,
                status="error",
                verdict=None,
                raw_output=output_text,
                error_message=err,
                duration_ms=elapsed_ms,
                exit_code=code if code != 0 else 1,
            )

        if action == "run":
            verdict = parse_run_status(output_text, default_when_nonempty="DONE")
        else:
            verdict = parse_verdict(output_text, default_when_nonempty=None if strict_verdict else "ADJUST")
        return AdvisorResult(
            advice_id=aid,
            advisor_id=advisor.advisor_id,
            status="ok",
            verdict=verdict,
            raw_output=output_text,
            error_message="",
            duration_ms=elapsed_ms,
            exit_code=0,
        )
    except OSError as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return AdvisorResult(
            advice_id=aid,
            advisor_id=advisor.advisor_id,
            status="error",
            verdict=None,
            raw_output="",
            error_message=str(exc),
            duration_ms=elapsed_ms,
            exit_code=127,
        )
    finally:
        if tmp_out:
            try:
                os.unlink(tmp_out)
            except OSError:
                pass
        if scratch_cwd:
            shutil.rmtree(scratch_cwd, ignore_errors=True)


def synthesize_panel_output(
    pairs: list[tuple[AdvisorSpec, AdvisorResult]],
    elapsed_ms: int,
    panel_id: str = "",
) -> PanelResult:
    pid = panel_id or new_id("pan")
    if len(pairs) == 1:
        _, single = pairs[0]
        return PanelResult(
            panel_id=pid,
            verdict=single.verdict,
            agreement="SINGLE" if single.status == "ok" else "ERROR",
            formatted_output=single.raw_output if single.status == "ok" else (single.error_message or single.status),
            results=(single,),
            duration_ms=elapsed_ms,
        )

    ok_pairs = [(spec, r) for spec, r in pairs if r.status == "ok" and r.verdict]
    breakdown = ", ".join(
        f"{spec.advisor_id}={r.verdict if r.status == 'ok' else r.status}"
        for spec, r in pairs
    )
    if not ok_pairs:
        errs = "; ".join(f"{spec.advisor_id}: {r.error_message or r.status}" for spec, r in pairs)
        return PanelResult(
            panel_id=pid,
            verdict=None,
            agreement="ERROR",
            formatted_output=f"PANEL VERDICT: ERROR ({breakdown})\n{errs}",
            results=tuple(r for _, r in pairs),
            duration_ms=elapsed_ms,
        )

    worst_verdict = max(ok_pairs, key=lambda item: _VERDICT_RANK.get(item[1].verdict or "ADJUST", 2))[1].verdict
    distinct_verdicts = {r.verdict for _, r in ok_pairs}
    if len(ok_pairs) < len(pairs):
        agreement = "PARTIAL"
    elif len(distinct_verdicts) == 1:
        agreement = "UNANIMOUS"
    else:
        agreement = "SPLIT"

    lines = [f"PANEL VERDICT: {worst_verdict} (agreement: {agreement} — {breakdown})"]
    if agreement == "SPLIT":
        lines.append("NOTE: Advisors disagreed. Weigh concrete path:line evidence below before acting.")
    lines.append("")

    total = len(pairs)
    for idx, (spec, r) in enumerate(pairs, start=1):
        tag = f"verdict={r.verdict}" if r.status == "ok" else f"status={r.status}"
        lines.append(f"=== [{idx}/{total}] {spec.advisor_id} ({spec.runner}:{spec.model} · {r.duration_ms} ms · {tag}) ===")
        lines.append(r.raw_output if r.raw_output else f"(error: {r.error_message})")
        if idx < total:
            lines.append("")

    return PanelResult(
        panel_id=pid,
        verdict=worst_verdict,
        agreement=agreement,
        formatted_output="\n".join(lines),
        results=tuple(r for _, r in pairs),
        duration_ms=elapsed_ms,
    )


def run_panel(
    advisors: tuple[AdvisorSpec, ...],
    contract: str,
    bundle: str,
    cwd: str,
    *,
    action: str = "review",
    access: str = "readonly",
    timeout_override: int = 0,
    strict_verdict: bool = False,
    panel_id: str | None = None,
) -> PanelResult:
    pid = panel_id or new_id("pan")
    t0 = time.monotonic()

    def _call_one(spec: AdvisorSpec) -> tuple[AdvisorSpec, AdvisorResult]:
        t_sec = timeout_override if timeout_override > 0 else spec.timeout_seconds
        res = run_advisor(
            spec,
            contract,
            bundle,
            cwd,
            t_sec,
            action=action,
            access=access,
            strict_verdict=strict_verdict,
        )
        return spec, res

    if len(advisors) == 1:
        pairs = [_call_one(advisors[0])]
    else:
        with ThreadPoolExecutor(max_workers=len(advisors)) as pool:
            pairs = list(pool.map(_call_one, advisors))

    return synthesize_panel_output(pairs, int((time.monotonic() - t0) * 1000), panel_id=pid)


def enforce_budget(
    config: Config,
    selected_ids: tuple[str, ...],
    ledger: Ledger,
    *,
    force: bool = False,
) -> BudgetStatus:
    bstat = ledger.budget_status(config)
    if force:
        return bstat
    if bstat.over_1h:
        raise ConfigError(
            f"hourly budget cap reached ({bstat.calls_1h}/{bstat.max_1h} advisor calls in last 1h). "
            "Wait for the rolling window or pass --force to override."
        )
    over_5h = [a for a in selected_ids if a in bstat.exhausted_advisors]
    if over_5h:
        detail = ", ".join(f"{a} ({bstat.calls_5h[a]}/{config.advisors[a].max_calls_per_5h})" for a in over_5h)
        raise ConfigError(
            f"5h quota cap reached for {detail}. "
            "Choose another advisor via `--to <advisor>` or pass `--force` to override."
        )
    return bstat


def build_bundle_and_contract(req: ConsultRequest) -> tuple[str, str]:
    if req.action == "run":
        plan_file: Path | None = None
        if req.plan_path:
            plan_file = Path(req.plan_path).expanduser()
            if not plan_file.is_file():
                raise ConfigError(f"plan file not found at {plan_file}. Check the path passed to --plan.")
        task_text = req.question.strip() or (f"Execute the task described in {plan_file}." if plan_file else "")
        if not task_text:
            raise ConfigError("`summon run` requires a task description or `--plan <file>`.")
        git_summary = collect_git_summary(req.identity.cwd, req.facts.turn_edited_files)
        bundle = assemble_task_bundle(req.identity, req.facts, git_summary, task=task_text, plan_path=plan_file)
        contract = build_runner_contract(req.decision.focus, access=req.access)
        return bundle, contract

    if req.plan_path:
        plan_file = Path(req.plan_path).expanduser()
        if not plan_file.is_file():
            raise ConfigError(f"plan file not found at {plan_file}. Check the path passed to --plan.")
        bundle = assemble_plan_bundle(
            req.identity,
            req.facts,
            plan_file,
            question=req.question,
            reconcile_evidence=req.reconcile,
        )
    else:
        git_summary = collect_git_summary(req.identity.cwd, req.facts.turn_edited_files)
        bundle = assemble_bundle(
            req.identity,
            req.facts,
            git_summary,
            question=req.question,
            reconcile_evidence=req.reconcile,
        )
    contract = build_advisor_contract(req.decision.focus, no_tools=(req.access == "no_tools"))
    return bundle, contract


def _enforce_single_writer_for_run(req: ConsultRequest) -> None:
    if req.action == "run" and len(req.decision.advisors) != 1:
        raise ConfigError("`summon run` requires a single executor (fanout=1); parallel multi-agent execution is not allowed.")


def propose_consultation(
    config: Config,
    ledger: Ledger,
    req: ConsultRequest,
) -> tuple[dict[str, Any], BudgetStatus]:
    _enforce_single_writer_for_run(req)
    bstat = enforce_budget(config, req.decision.advisor_ids, ledger, force=req.force)
    latest_user = req.facts.user_requests[-1] if req.facts.user_requests else ""
    prop_row = ledger.record_proposal(
        action=req.action,
        caller=req.identity.caller,
        caller_model=req.facts.caller_model or req.identity.caller_model,
        session_id=req.identity.session_id,
        turn_key=req.identity.turn_key,
        cwd=req.identity.cwd,
        route=req.decision.route_name,
        matched_by=req.decision.matched_by,
        proposed_advisors=req.decision.advisor_ids,
        tools_used=req.facts.tools_used,
        turn_edited_files=req.facts.turn_edited_files,
        turn_ran_verification=req.facts.turn_ran_verification,
        tail_failures=req.facts.tail_consecutive_failures,
        prompt_excerpt=latest_user,
        question=req.question,
        reconcile=req.reconcile,
        plan_path=req.plan_path,
        access=req.access,
    )
    return prop_row, bstat


def execute_consultation(
    config: Config,
    ledger: Ledger,
    req: ConsultRequest,
) -> PanelResult:
    _enforce_single_writer_for_run(req)
    enforce_budget(config, req.decision.advisor_ids, ledger, force=req.force)
    bundle, contract = build_bundle_and_contract(req)
    panel = run_panel(
        req.decision.advisors,
        contract,
        bundle,
        req.identity.cwd,
        action=req.action,
        access=req.access,
        timeout_override=req.timeout_override,
        strict_verdict=req.strict_verdict,
    )
    for spec, res in zip(req.decision.advisors, panel.results):
        ledger.record_consult(
            action=req.action,
            advice_id=res.advice_id,
            panel_id=panel.panel_id,
            trigger=req.trigger,
            caller=req.identity.caller,
            caller_model=req.facts.caller_model or req.identity.caller_model,
            session_id=req.identity.session_id,
            turn_key=req.identity.turn_key,
            cwd=req.identity.cwd,
            route=req.decision.route_name,
            matched_by=req.decision.matched_by,
            panel_size=len(req.decision.advisors),
            panel_agreement=panel.agreement,
            advisor=spec.advisor_id,
            runner=spec.runner,
            advisor_model=spec.model,
            access=req.access,
            plan_path=req.plan_path,
            status=res.status,
            verdict=res.verdict,
            duration_ms=res.duration_ms,
            exit_code=res.exit_code,
            error_message=res.error_message,
            proposal_id=req.proposal_id,
        )
    return panel
