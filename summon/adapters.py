"""Per-CLI harness adapters (`claude`, `codex`, `agy`) for command construction, auth, hooks, and transcripts."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from .bundle import (
    CallerIdentity,
    TurnFacts,
    extract_tool_args,
    parse_catchup_markdown,
    record_tool_step,
)
from .config import AdvisorSpec


# Advisors are read-only; there is no write mode to select.
VALID_ACCESS_MODES = frozenset({"no_tools", "readonly"})


@dataclass(frozen=True)
class DoctorCheck:
    check: str
    ok: bool
    detail: str
    fix: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"check": self.check, "ok": self.ok, "detail": self.detail, "fix": self.fix}


def child_env(*, strip_anthropic_key: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    env["ADVISE_DEPTH"] = "1"
    std_paths = ["/opt/homebrew/bin", str(Path.home() / ".local" / "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    merged = env["PATH"].split(":") if env.get("PATH") else []
    for p in std_paths:
        if p not in merged:
            merged.append(p)
    env["PATH"] = ":".join(merged)
    if strip_anthropic_key:
        env.pop("ANTHROPIC_API_KEY", None)
        env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] = "1"
    return env


def _ancestor_pids(max_hops: int = 12) -> list[int]:
    pids: list[int] = []
    cur = os.getppid()
    for _ in range(max_hops):
        if cur <= 1:
            break
        pids.append(cur)
        try:
            out = subprocess.check_output(
                ["ps", "-o", "ppid=", "-p", str(cur)],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).strip()
            cur = int(out)
        except (OSError, subprocess.SubprocessError, ValueError):
            break
    return pids


def _fallback_turn_key(session_id: str, payload: dict[str, Any]) -> str:
    last_msg = str(payload.get("last_assistant_message") or "")
    return hashlib.sha256(f"{session_id}:{len(last_msg)}:{last_msg[:120]}".encode("utf-8")).hexdigest()[:12]


class HarnessAdapter:
    """Single owner for one coding-agent CLI's invocation, auth, hook, and transcript rules."""

    name: str = ""
    uses_output_file: bool = False
    use_scratch_cwd_on_no_tools: bool = False

    def find_bin(self) -> str:
        raise NotImplementedError

    def check_health(self, *, strict: bool) -> tuple[DoctorCheck, bool]:
        raise NotImplementedError

    def check_models(self, models: set[str]) -> DoctorCheck | None:
        """Confirm configured model names exist, for CLIs that can list them; None means no list to check."""
        return None

    def build_command(
        self,
        advisor: AdvisorSpec,
        contract: str,
        bundle: str,
        cwd: str,
        timeout_s: int,
        *,
        access: str = "readonly",
        output_file: str | None = None,
    ) -> tuple[list[str], str | None, dict[str, str]]:
        raise NotImplementedError

    def _missing_bin_check(self, check_name: str, label: str, *, strict: bool) -> tuple[DoctorCheck, bool]:
        return (
            DoctorCheck(
                check_name,
                not strict,
                f"{self.name} not found" + ("" if strict else " (optional under built-in defaults)"),
                fix=f"Install {label} on PATH, or remove runner='{self.name}' advisors from config.toml." if strict else "",
            ),
            False,
        )

    def detect_caller(self, cwd: str, claude_sessions_dir: Path | None = None) -> CallerIdentity | None:
        return None

    def parse_hook_payload(self, payload: dict[str, Any], cwd: str) -> CallerIdentity:
        raise NotImplementedError

    def should_skip_hook(self, payload: dict[str, Any], identity: CallerIdentity) -> bool:
        return bool(payload.get("agent_id"))

    def format_hook_allow(self) -> str:
        return ""

    def parse_transcript_records(self, records: list[dict[str, Any]]) -> TurnFacts:
        return TurnFacts()


