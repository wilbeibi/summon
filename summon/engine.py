"""Consultation execution engine: process-group isolation, signal cleanup, parallel panel, and logging."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Iterator

from .adapters import get_adapter
from .bundle import CallerIdentity, assemble_bundle, build_advisor_contract
from .config import AdvisorSpec, ConfigError
from .ledger import Ledger, new_id
from .router import RouteDecision

_VERDICT_RE = re.compile(
    r"^\s*(?:\*\*)?VERDICT(?:\*\*)?\s*[:：]\s*(PROCEED|ADJUST|RETHINK)\b",
    re.IGNORECASE | re.MULTILINE,
)

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen[str]] = set()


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
    status: str  # "ok" | "partial" | "error"
    formatted_output: str
    results: tuple[AdvisorResult, ...]
    duration_ms: int


@dataclass(frozen=True)
class ConsultRequest:
    identity: CallerIdentity
    decision: RouteDecision
    question: str = ""
    plan_path: str = ""
    no_tools: bool = False
    timeout_override: int = 0


def parse_verdict(text: str) -> str | None:
    """The advisor's own verdict, or None: text without a VERDICT line may be a CLI error, not advice."""
    m = _VERDICT_RE.search(text)
    return m.group(1).upper() if m else None


def outcome_label(status: str, verdict: str | None) -> str:
    """One word for what an advisor returned: its verdict, "none" for an answer without one, or the failure."""
    return (verdict or "none") if status == "ok" else status


def _kill_process_groups(procs: list[subprocess.Popen[str]], grace_s: float = 1.5) -> None:
    targets: list[tuple[subprocess.Popen[str], int]] = []
    for proc in procs:
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            continue
        try:
            os.killpg(pgid, signal.SIGTERM)
            targets.append((proc, pgid))
        except OSError:
            continue
    if not targets:
        return
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if all(proc.poll() is not None for proc, _ in targets):
            return
        time.sleep(0.05)
    for proc, pgid in targets:
        if proc.poll() is None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    _kill_process_groups([proc])


