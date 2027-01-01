"""Per-CLI advisor adapters for read-only invocation, auth, and env caller detection."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any

from .bundle import CallerIdentity
from .config import AdvisorSpec

_AGY_SIGNED_OUT_RE = re.compile(r"please (?:sign|log) in|not (?:signed|logged) in", re.IGNORECASE)

# Per-runner effort ceilings verified against installed CLIs:
# claude 2.1.358 and codex-cli 0.180.0 accept low, medium, high, xhigh, and max.
# agy models top out at xhigh (gemini-4-neon) or high (gemini-4-carbon); clamping max -> xhigh
# keeps neon at its highest tier on panel-wide --effort max while doctor still catches missing tiers.
_RUNNER_EFFORT_CLAMP = {
    ("agy", "max"): "xhigh",
    ("grok", "xhigh"): "high",
    ("grok", "max"): "high",
}

_GROK_LOCAL_TOOLS = (
    "run_terminal_cmd,read_file,search_replace,write,list_dir,grep,kill_task,"
    "get_task_output,todo_write,monitor,search_tool,use_tool,workflow,enter_plan_mode,"
    "exit_plan_mode,ask_user_question,send_feedback,web_fetch,image_gen,image_edit,"
    "image_to_video,reference_to_video,scheduler_create,scheduler_delete,scheduler_list,Agent"
)


def cli_effort(runner: str, effort: str) -> str:
    return _RUNNER_EFFORT_CLAMP.get((runner, effort), effort)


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


class HarnessAdapter:
    """Single owner for one advisor CLI's read-only invocation, auth check, and env-based caller detection."""

    name: str = ""
    uses_output_file: bool = False
    use_scratch_cwd: bool = False
    use_scratch_cwd_on_no_tools: bool = False
    # Whole prompt in UTF-8 bytes, which track tokens across languages better than characters do.
    # The largest size claude and codex were seen to read to the end.
    max_prompt_bytes: int = 800_000

    def find_bin(self) -> str:
        raise NotImplementedError

    def check_health(self, *, strict: bool) -> tuple[DoctorCheck, bool]:
        raise NotImplementedError

    def check_models(self, advisors: tuple[AdvisorSpec, ...]) -> DoctorCheck | None:
        """Confirm configured models exist, for CLIs that can list them; None means no list to check."""
        return None

    def contract_prefix(self, *, head_sha: str = "", no_tools: bool = False) -> str:
        """Optional runner-specific note prepended to this advisor's contract only."""
        return ""

    def build_command(
        self,
        advisor: AdvisorSpec,
        contract: str,
        bundle: str,
        cwd: str,
        timeout_s: int,
        *,
        no_tools: bool = False,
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

    def detect_caller(self, cwd: str) -> CallerIdentity | None:
        return None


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
        no_tools: bool = False,
        output_file: str | None = None,
    ) -> tuple[list[str], str | None, dict[str, str]]:
        tools_arg = "" if no_tools else "Read,Grep,Glob"
        argv = [
            self.find_bin(),
            "-p",
            "--model", advisor.model,
            "--effort", cli_effort(self.name, advisor.effort),
            "--no-session-persistence",
            "--disable-slash-commands",
            "--tools", tools_arg,
            "--strict-mcp-config",
            "--setting-sources", "",
            "--system-prompt", contract,
        ]
        return argv, bundle, child_env(strip_anthropic_key=True)

    def detect_caller(self, cwd: str) -> CallerIdentity | None:
        if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_SESSION_ID"):
            return CallerIdentity(
                caller="claude",
                session_id=os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip(),
                caller_model=os.environ.get("ANTHROPIC_MODEL", "").strip(),
                cwd=cwd,
            )
        return None


