"""Consultation execution engine: process-group isolation, signal cleanup, parallel panel, and logging."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Callable, Generator

from .adapters import get_adapter
from .bundle import CallerIdentity, assemble_bundle, build_advisor_contract
from .config import AdvisorSpec, ConfigError
from .ledger import Ledger, new_id
from .router import RouteDecision

_VERDICT_RE = re.compile(
    r"^\s*(?:\*\*)?VERDICT(?:\*\*)?\s*[:：]\s*(PROCEED|ADJUST|RETHINK)\b",
    re.IGNORECASE | re.MULTILINE,
)

STOP_POLL_S = 0.2
PROGRESS_INTERVAL_S = 120
_stop_signal: signal.Signals | None = None  # written only by the handler in _stop_on_signal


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
    stop_signal: int = 0  # the signal that ended the panel early, or 0


@dataclass(frozen=True)
class ConsultRequest:
    identity: CallerIdentity
    decision: RouteDecision
    question: str = ""
    plan_path: str = ""
    no_tools: bool = False
    timeout_override: int = 0
    enable_x_tools: bool = False

    def no_tools_for(self, spec: AdvisorSpec) -> bool:
        return self.no_tools or (spec.runner == "grok" and not self.enable_x_tools)


def parse_verdict(text: str) -> str | None:
    """The advisor's own verdict, or None: text without a VERDICT line may be a CLI error, not advice."""
    m = _VERDICT_RE.search(text)
    return m.group(1).upper() if m else None


def outcome_label(status: str, verdict: str | None) -> str:
    """One word for what an advisor returned: its verdict, "none" for an answer without one, or the failure."""
    return (verdict or "none") if status == "ok" else status


def _kill_process_group(proc: subprocess.Popen[str], grace_s: float = 1.0) -> None:
    """SIGTERM the advisor's group, then SIGKILL it if any member is left, even one that outlived its leader."""
    # start_new_session makes the advisor a group leader, so its pid still names the group after it exits.
    deadline = time.monotonic() + grace_s
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        while time.monotonic() < deadline:
            time.sleep(0.05)
            proc.poll()  # reap the leader; an unreaped one keeps its group visible
            os.killpg(proc.pid, 0)
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass  # the group is gone


@contextmanager
def _stop_on_signal() -> Generator[None, None, None]:
    """Turn SIGINT, SIGTERM, and SIGHUP into a stop request, so results are recorded before summon exits.

    The handler only sets a flag. Each call to run_bounded_process sees it and kills the process it started.
    """
    global _stop_signal
    _stop_signal = None
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _request_stop(signum: int, _frame: object) -> None:
        global _stop_signal
        _stop_signal = signal.Signals(signum)

    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) is not signal.SIG_IGN:  # keep what nohup or a background shell job ignores
            previous[sig] = signal.signal(sig, _request_stop)
    try:
        yield
    finally:
        _stop_signal = None
        for sig, old in previous.items():
            signal.signal(sig, old)


def run_bounded_process(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout_s: int,
    stdin_text: str | None = None,
) -> tuple[str, str, int, bool]:
    with tempfile.TemporaryFile("w+", encoding="utf-8") as stdin_file:
        # A file, not a pipe: on Python 3.11, retrying communicate() after a timeout drops unsent input.
        stdin_file.write(stdin_text or "")
        stdin_file.seek(0)
        proc = subprocess.Popen(
            argv,
            stdin=stdin_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd if cwd and os.path.isdir(cwd) else None,
            env=env,
            start_new_session=True,
        )
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                left = max(0.0, deadline - time.monotonic())
                stdout, stderr = proc.communicate(timeout=min(STOP_POLL_S, left))
                return stdout or "", stderr or "", int(proc.returncode or 0), False
            except subprocess.TimeoutExpired:
                if _stop_signal is not None or time.monotonic() >= deadline:
                    break
    except BaseException:
        _kill_process_group(proc)
        raise
    timed_out = _stop_signal is None
    _kill_process_group(proc)
    try:
        stdout, stderr = proc.communicate(timeout=1)
    except Exception:
        stdout, stderr = "", ""
    return stdout or "", stderr or "", 124 if timed_out else 128 + int(_stop_signal or 0), timed_out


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
    if adapter.use_scratch_cwd or (adapter.use_scratch_cwd_on_no_tools and no_tools):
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
            err = (stderr.strip() or stdout.strip() or f"exit code {code}")[-400:]  # CLIs print the reason last
            if _stop_signal is not None:
                err = f"stopped by {_stop_signal.name} before it finished"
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