class ClaudeAdapter(HarnessAdapter):
    name = "claude"

    def find_bin(self) -> str:
        return shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")

    def check_health(self, *, strict: bool) -> tuple[DoctorCheck, bool]:
        bin_path = self.find_bin()
        if not os.path.isfile(bin_path):
            return self._missing_bin_check("claude_bin", "Claude Code CLI", strict=strict)
        env_clean = dict(os.environ)
        env_clean.pop("ANTHROPIC_API_KEY", None)
        try:
            proc = subprocess.run([bin_path, "auth", "status"], capture_output=True, text=True, env=env_clean, timeout=8)
            auth = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
            method = str(auth.get("authMethod") or "")
            logged_in = bool(auth.get("loggedIn"))
            sub = str(auth.get("subscriptionType") or auth.get("planTier") or "")
            is_sub = logged_in and method != "api_key"
            note = " (ambient ANTHROPIC_API_KEY stripped + nested /advisor disabled)" if "ANTHROPIC_API_KEY" in os.environ else ""
            return (
                DoctorCheck(
                    "claude_auth",
                    is_sub,
                    f"loggedIn={logged_in}, authMethod={method}, plan={sub}{note}",
                    fix="Run `claude auth login` to authenticate with a Claude subscription." if not is_sub else "",
                ),
                is_sub,
            )
        except Exception as exc:
            return DoctorCheck("claude_auth", False, f"failed to inspect claude auth: {exc}", fix="Run `claude auth status`."), False

    def build_command(
        self,
        advisor: AdvisorSpec,
        contract: str,
        bundle: str,
        cwd: str,
        timeout_s: int,
        *,
        access: str = "readonly",
        output_file: str | None = None,
    ) -> tuple[list[str], str | None, dict[str, str]]:
        if access not in VALID_ACCESS_MODES:
            raise ValueError(f"unsupported access mode: {access!r}")
        argv = [
            self.find_bin(),
            "-p",
            "--model", advisor.model,
            "--effort", advisor.effort,
            "--no-session-persistence",
            "--disable-slash-commands",
        ]
        tools_arg = "" if access == "no_tools" else "Read,Grep,Glob"
        argv.extend(["--tools", tools_arg, "--strict-mcp-config", "--setting-sources", ""])
        argv.extend(["--system-prompt", contract, bundle])
        return argv, None, child_env(strip_anthropic_key=True)

    def detect_caller(self, cwd: str, claude_sessions_dir: Path | None = None) -> CallerIdentity | None:
        sessions_dir = claude_sessions_dir or (Path.home() / ".claude" / "sessions")
        if sessions_dir.is_dir():
            for pid in _ancestor_pids():
                meta_file = sessions_dir / f"{pid}.json"
                if not meta_file.is_file():
                    continue
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    sid = str(meta.get("sessionId") or "").strip()
                    if sid:
                        return CallerIdentity(caller="claude", session_id=sid, cwd=cwd)
                except (OSError, ValueError):
                    pass
        if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_SESSION_ID"):
            return CallerIdentity(caller="claude", session_id=os.environ.get("CLAUDE_CODE_SESSION_ID", ""), cwd=cwd)
        return None

    def parse_hook_payload(self, payload: dict[str, Any], cwd: str) -> CallerIdentity:
        sid = str(payload.get("session_id") or "").strip()
        turn_key = str(payload.get("prompt_id") or "").strip() or _fallback_turn_key(sid, payload)
        return CallerIdentity(
            caller="claude",
            session_id=sid,
            caller_model=str(payload.get("model") or "").strip(),
            turn_key=turn_key,
            transcript_path=str(payload.get("transcript_path") or "").strip(),
            cwd=cwd,
        )

    def parse_transcript_records(self, records: list[dict[str, Any]]) -> TurnFacts:
        facts = TurnFacts()
        for rec in records:
            message = rec.get("message")
            msg = message if isinstance(message, dict) else rec
            role = str(msg.get("role") or rec.get("type") or "")
            content = msg.get("content")
            if role == "user" and not rec.get("isMeta"):
                _ingest_claude_user(facts, content)
            elif role == "assistant" and isinstance(content, list):
                _ingest_claude_assistant(facts, content)
        return facts