class CodexAdapter(HarnessAdapter):
    name = "codex"
    uses_output_file = True
    use_scratch_cwd_on_no_tools = True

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
        no_tools: bool = False,
        output_file: str | None = None,
    ) -> tuple[list[str], str | None, dict[str, str]]:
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
            "--effort", cli_effort(self.name, advisor.effort),
            "-C", cwd or os.getcwd(),
            "-m", advisor.model,
        ]
        if output_file:
            argv.extend(["-o", output_file])
        argv.append("-")
        return argv, f"{contract}\n\n{bundle}", child_env()

    def detect_caller(self, cwd: str) -> CallerIdentity | None:
        codex_tid = os.environ.get("CODEX_THREAD_ID", "").strip()
        if not codex_tid:
            return None
        return CallerIdentity(caller="codex", session_id=codex_tid, cwd=cwd)


class AgyAdapter(HarnessAdapter):
    name = "agy"
    # agy drops everything past about 191,000 bytes of a message and still exits 0 (agy 1.6.6), and
    # Linux rejects any single argument of 128 KiB or more.
    max_prompt_bytes = 120_000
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

    def check_models(self, advisors: tuple[AdvisorSpec, ...]) -> DoctorCheck | None:
        try:
            proc = subprocess.run([self.find_bin(), "models"], capture_output=True, text=True, timeout=20)
        except Exception as exc:
            return DoctorCheck("agy_models", True, f"could not check: {exc}")
        # Each line is "<id>\t<label>"; ids carry the effort tier ("gemini-4-carbon-high"),
        # and agy also accepts the bare family ("gemini-4-carbon") together with --effort.
        listed = {line.split("\t")[0].strip() for line in proc.stdout.splitlines() if "\t" in line}
        if proc.returncode != 0 or not listed:
            return DoctorCheck("agy_models", True, "could not check: `agy models` listed nothing")
        missing: list[str] = []
        offered: list[str] = []
        for spec in advisors:
            effort = cli_effort(self.name, spec.effort)
            label = f"{spec.model}@{effort}"
            if spec.model in listed or f"{spec.model}-{effort}" in listed:
                offered.append(label)
                continue
            # A bare family match used to accept any effort. Require the effort tier when
            # `agy models` lists effort-suffixed ids for this family.
            family_listed = any(item == spec.model or item.startswith(spec.model + "-") for item in listed)
            missing.append(label if family_listed else spec.model)
        if missing:
            return DoctorCheck(
                "agy_models", False, f"not offered by agy: {', '.join(sorted(set(missing)))}",
                fix="Pick a model and effort from `agy models` and update config.toml.",
            )
        return DoctorCheck("agy_models", True, f"agy offers {', '.join(sorted(set(offered)))}")

    def contract_prefix(self, *, head_sha: str = "", no_tools: bool = False) -> str:
        if no_tools:
            return ""
        return (
            f"Git HEAD at review start: {head_sha or 'unavailable'}. "
            "Commands are disabled. Do not open .git. "
            "Read working tree files and report any missing diff or history under NOT_CHECKED.\n"
        )

    def build_command(
        self,
        advisor: AdvisorSpec,
        contract: str,
        bundle: str,
        cwd: str,
        timeout_s: int,
        *,
        no_tools: bool = False,
        output_file: str | None = None,
    ) -> tuple[list[str], str | None, dict[str, str]]:
        # agy rules are `<category>(<path prefix>)`; bare tool names silently match nothing.
        denied = ["command(*)", "write_file(/)"]
        if no_tools:
            denied.append("read_file(/)")
        argv = [
            self.find_bin(),
            "--disable-slash-commands",
            "--sandbox",
            "--settings", json.dumps({"permissions": {"deny": denied}}),
            "--model", advisor.model,
            "--effort", cli_effort(self.name, advisor.effort),
            "--print-timeout", f"{max(5, timeout_s)}s",
            "-p", f"{contract}\n\n{bundle}",
        ]
        return argv, None, child_env()

    def detect_caller(self, cwd: str) -> CallerIdentity | None:
        agy_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if not agy_cid:
            return None
        return CallerIdentity(caller="agy", session_id=agy_cid, cwd=cwd)


