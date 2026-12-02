"""Sandboxed advisor subprocess execution, parallel panel synthesis, budget checks, and event logging."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any

from .config import AdvisorSpec, Config, state_dir

_VERDICT_RE = re.compile(
    r"^\s*(?:\*\*)?VERDICT(?:\*\*)?\s*[:：]\s*(PROCEED|ADJUST|RETHINK)\b",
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
    mode: str  # "headless" | "deep"


@dataclass(frozen=True)
class PanelResult:
    verdict: str | None
    agreement: str  # "SINGLE" | "UNANIMOUS" | "SPLIT" | "PARTIAL" | "ERROR"
    formatted_output: str
    results: tuple[AdvisorResult, ...]
    duration_ms: int


@dataclass(frozen=True)
class BudgetStatus:
    calls_1h: int
    max_1h: int
    over_1h: bool
    calls_5h: dict[str, int]
    exhausted_advisors: frozenset[str]


def new_advice_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"adv_{ts}_{secrets.token_hex(3)}"


def new_proposal_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"prop_{ts}_{secrets.token_hex(3)}"


def parse_verdict(text: str, default_when_nonempty: str | None = "ADJUST") -> str | None:
    if not text or not text.strip():
        return None
    m = _VERDICT_RE.search(text)
    if m:
        return m.group(1).upper()
    return default_when_nonempty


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


def _run_bounded_process(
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


def _child_env(strip_anthropic_key: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    env["ADVISE_DEPTH"] = "1"
    std_paths = ["/opt/homebrew/bin", str(Path.home() / ".local" / "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    cur_path = env.get("PATH", "")
    merged = cur_path.split(":") if cur_path else []
    for p in std_paths:
        if p not in merged:
            merged.append(p)
    env["PATH"] = ":".join(merged)
    if strip_anthropic_key:
        env.pop("ANTHROPIC_API_KEY", None)
        # Prevent nested internal Claude /advisor calls from multiplying quota usage.
        env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] = "1"
    return env


def build_headless_command(
    advisor: AdvisorSpec,
    contract: str,
    bundle: str,
    cwd: str,
    timeout_s: int,
    codex_out_file: str | None = None,
    no_tools: bool = False,
) -> tuple[list[str], str | None, dict[str, str]]:
    """Return (argv, stdin_text, env) for the configured advisor runner."""
    if advisor.runner == "claude":
        bin_path = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
        tools_arg = "" if no_tools else "Read,Grep,Glob"
        argv = [
            bin_path,
            "-p",
            "--model",
            advisor.model,
            "--effort",
            advisor.effort,
            "--tools",
            tools_arg,
            "--strict-mcp-config",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--setting-sources",
            "",
            "--system-prompt",
            contract,
            bundle,
        ]
        return argv, None, _child_env(strip_anthropic_key=True)

    if advisor.runner == "codex":
        bin_path = shutil.which("codex") or "/opt/homebrew/bin/codex"
        codex_effort = advisor.effort if advisor.effort in ("low", "medium", "high", "xhigh") else "high"
        argv = [
            bin_path,
            "exec",
            "-s",
            "read-only",
            "--ephemeral",
            "--skip-git-repo-check",
            "-c",
            f'model_reasoning_effort="{codex_effort}"',
            "-C",
            cwd or os.getcwd(),
            "-m",
            advisor.model,
        ]
        if codex_out_file:
            argv.extend(["-o", codex_out_file])
        argv.append("-")
        return argv, f"{contract}\n\n{bundle}", _child_env()

    if advisor.runner == "agy":
        bin_path = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
        denied = ["write_file", "edit_file", "run_command"]
        if no_tools:
            denied.extend(["read_file", "view_file", "grep_search", "find_by_name", "list_dir"])
        deny_settings = json.dumps({"permissions": {"deny": denied}})
        argv = [
            bin_path,
            "--sandbox",
            "--disable-slash-commands",
            "--settings",
            deny_settings,
            "--model",
            advisor.model,
            "--effort",
            advisor.effort,
            "--print-timeout",
            f"{max(5, timeout_s)}s",
            "-p",
            f"{contract}\n\n{bundle}",
        ]
        return argv, None, _child_env()

    raise ValueError(f"unsupported runner: {advisor.runner}")


def run_headless_advisor(
    advisor: AdvisorSpec,
    contract: str,
    bundle: str,
    cwd: str,
    timeout_s: int,
    advice_id: str | None = None,
    strict_verdict: bool = False,
    no_tools: bool = False,
) -> AdvisorResult:
    aid = advice_id or new_advice_id()
    t0 = time.monotonic()
    tmp_out: str | None = None
    scratch_cwd: str | None = None
    if advisor.runner == "codex":
        fd, tmp_out = tempfile.mkstemp(prefix=f"{aid}_codex_", suffix=".txt")
        os.close(fd)
    elif advisor.runner == "agy" and no_tools:
        # Avoid indexing large workspaces (e.g. ~/Vault) when running single-pass --no-tools mode.
        scratch_cwd = tempfile.mkdtemp(prefix=f"{aid}_agy_empty_")

    exec_cwd = scratch_cwd or cwd
    try:
        argv, stdin_text, env = build_headless_command(
            advisor,
            contract,
            bundle,
            exec_cwd,
            timeout_s,
            codex_out_file=tmp_out,
            no_tools=no_tools,
        )
        stdout, stderr, code, timed_out = _run_bounded_process(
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
                mode="headless",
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
                mode="headless",
            )

        default_v = None if strict_verdict else "ADJUST"
        verdict = parse_verdict(output_text, default_when_nonempty=default_v)
        return AdvisorResult(
            advice_id=aid,
            advisor_id=advisor.advisor_id,
            status="ok",
            verdict=verdict,
            raw_output=output_text,
            error_message="",
            duration_ms=elapsed_ms,
            exit_code=0,
            mode="headless",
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
            mode="headless",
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
) -> PanelResult:
    if len(pairs) == 1:
        _, single = pairs[0]
        return PanelResult(
            verdict=single.verdict,
            agreement="SINGLE" if single.status == "ok" else "ERROR",
            formatted_output=single.raw_output,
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
        verdict=worst_verdict,
        agreement=agreement,
        formatted_output="\n".join(lines),
        results=tuple(r for _, r in pairs),
        duration_ms=elapsed_ms,
    )


def run_advisor_panel(
    advisors: tuple[AdvisorSpec, ...],
    contract: str,
    bundle: str,
    cwd: str,
    timeout_override: int = 0,
    no_tools: bool = False,
) -> PanelResult:
    t0 = time.monotonic()
    if len(advisors) == 1:
        spec = advisors[0]
        t_sec = timeout_override if timeout_override > 0 else spec.timeout_seconds
        res = run_headless_advisor(spec, contract, bundle, cwd=cwd, timeout_s=t_sec, no_tools=no_tools)
        return synthesize_panel_output([(spec, res)], int((time.monotonic() - t0) * 1000))

    def _call_one(spec: AdvisorSpec) -> tuple[AdvisorSpec, AdvisorResult]:
        t_sec = timeout_override if timeout_override > 0 else spec.timeout_seconds
        res = run_headless_advisor(spec, contract, bundle, cwd=cwd, timeout_s=t_sec, no_tools=no_tools)
        return spec, res

    with ThreadPoolExecutor(max_workers=len(advisors)) as pool:
        pairs = list(pool.map(_call_one, advisors))

    return synthesize_panel_output(pairs, int((time.monotonic() - t0) * 1000))


def run_deep_hc_advisor(
    advisor: AdvisorSpec,
    contract: str,
    bundle: str,
    cwd: str,
    timeout_s: int,
    keep_session: bool = False,
    advice_id: str | None = None,
) -> AdvisorResult:
    """Launch an interactive read-only hc session when inside Herdr; fall back to headless otherwise."""
    aid = advice_id or new_advice_id()
    hc_bin = shutil.which("hc") or str(Path.home() / ".local" / "bin" / "hc")
    if not os.environ.get("HC_TERMINAL_ID") or not os.path.isfile(hc_bin):
        return run_headless_advisor(advisor, contract, bundle, cwd, timeout_s=max(timeout_s, 180), advice_id=aid)

    t0 = time.monotonic()
    work_dir = Path(tempfile.mkdtemp(prefix=f"{aid}_"))
    bundle_file = work_dir / "bundle.md"
    bundle_file.write_text(f"{contract}\n\n{bundle}\n", encoding="utf-8")
    term_name = f"summon-{aid[-6:]}"

    task_prompt = (
        f"Read {bundle_file} and follow its review instructions strictly. "
        "Stay strictly read-only: do not edit, create, or delete any files, and do not start subagents. "
        "Print your structured VERDICT / FINDINGS / NEXT / IGNORE_IF response directly in this terminal."
    )
    if advisor.runner == "claude":
        agent_argv = [
            "env", "-u", "ANTHROPIC_API_KEY", "ADVISE_DEPTH=1", "CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1",
            "claude", "--model", advisor.model, "--effort", advisor.effort, "--tools", "Read,Grep,Glob", task_prompt,
        ]
    elif advisor.runner == "codex":
        agent_argv = ["env", "ADVISE_DEPTH=1", "codex", "--no-daemon", "-s", "read-only", "-m", advisor.model, task_prompt]
    else:
        agent_argv = ["env", "ADVISE_DEPTH=1", "agy", "--sandbox", "--model", advisor.model, "-i", task_prompt]

    run_cmd = [
        hc_bin, "run", "--bg", "--no-notify",
        "--name", term_name,
        "--label", "role=advisor",
        "--cwd", cwd or os.getcwd(),
        *agent_argv,
    ]
    try:
        start = subprocess.run(run_cmd, capture_output=True, text=True, timeout=30)
        if start.returncode != 0:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return AdvisorResult(
                advice_id=aid,
                advisor_id=advisor.advisor_id,
                status="error",
                verdict=None,
                raw_output="",
                error_message=f"hc run failed: {(start.stderr or start.stdout).strip()[:300]}",
                duration_ms=elapsed_ms,
                exit_code=start.returncode,
                mode="deep",
            )

        wait_proc = subprocess.run(
            [hc_bin, "wait", term_name, "--timeout", str(timeout_s), "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s + 15,
        )
        wait_info: dict[str, Any] = {}
        try:
            wait_info = json.loads(wait_proc.stdout)
        except ValueError:
            pass

        if wait_info.get("reason") == "timeout":
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return AdvisorResult(
                advice_id=aid,
                advisor_id=advisor.advisor_id,
                status="timeout",
                verdict=None,
                raw_output="",
                error_message=f"deep hc session {term_name} timed out after {timeout_s}s",
                duration_ms=elapsed_ms,
                exit_code=124,
                mode="deep",
            )

        read_proc = subprocess.run(
            [hc_bin, "read", "--lines", "200", term_name],
            capture_output=True,
            text=True,
            timeout=20,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        out = read_proc.stdout.strip()
        verdict = parse_verdict(out, default_when_nonempty="ADJUST")
        return AdvisorResult(
            advice_id=aid,
            advisor_id=advisor.advisor_id,
            status="ok" if out else "error",
            verdict=verdict,
            raw_output=out,
            error_message="" if out else "empty output from hc session",
            duration_ms=elapsed_ms,
            exit_code=0 if out else 1,
            mode="deep",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return AdvisorResult(
            advice_id=aid,
            advisor_id=advisor.advisor_id,
            status="error",
            verdict=None,
            raw_output="",
            error_message=str(exc),
            duration_ms=elapsed_ms,
            exit_code=1,
            mode="deep",
        )
    finally:
        if not keep_session:
            subprocess.run([hc_bin, "kill", term_name], capture_output=True, timeout=10)
            subprocess.run([hc_bin, "rm", term_name], capture_output=True, timeout=10)
        shutil.rmtree(work_dir, ignore_errors=True)


def append_event(record: dict[str, Any], base_dir: Path | None = None) -> Path:
    sdir = base_dir or state_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    log_path = sdir / "events.jsonl"
    line = json.dumps(record, ensure_ascii=False) + "\n"
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    return log_path


def read_events(limit: int = 50, base_dir: Path | None = None) -> list[dict[str, Any]]:
    log_path = (base_dir or state_dir()) / "events.jsonl"
    if not log_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue
    return rows[-limit:] if limit > 0 else rows


def _parse_utc_epoch(iso_str: str) -> float | None:
    if not iso_str:
        return None
    try:
        s = iso_str.replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def compute_budget_status(
    config: Config,
    base_dir: Path | None = None,
    now_epoch: float | None = None,
) -> BudgetStatus:
    now = now_epoch if now_epoch is not None else time.time()
    rows = read_events(limit=0, base_dir=base_dir)
    calls_1h = 0
    backend_counts_5h: dict[tuple[str, str], int] = {}

    for row in rows:
        if row.get("kind") != "consult" or row.get("status") != "ok":
            continue
        ts = _parse_utc_epoch(str(row.get("at") or ""))
        if ts is None:
            continue
        age = now - ts
        if age < 0 or age > 18000:
            continue
        if age <= 3600:
            calls_1h += 1
        runner = str(row.get("runner") or "")
        model = str(row.get("advisor_model") or "")
        adv_name = str(row.get("advisor") or "")
        if not (runner and model) and adv_name in config.advisors:
            runner = config.advisors[adv_name].runner
            model = config.advisors[adv_name].model
        if runner and model:
            bkey = (runner, model)
            backend_counts_5h[bkey] = backend_counts_5h.get(bkey, 0) + 1

    calls_5h: dict[str, int] = {}
    exhausted: set[str] = set()
    for adv_id, spec in config.advisors.items():
        cnt = backend_counts_5h.get((spec.runner, spec.model), 0)
        calls_5h[adv_id] = cnt
        if cnt >= spec.max_calls_per_5h:
            exhausted.add(adv_id)

    return BudgetStatus(
        calls_1h=calls_1h,
        max_1h=config.budget.max_calls_per_hour,
        over_1h=(calls_1h >= config.budget.max_calls_per_hour),
        calls_5h=calls_5h,
        exhausted_advisors=frozenset(exhausted),
    )


def find_proposal(prop_id: str, base_dir: Path | None = None) -> dict[str, Any] | None:
    needle = prop_id.strip()
    if not needle:
        return None
    matches: list[dict[str, Any]] = []
    for row in read_events(limit=0, base_dir=base_dir):
        if row.get("kind") != "proposal":
            continue
        pid = str(row.get("proposal_id") or "")
        if pid == needle:
            return row
        if pid.startswith(needle):
            matches.append(row)
    return matches[-1] if len(matches) == 1 else None


def find_decision_for_proposal(prop_id: str, base_dir: Path | None = None) -> dict[str, Any] | None:
    for row in reversed(read_events(limit=0, base_dir=base_dir)):
        if row.get("kind") == "decision" and row.get("proposal_id") == prop_id:
            return row
    return None