@contextmanager
def _termination_cleanup() -> Iterator[None]:
    """Terminate all active advisor process groups when summon receives SIGTERM or SIGHUP."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    handled = [sig for sig in (signal.SIGTERM, signal.SIGHUP) if hasattr(signal, sig.name)]
    previous: dict[signal.Signals, object] = {}

    def _on_signal(signum: int, _frame: object) -> None:
        with _ACTIVE_PROCS_LOCK:
            procs = list(_ACTIVE_PROCS)
        _kill_process_groups(procs, grace_s=1.0)
        raise SystemExit(128 + signum)

    for sig in handled:
        previous[sig] = signal.getsignal(sig)
        signal.signal(sig, _on_signal)
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)  # type: ignore[arg-type]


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
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)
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
    finally:
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.discard(proc)


def run_advisor(
    advisor: AdvisorSpec,
    contract: str,
    bundle: str,
    cwd: str,
    timeout_s: int,
    *,
    no_tools: bool = False,
    advice_id: str | None = None,
) -> AdvisorResult:
    aid = advice_id or new_id("adv")
    adapter = get_adapter(advisor.runner)
    t0 = time.monotonic()
    tmp_out: str | None = None
    scratch_cwd: str | None = None

    if adapter.uses_output_file:
        fd, tmp_out = tempfile.mkstemp(prefix=f"{aid}_{adapter.name}_", suffix=".txt")
        os.close(fd)
    if adapter.use_scratch_cwd_on_no_tools and no_tools:
        scratch_cwd = tempfile.mkdtemp(prefix=f"{aid}_{adapter.name}_empty_")

    exec_cwd = scratch_cwd or cwd
    try:
        argv, stdin_text, env = adapter.build_command(
            advisor,
            contract,
            bundle,
            exec_cwd,
            timeout_s,
            no_tools=no_tools,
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

        return AdvisorResult(
            advice_id=aid,
            advisor_id=advisor.advisor_id,
            status="ok",
            verdict=parse_verdict(output_text),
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


def format_panel_output(
    pairs: list[tuple[AdvisorSpec, AdvisorResult]],
    elapsed_ms: int,
    panel_id: str = "",
) -> PanelResult:
    pid = panel_id or new_id("pan")
    if len(pairs) == 1:
        _, single = pairs[0]
        return PanelResult(
            panel_id=pid,
            status="ok" if single.status == "ok" else "error",
            formatted_output=single.raw_output if single.status == "ok" else (single.error_message or single.status),
            results=(single,),
            duration_ms=elapsed_ms,
        )

    ok_count = sum(1 for _, r in pairs if r.status == "ok")
    total = len(pairs)
    breakdown = ", ".join(f"{spec.advisor_id}={outcome_label(r.status, r.verdict)}" for spec, r in pairs)

    if ok_count == 0:
        errs = "; ".join(f"{spec.advisor_id}: {r.error_message or r.status}" for spec, r in pairs)
        return PanelResult(
            panel_id=pid,
            status="error",
            formatted_output=f"PANEL ERROR ({breakdown})\n{errs}",
            results=tuple(r for _, r in pairs),
            duration_ms=elapsed_ms,
        )

    panel_status = "ok" if ok_count == total else "partial"
    lines = [f"PANEL ({ok_count}/{total} ok — {breakdown})", ""]
    for idx, (spec, r) in enumerate(pairs, start=1):
        tag = f"{'verdict' if r.status == 'ok' else 'status'}={outcome_label(r.status, r.verdict)}"
        lines.append(f"=== [{idx}/{total}] {spec.advisor_id} ({spec.runner}:{spec.model} · {r.duration_ms} ms · {tag}) ===")
        lines.append(r.raw_output if r.raw_output else f"(error: {r.error_message})")
        if idx < total:
            lines.append("")

    return PanelResult(
        panel_id=pid,
        status=panel_status,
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
    no_tools: bool = False,
    timeout_override: int = 0,
    panel_id: str | None = None,
) -> PanelResult:
    pid = panel_id or new_id("pan")
    t0 = time.monotonic()

    def _call_one(spec: AdvisorSpec) -> tuple[AdvisorSpec, AdvisorResult]:
        t_sec = timeout_override if timeout_override > 0 else spec.timeout_seconds
        res = run_advisor(spec, contract, bundle, cwd, t_sec, no_tools=no_tools)
        return spec, res

    with _termination_cleanup():
        if len(advisors) == 1:
            pairs = [_call_one(advisors[0])]
        else:
            with ThreadPoolExecutor(max_workers=len(advisors)) as pool:
                pairs = list(pool.map(_call_one, advisors))

    return format_panel_output(pairs, int((time.monotonic() - t0) * 1000), panel_id=pid)


def build_bundle_and_contract(req: ConsultRequest) -> tuple[str, str]:
    plan_file = Path(req.plan_path).expanduser() if req.plan_path else None
    if plan_file and not plan_file.is_file():
        raise ConfigError(f"plan file not found at {plan_file}. Check the path passed to --plan.")
    bundle = assemble_bundle(req.identity, question=req.question, plan_path=plan_file)
    contract = build_advisor_contract(req.decision.focus, no_tools=req.no_tools)
    _require_prompt_fits(req, len(f"{contract}\n\n{bundle}".encode("utf-8")))
    return bundle, contract


def _require_prompt_fits(req: ConsultRequest, size: int) -> None:
    """Refuse an oversized review before any advisor runs, so no verdict rests on part of the input."""
    limits = {spec.advisor_id: get_adapter(spec.runner).max_prompt_bytes for spec in req.decision.advisors}
    too_small = [f"{advisor_id} (limit {limit:,})" for advisor_id, limit in limits.items() if size > limit]
    if too_small:
        source = f"with {req.plan_path}, the prompt" if req.plan_path else "the prompt"
        raise ConfigError(
            f"{source} is {size:,} bytes, too large for {', '.join(too_small)}. Nothing was sent. "
            "Split the input, for example one diff per path, and review each part; "
            "or name advisors with a higher limit in --to."
        )


def _git_head(cwd: str) -> str:
    """Commit checked out in cwd, or "" outside a repository."""
    try:
        proc = subprocess.run(
            ["git", "-C", cwd or ".", "rev-parse", "--verify", "-q", "HEAD"],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip()


def execute_consultation(ledger: Ledger, req: ConsultRequest) -> PanelResult:
    head_sha = _git_head(req.identity.cwd)  # before the call: a commit made during the review was not reviewed
    bundle, contract = build_bundle_and_contract(req)
    panel = run_panel(
        req.decision.advisors,
        contract,
        bundle,
        req.identity.cwd,
        no_tools=req.no_tools,
        timeout_override=req.timeout_override,
    )
    for spec, res in zip(req.decision.advisors, panel.results):
        ledger.record_consult(
            advice_id=res.advice_id,
            panel_id=panel.panel_id,
            caller=req.identity.caller,
            caller_model=req.identity.caller_model,
            session_id=req.identity.session_id,
            cwd=req.identity.cwd,
            route=req.decision.route_name,
            matched_by=req.decision.matched_by,
            panel_size=len(req.decision.advisors),
            panel_status=panel.status,
            advisor=spec.advisor_id,
            runner=spec.runner,
            advisor_model=spec.model,
            no_tools=req.no_tools,
            plan_path=req.plan_path,
            question=req.question,
            status=res.status,
            verdict=res.verdict,
            output=res.raw_output,
            duration_ms=res.duration_ms,
            exit_code=res.exit_code,
            error_message=res.error_message,
            head_sha=head_sha,
        )
    return panel