class GrokAdapter(HarnessAdapter):
    name = "grok"
    use_scratch_cwd = True

    def find_bin(self) -> str:
        return shutil.which("grok", path=child_env()["PATH"]) or "/opt/homebrew/bin/grok"

    def _env(self, cwd: str) -> dict[str, str]:
        env = child_env()
        home = Path(env.get("GROK_HOME") or Path.home() / ".grok").expanduser()
        auth = Path(env.get("GROK_AUTH_PATH") or home / "auth.json").expanduser().resolve()
        for key in ("XAI_API_KEY", "GROK_CODE_XAI_API_KEY", "GROK_AUTH", "GROK_DEPLOYMENT_KEY",
                    "GROK_ALPHA_TEST_KEY", "GROK_CONFIG", "GROK_CONFIG_PATH"):
            env.pop(key, None)
        for vendor in ("CLAUDE", "CURSOR"):
            for feature in ("SKILLS", "RULES", "AGENTS", "MCPS", "HOOKS"):
                env[f"GROK_{vendor}_{feature}_ENABLED"] = "0"
        env.update(
            GROK_HOME=cwd, GROK_AUTH_PATH=str(auth), GROK_MEMORY="0", GROK_SUBAGENTS="0",
            GROK_MANAGED_MCPS_ENABLED="0", GROK_MANAGED_MCP_GATEWAY_TOOLS_ENABLED="0", NO_COLOR="1",
        )
        return env

    def _models(self) -> str:
        with tempfile.TemporaryDirectory(prefix="summon_grok_") as cwd:
            proc = subprocess.run(
                [self.find_bin(), "models"], cwd=cwd, env=self._env(cwd),
                capture_output=True, text=True, timeout=10, check=True,
            )
        return proc.stdout

    def check_health(self, *, strict: bool) -> tuple[DoctorCheck, bool]:
        if not os.path.isfile(self.find_bin()):
            return self._missing_bin_check("grok_bin", "Grok CLI", strict=strict)
        try:
            ready = "logged in with grok.com" in self._models().lower()
        except (OSError, subprocess.SubprocessError):
            ready = False
        detail = "logged in with grok.com" if ready else "could not verify grok.com login"
        return DoctorCheck("grok_auth", ready, detail, fix="" if ready else "Run `grok login`."), ready

    def check_models(self, advisors: tuple[AdvisorSpec, ...]) -> DoctorCheck:
        try:
            models = set(re.findall(r"^\s+[-*]\s+(\S+)", self._models(), re.MULTILINE))
        except (OSError, subprocess.SubprocessError):
            models = set()
        missing = sorted({spec.model for spec in advisors} - models)
        detail = f"models unavailable: {', '.join(missing)}" if missing else "configured models available"
        return DoctorCheck("grok_models", not missing, detail, fix="Check `grok models`." if missing else "")

    def build_command(
        self,
        advisor: AdvisorSpec,
        contract: str,
        bundle: str,
        cwd: str,
        timeout_s: int,
        *,
        no_tools: bool = False,
        output_file: str | None = None,
    ) -> tuple[list[str], str | None, dict[str, str]]:
        denied = _GROK_LOCAL_TOOLS + (",x_search" if no_tools else "")
        argv = [
            self.find_bin(), "--no-subagents", "--no-memory", "--permission-mode", "plan",
            "--model", advisor.model, "--reasoning-effort", cli_effort(self.name, advisor.effort),
            "--tools", "x_search", "--disallowed-tools", denied, "--max-turns", "8",
            "--output-format", "plain", "--system-prompt", contract, "-p", "-",
        ]
        return argv, bundle, self._env(cwd)


ADAPTERS: dict[str, HarnessAdapter] = {
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    "agy": AgyAdapter(),
    "grok": GrokAdapter(),
}
RUNNER_ORDER = ("claude", "codex", "agy", "grok")


def get_adapter(name: str) -> HarnessAdapter:
    adapter = ADAPTERS.get(name)
    if adapter is None:
        raise ValueError(f"unsupported runner: {name}")
    return adapter


def detect_caller_from_env(cwd_override: str = "") -> CallerIdentity:
    cwd = os.path.abspath(os.path.expanduser(cwd_override)) if cwd_override else os.getcwd()
    for name in ("agy", "codex", "claude"):
        detected = ADAPTERS[name].detect_caller(cwd)
        if detected is not None:
            return detected
    return CallerIdentity(caller="human", cwd=cwd)