def _run_advisors(
    req: ConsultRequest,
    contracts: dict[str, str],
    bundle: str,
    on_wait: Callable[[str], None] | None,
) -> Generator[tuple[int, AdvisorSpec, AdvisorResult], None, None]:
    advisors = req.decision.advisors

    def _call_one(idx: int, spec: AdvisorSpec) -> tuple[int, AdvisorSpec, AdvisorResult]:
        timeout = req.timeout_override if req.timeout_override > 0 else spec.timeout_seconds
        return idx, spec, run_advisor(
            spec, contracts[spec.advisor_id], bundle, req.identity.cwd, timeout, no_tools=req.no_tools_for(spec)
        )

    if len(advisors) == 1 and on_wait is None:
        yield _call_one(0, advisors[0])
        return

    with ThreadPoolExecutor(max_workers=len(advisors)) as pool:
        pending = {pool.submit(_call_one, idx, spec): spec.advisor_id for idx, spec in enumerate(advisors)}
        try:
            while pending:
                done, _ = wait(
                    pending,
                    timeout=PROGRESS_INTERVAL_S if on_wait is not None else None,
                    return_when=FIRST_COMPLETED,
                )
                if not done and on_wait is not None:
                    on_wait(", ".join(pending.values()))
                for future in done:
                    del pending[future]
                    yield future.result()
        finally:
            if pending:
                global _stop_signal
                if _stop_signal is None:
                    _stop_signal = signal.SIGTERM


def build_bundle_and_contract(req: ConsultRequest, head_sha: str | None = None) -> tuple[str, str, dict[str, str]]:
    plan_file = Path(req.plan_path).expanduser() if req.plan_path else None
    if plan_file and not plan_file.is_file():
        raise ConfigError(f"plan file not found at {plan_file}. Check the path passed to --plan.")
    bundle = assemble_bundle(req.identity, question=req.question, plan_path=plan_file)
    base_contract = build_advisor_contract(req.decision.focus, no_tools=req.no_tools)
    head = _git_head(req.identity.cwd) if head_sha is None else head_sha
    contracts = {
        spec.advisor_id: f"{get_adapter(spec.runner).contract_prefix(head_sha=head, no_tools=req.no_tools)}{base_contract}"
        for spec in req.decision.advisors
    }
    for spec in req.decision.advisors:
        if spec.runner == "grok":
            no_tools = req.no_tools_for(spec)
            contracts[spec.advisor_id] = build_advisor_contract(
                req.decision.focus, no_tools=no_tools, x_tools=not no_tools,
            )
    _require_prompt_fits(req, bundle, contracts)
    return bundle, base_contract, contracts


def _require_prompt_fits(req: ConsultRequest, bundle: str, contracts: dict[str, str]) -> None:
    """Refuse an oversized review before any advisor runs, so no verdict rests on part of the input."""
    too_small: list[str] = []
    oversized = 0
    for spec in req.decision.advisors:
        limit = get_adapter(spec.runner).max_prompt_bytes
        size = len(f"{contracts[spec.advisor_id]}\n\n{bundle}".encode("utf-8"))
        if size > limit:
            oversized = max(oversized, size)
            too_small.append(f"{spec.advisor_id} (limit {limit:,})")
    if too_small:
        source = f"with {req.plan_path}, the prompt" if req.plan_path else "the prompt"
        raise ConfigError(
            f"{source} is {oversized:,} bytes, too large for {', '.join(too_small)}. Nothing was sent. "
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


def execute_consultation(
    ledger: Ledger,
    req: ConsultRequest,
    *,
    on_result: Callable[[AdvisorResult], None] | None = None,
    on_wait: Callable[[str], None] | None = None,
) -> PanelResult:
    head_sha = _git_head(req.identity.cwd)  # before the call: a commit made during the review was not reviewed
    bundle, _, contracts = build_bundle_and_contract(req, head_sha)
    panel_id = new_id("pan")
    advisors = req.decision.advisors

    def record(spec: AdvisorSpec, res: AdvisorResult, status: str) -> None:
        ledger.record_consult(
            advice_id=res.advice_id,
            panel_id=panel_id,
            caller=req.identity.caller,
            caller_model=req.identity.caller_model,
            session_id=req.identity.session_id,
            cwd=req.identity.cwd,
            route=req.decision.route_name,
            matched_by=req.decision.matched_by,
            panel_size=len(advisors),
            panel_status=status,
            advisor=spec.advisor_id,
            runner=spec.runner,
            advisor_model=spec.model,
            advisor_effort=spec.effort,
            no_tools=req.no_tools_for(spec),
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
        if on_result:
            on_result(res)

    with _stop_on_signal():
        start = time.monotonic()
        collected: list[tuple[int, AdvisorSpec, AdvisorResult]] = []
        with closing(_run_advisors(req, contracts, bundle, on_wait)) as results:
            for idx, spec, res in results:
                collected.append((idx, spec, res))
                if on_result and len(collected) < len(advisors):
                    record(spec, res, "")

        ordered = collected if on_result else sorted(collected, key=lambda item: item[0])
        pairs = [(spec, res) for _, spec, res in ordered]
        panel = format_panel_output(pairs, int((time.monotonic() - start) * 1000), panel_id)
        unrecorded = pairs[-1:] if on_result else pairs
        for spec, res in unrecorded:
            record(spec, res, panel.status)
        return replace(panel, stop_signal=int(_stop_signal or 0))