def _ingest_claude_user(facts: TurnFacts, content: Any) -> None:
    if isinstance(content, str) and content.strip():
        facts.user_requests.append(content.strip()[:2500])
        facts.reset_turn()
        return
    if not isinstance(content, list):
        return
    has_tool_result = any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content)
    texts = [str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
    joined = "\n".join(t for t in texts if t.strip()).strip()
    if joined and not has_tool_result:
        facts.user_requests.append(joined[:2500])
        facts.reset_turn()
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
            record_tool_step(facts, "tool_result", {}, str(block.get("content") or ""), failed=True)


def _ingest_claude_assistant(facts: TurnFacts, content: list[Any]) -> None:
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and block.get("text"):
            facts.last_assistant_message = str(block["text"]).strip()[:3000]
        elif block.get("type") == "tool_use":
            tname = str(block.get("name") or "tool")
            inp = block.get("input") if isinstance(block.get("input"), dict) else {}
            record_tool_step(facts, tname, inp, json.dumps(inp), failed=False)


class CodexAdapter(HarnessAdapter):
    name = "codex"
    uses_output_file = True

    def find_bin(self) -> str:
        return shutil.which("codex") or "/opt/homebrew/bin/codex"

    def check_health(self, *, strict: bool) -> tuple[DoctorCheck, bool]:
        bin_path = self.find_bin()
        if not os.path.isfile(bin_path):
            return self._missing_bin_check("codex_bin", "Codex CLI", strict=strict)
        try:
            proc = subprocess.run([bin_path, "login", "status"], capture_output=True, text=True, timeout=8)
            out = (proc.stdout + " " + proc.stderr).strip()
            is_chatgpt = proc.returncode == 0 and "ChatGPT" in out
            return (
                DoctorCheck(
                    "codex_auth",
                    is_chatgpt,
                    out,
                    fix="Run `codex login` with a ChatGPT account." if not is_chatgpt else "",
                ),
                is_chatgpt,
            )
        except Exception as exc:
            return DoctorCheck("codex_auth", False, f"failed to inspect codex login: {exc}", fix="Run `codex login status`."), False

    def build_command(
        self,
        advisor: AdvisorSpec,
        contract: str,
        bundle: str,
        cwd: str,
        timeout_s: int,
        *,
        access: str = "readonly",
        output_file: str | None = None,
    ) -> tuple[list[str], str | None, dict[str, str]]:
        if access not in VALID_ACCESS_MODES:
            raise ValueError(f"unsupported access mode: {access!r}")
        codex_effort = advisor.effort if advisor.effort in ("low", "medium", "high", "xhigh") else "high"
        argv = [
            self.find_bin(),
            "exec",
            "-s", "read-only",
            "--ephemeral",
            "--skip-git-repo-check",
            # `-s read-only` alone is not enough: MCP servers, plugins, and account connectors (mail,
            # drive, browser) act outside the sandbox, and an execpolicy `allow` rule runs its command
            # unsandboxed. Ignoring the user config also stops hooks from running once per review.
            "--ignore-user-config",
            "--ignore-rules",
            "--disable", "plugins",
            "--disable", "apps",
            "-c", 'approval_policy="never"',
            "--effort", codex_effort,
            "-C", cwd or os.getcwd(),
            "-m", advisor.model,
        ]
        if output_file:
            argv.extend(["-o", output_file])
        argv.append("-")
        return argv, f"{contract}\n\n{bundle}", child_env()

    def detect_caller(self, cwd: str, claude_sessions_dir: Path | None = None) -> CallerIdentity | None:
        codex_tid = os.environ.get("CODEX_THREAD_ID", "").strip()
        if not codex_tid:
            return None
        return CallerIdentity(caller="codex", session_id=codex_tid, cwd=cwd)

    def parse_hook_payload(self, payload: dict[str, Any], cwd: str) -> CallerIdentity:
        sid = str(payload.get("session_id") or "").strip()
        turn_key = str(payload.get("turn_id") or "").strip() or _fallback_turn_key(sid, payload)
        return CallerIdentity(
            caller="codex",
            session_id=sid,
            caller_model=str(payload.get("model") or "").strip(),
            turn_key=turn_key,
            transcript_path=str(payload.get("transcript_path") or "").strip(),
            cwd=cwd,
        )

    def should_skip_hook(self, payload: dict[str, Any], identity: CallerIdentity) -> bool:
        if payload.get("agent_id"):
            return True
        env_tid = os.environ.get("CODEX_THREAD_ID", "").strip()
        return bool(env_tid and identity.session_id and env_tid != identity.session_id)


_AGY_SIGNED_OUT_RE = re.compile(r"please (?:sign|log) in|not (?:signed|logged) in", re.IGNORECASE)


def _agy_quota_summary(usage_json: str) -> str:
    """Remaining quota per model group from `agy usage --output-format json`, or "" when the shape is unknown."""
    try:
        groups = json.loads(usage_json)["command"]["data"]["groups"]
        return "; ".join(
            f"{group['name']}: "
            + ", ".join(f"{b['window']} {b['remaining_fraction']:.0%} left" for b in group["buckets"])
            for group in groups
        )
    except (ValueError, KeyError, TypeError):
        return ""


class AgyAdapter(HarnessAdapter):
    name = "agy"
    use_scratch_cwd_on_no_tools = True

    def find_bin(self) -> str:
        return shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")

    def check_health(self, *, strict: bool) -> tuple[DoctorCheck, bool]:
        bin_path = self.find_bin()
        if not os.path.isfile(bin_path):
            return self._missing_bin_check("agy_bin", "Antigravity CLI (`agy`)", strict=strict)
        try:
            # `agy usage` needs a live sign-in and spends no tokens.
            proc = subprocess.run(
                [bin_path, "usage", "--output-format", "json"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
            )
        except Exception as exc:
            return DoctorCheck("agy_auth", False, f"failed to inspect agy sign-in: {exc}", fix="Run `agy usage`."), False
        if proc.returncode != 0:
            detail = (proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}")[:300]
            if not _AGY_SIGNED_OUT_RE.search(detail):
                # A signed-in account without a quota summary, a rate limit, or a server error also exits 1.
                return DoctorCheck("agy_auth", True, f"could not check: {detail}"), True
            # agy prints the same text when a token refresh fails briefly, so try again before signing in.
            return DoctorCheck("agy_auth", False, detail, fix="Run `summon doctor` again; if this repeats, run `agy login`."), False
        quota = _agy_quota_summary(proc.stdout)
        # Exit 0 with an unknown shape means the output format changed, not that the user signed out.
        return DoctorCheck("agy_auth", True, f"signed in; {quota}" if quota else "could not check: `agy usage` output not recognized"), True

    def check_models(self, models: set[str]) -> DoctorCheck | None:
        try:
            proc = subprocess.run([self.find_bin(), "models"], capture_output=True, text=True, timeout=20)
        except Exception as exc:
            return DoctorCheck("agy_models", True, f"could not check: {exc}")
        # Each line is "<id>\t<label>"; ids carry the effort tier ("gemini-4-carbon-high"),
        # and agy also accepts the bare family ("gemini-4-carbon") together with --effort.
        listed = {line.split("\t")[0].strip() for line in proc.stdout.splitlines() if "\t" in line}
        if proc.returncode != 0 or not listed:
            return DoctorCheck("agy_models", True, "could not check: `agy models` listed nothing")
        unknown = sorted(m for m in models if not any(i == m or i.startswith(m + "-") for i in listed))
        if unknown:
            return DoctorCheck(
                "agy_models", False, f"not offered by agy: {', '.join(unknown)}",
                fix="Pick a model from `agy models` and update config.toml.",
            )
        return DoctorCheck("agy_models", True, f"agy offers {', '.join(sorted(models))}")

    def build_command(
        self,
        advisor: AdvisorSpec,
        contract: str,
        bundle: str,
        cwd: str,
        timeout_s: int,
        *,
        access: str = "readonly",
        output_file: str | None = None,
    ) -> tuple[list[str], str | None, dict[str, str]]:
        if access not in VALID_ACCESS_MODES:
            raise ValueError(f"unsupported access mode: {access!r}")
        argv = [self.find_bin(), "--disable-slash-commands"]
        # agy rules are `<category>(<path prefix>)`; bare tool names silently match nothing.
        denied = ["command(*)", "write_file(/)"]
        if access == "no_tools":
            denied.append("read_file(/)")
        argv.extend(["--sandbox", "--settings", json.dumps({"permissions": {"deny": denied}})])
        argv.extend([
            "--model", advisor.model,
            "--effort", advisor.effort,
            "--print-timeout", f"{max(5, timeout_s)}s",
            "-p", f"{contract}\n\n{bundle}",
        ])
        return argv, None, child_env()

    def detect_caller(self, cwd: str, claude_sessions_dir: Path | None = None) -> CallerIdentity | None:
        agy_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if not agy_cid:
            return None
        app_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip() or str(
            Path.home() / ".gemini" / "antigravity-cli"
        )
        tp = Path(app_dir) / "brain" / agy_cid / ".system_generated" / "logs" / "transcript.jsonl"
        return CallerIdentity(
            caller="agy",
            session_id=agy_cid,
            transcript_path=str(tp) if tp.is_file() else "",
            cwd=cwd,
        )

    def parse_hook_payload(self, payload: dict[str, Any], cwd: str) -> CallerIdentity:
        sid = str(payload.get("conversationId") or "").strip()
        last_input = str(payload.get("lastUserInput") or "")
        turn_hash = hashlib.sha256(last_input.encode("utf-8")).hexdigest()[:12] if last_input else "turn0"
        return CallerIdentity(
            caller="agy",
            session_id=sid,
            caller_model=str(payload.get("modelName") or "").strip(),
            turn_key=f"agy-{turn_hash}",
            transcript_path=str(payload.get("transcriptPath") or "").strip(),
            cwd=cwd,
        )

    def should_skip_hook(self, payload: dict[str, Any], identity: CallerIdentity) -> bool:
        if payload.get("agent_id"):
            return True
        term_reason = payload.get("terminationReason")
        return term_reason is not None and term_reason != "NO_TOOL_CALL"

    def format_hook_allow(self) -> str:
        return json.dumps({"decision": "allow"})

    def parse_transcript_records(self, records: list[dict[str, Any]]) -> TurnFacts:
        facts = TurnFacts()
        for rec in records:
            rtype = str(rec.get("type") or "")
            if rtype == "USER_INPUT":
                content = str(rec.get("content") or "").strip()
                if content:
                    facts.user_requests.append(content[:2500])
                    facts.reset_turn()
            elif rtype == "PLANNER_RESPONSE":
                if rec.get("model"):
                    facts.caller_model = str(rec["model"])
                content = str(rec.get("content") or "").strip()
                if content:
                    facts.last_assistant_message = content[:3000]
            elif rtype == "GENERIC":
                err = str(rec.get("error") or "").strip()
                src = str(rec.get("source") or "tool")
                content = str(rec.get("content") or "")
                record_tool_step(facts, src, extract_tool_args(content), err or content, failed=bool(err))
        return facts


ADAPTERS: dict[str, HarnessAdapter] = {
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    "agy": AgyAdapter(),
}
RUNNER_ORDER = ("claude", "codex", "agy")


def get_adapter(name: str) -> HarnessAdapter:
    adapter = ADAPTERS.get(name)
    if adapter is None:
        raise ValueError(f"unsupported runner: {name}")
    return adapter


def detect_caller_from_env(cwd_override: str = "", claude_sessions_dir: Path | None = None) -> CallerIdentity:
    cwd = os.path.abspath(os.path.expanduser(cwd_override)) if cwd_override else os.getcwd()
    for name in ("agy", "codex", "claude"):
        detected = ADAPTERS[name].detect_caller(cwd, claude_sessions_dir=claude_sessions_dir)
        if detected is not None:
            return detected
    return CallerIdentity(caller="human", cwd=cwd)


def detect_caller_from_hook(payload: dict[str, Any], harness_override: str = "") -> CallerIdentity:
    cwd = str(payload.get("cwd") or os.getcwd())
    if harness_override:
        harness = harness_override.strip().lower()
    elif "conversationId" in payload:
        harness = "agy"
    elif "turn_id" in payload:
        harness = "codex"
    else:
        harness = "claude"
    return get_adapter(harness).parse_hook_payload(payload, cwd)


def parse_transcript_jsonl(transcript_path: str) -> TurnFacts:
    """Read tail of a JSONL transcript and dispatch to the matching adapter parser."""
    path = Path(transcript_path)
    if not transcript_path or not path.is_file():
        return TurnFacts()
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
    except OSError:
        return TurnFacts()

    records: list[dict[str, Any]] = []
    for line in raw_lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)

    if any(rec.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC") for rec in records):
        return ADAPTERS["agy"].parse_transcript_records(records)
    return ADAPTERS["claude"].parse_transcript_records(records)


def collect_turn_facts(
    identity: CallerIdentity,
    last_assistant_override: str = "",
    last_user_override: str = "",
    catchup_bin: str | None = None,
) -> TurnFacts:
    facts = TurnFacts()
    cbin = catchup_bin or shutil.which("catchup") or "/opt/homebrew/bin/catchup"
    if identity.session_id and identity.caller in ADAPTERS and os.path.isfile(cbin):
        try:
            proc = subprocess.run(
                [cbin, identity.caller, "--id", identity.session_id, "--show", "tools", "--last", "8"],
                capture_output=True, text=True, timeout=8,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                facts = parse_catchup_markdown(proc.stdout)
        except (OSError, subprocess.SubprocessError):
            pass

    if not facts.user_requests and not facts.tools_used and identity.transcript_path:
        facts = parse_transcript_jsonl(identity.transcript_path)

    if last_user_override.strip():
        if not facts.user_requests or facts.user_requests[-1] != last_user_override.strip():
            facts.user_requests.append(last_user_override.strip()[:2500])
    if last_assistant_override.strip():
        facts.last_assistant_message = last_assistant_override.strip()[:3000]
    if identity.caller_model and not facts.caller_model:
        facts.caller_model = identity.caller_model
    return facts
