"""One immutable Bash payload for projection, approval and execution.

Keep original inputs separate. Scheduler envelopes are transport syntax,
never a replacement for checking the actual program before submission.
"""
from __future__ import annotations

import hashlib
import io
import re
import shlex
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path, PurePosixPath

from core.secrets import is_sensitive_path
from . import bash_semantics, script_probe

CD_FAILFAST_RC = 73
CD_FAILFAST_MARKER = "__HF_REQUIRED_WORKDIR_UNAVAILABLE__"


@dataclass(frozen=True)
class BashPlan:
    source: str  # statement endings normalized, literal data intact
    command: str  # includes the required-cd failure branches
    cd_targets: tuple[str, ...]
    strict: bool = False

    @cached_property
    def sites(self) -> bash_semantics.ScriptSites:
        return bash_semantics.script_sites(self.command)

    @property
    def script(self) -> bash_semantics.ScriptCall | None:
        return self.sites.entry

    @cached_property
    def launch(self) -> str:
        """Instrument actual call sites. Policy still sees the original command."""
        return _at_launch(self.command, self.sites.calls)

    @property
    def launch_digest(self) -> str | None:
        if self.launch == self.command:
            return None
        return hashlib.sha256(self.launch.encode()).hexdigest()


def prepare(command: str | BashPlan) -> BashPlan:
    if isinstance(command, BashPlan):
        return command
    cmd = bash_semantics.shell_source_lf(command)
    spans = list(bash_semantics.required_cd_spans(cmd))
    if not spans:
        return BashPlan(cmd, cmd, ())
    source = cmd.encode("utf-8")
    chunks = []
    cursor = 0
    for index, (start, arg_start, end, _) in enumerate(spans, 1):
        chunks.append(source[cursor:start])
        # Group the entire check so a skipped RHS of && cannot trigger exit.
        chunks.extend((
            b"{ cd -- ", source[arg_start:end],
            f" || {{ echo '{CD_FAILFAST_MARKER}:{index}' >&2; exit {CD_FAILFAST_RC}; }}; }}".encode(),
        ))
        cursor = end
    chunks.append(source[cursor:])
    return BashPlan(cmd, b"".join(chunks).decode("utf-8"), tuple(s[3] for s in spans))


def prepare_job(command: str | BashPlan) -> BashPlan:
    """Enforce the job wrapper's -e policy, including on Bash 3.2.

    Putting a subshell on the left of || would suppress errexit *inside*
    the group. Observe its status as a separate statement instead. When
    the user turned off -e, preserve a nonzero $? for their own handler.
    """
    plan = prepare(command)
    if plan.strict:
        return plan
    ends = sorted(bash_semantics.strict_subshell_ends(plan.command))
    if not ends:
        return plan
    raw = plan.command.encode()
    chunks = []
    start = 0
    for end in ends:
        chunks.append(raw[start:end])
        chunks.append(b'; case "$-:$?" in *:0) ;; *e*:*) exit "$?" ;; *) (exit "$?") ;; esac')
        start = end
    chunks.append(raw[start:])
    return BashPlan(plan.source, b"".join(chunks).decode(), plan.cd_targets, strict=True)


def batch_body(plan: BashPlan) -> str:
    """sbatch rejects CRLF even in quoted data. Preserve that data exactly.

    Split only at CR. Each remaining part is a single shell-quoted literal,
    joined by a literal CR escape. No payload expansion in the outer shell.
    Replace the shell, retaining the script's argv and failure policy.
    """
    if "\r\n" not in plan.launch:
        return plan.launch
    word = r"$'\r'".join(shlex.quote(s) for s in plan.launch.split("\r"))
    return 'exec "$BASH" -eo pipefail -c ' + word + ' "$0" "$@"'


def script_error(invocation: tuple[str, bool], raw: bytes) -> dict | None:
    """Inspect only the supplied bytes, never rewrite the user's script."""
    token, direct = invocation
    if len(raw) > script_probe.LIMIT:
        line, _ = script_probe.inspect_stream(io.BytesIO(raw), direct)
        return _script_error(token, line) if line else None
    if b"\0" in raw or b"\r\n" not in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    first = text.partition("\n")[0]
    if direct and not script_probe.shell_header(first):
        return None
    proven = script_probe.proven_line(text, direct)
    if proven:
        return _script_error(token, proven)
    normalized = bash_semantics.shell_source_lf(text)
    if normalized == text and not (direct and first.endswith("\r")):
        return None
    bad_line = next((i for i, (a, b) in enumerate(zip(text.split("\n"), normalized.split("\n")), 1)
                     if a != b and not a.lstrip().startswith("#")), None)
    if direct and first.endswith("\r"):
        bad_line = 1
    if bad_line is None:
        return None
    return _script_error(token, bad_line)


def _script_error(token: str, bad_line: int) -> dict:
    return {
        "status": "error", "reason": "shell_script_crlf",
        "payload_spawned": False, "job_submitted": False, "retryable_after_change": True,
        "blocker": {"kind": "shell_script_crlf", "script": token, "line": bad_line},
        "error": (f"脚本 {token} 第 {bad_line} 行的 CRLF 可能让 POSIX Shell 读错路径或解释器。"
                  "未启动，原文件未改。请在工作区另存脚本副本，仅将命令行尾改为 LF，"
                  "保留引号和 heredoc 数据，再调用副本。"),
    }


def _guard(probe: str, stop: str) -> str:
    """The payload still runs if inspection is unavailable, with an explicit observation."""
    bad = script_probe.BAD_EOL
    return ('if [[ $(type -t python3) == file ]]; then\n'
            f'  {probe} || case $? in {bad}) {stop} {bad} ;; '
            '*) printf "%s\\n" "shell_script_unchecked probe_failed" >&2 || : ;; esac\n'
            'else printf "%s\\n" "shell_script_unchecked python_unavailable" >&2 || :\nfi\n')


class StagedScriptError(ValueError):
    def __init__(self, report: dict):
        super().__init__(report["error"])
        self.report = report


@dataclass(frozen=True)
class TargetScript:
    path: str
    argv: tuple[str, ...]

    @property
    def check(self) -> str:
        return shlex.join(self.argv)

    @property
    def approval(self) -> dict:
        return {"script": self.path, "probe_sha256": hashlib.sha256(self.check.encode()).hexdigest(),
                "guard_sha256": hashlib.sha256(self.guard.encode()).hexdigest()}

    @property
    def guard(self) -> str:
        # Re-observe at use, including after queueing. Missing capabilities
        # are not evidence of CRLF. Do not make Python a job prerequisite.
        return _guard(self.check, "exit")

    def failure(self, result: dict) -> dict | None:
        if result.get("transport_error") or result.get("command_completed") is False:
            return None
        if result.get("exit_code", result.get("returncode")) != script_probe.BAD_EOL:
            return None
        hit = re.search(rf"(?m)^{script_probe.MARKER} ([1-9][0-9]{{0,6}})\r?$", result.get("stderr") or "")
        return _script_error(self.path, int(hit[1])) if hit else None


@lru_cache(maxsize=1)
def _probe_source() -> str:
    # Pin the code used for both confirmation and batch rendering. Never
    # cache the remote observation or the contents of the user's script.
    return Path(script_probe.__file__).with_suffix(".py").read_text(encoding="utf-8")


def _at_launch(command: str, sites: tuple[bash_semantics.ScriptCall, ...]) -> str:
    """Observe a script at the actual call site, after shell expansion.

    The shell expands argv once. The helper selects the operand by index,
    then forwards the original argv without eval, splitting or resubstitution.
    It runs only on a taken path. No model text is used as helper source.
    """
    if not sites:
        return command
    raw = command.encode()
    fn = "__hf_script_" + hashlib.sha256(raw).hexdigest()[:16]
    parts = []
    cursor = 0
    for site in sites:
        invocation = raw[site.start:site.end].decode()
        mode = "direct" if site.direct else "shell"
        if site.direct and not (site.path or invocation.startswith(("./", '"./'))):
            continue
        if site.source_word is not None:
            # source executes in the caller's scope. Only reuse a simple
            # scalar, never repeat a command substitution or an assignment.
            word = site.source_word
            if site.path and not site.expanded:
                word = shlex.quote(site.path)
            elif not re.fullmatch(r'"(?:\./)?\$(?:[A-Za-z_]\w*|\{[A-Za-z_]\w*\})"', word):
                continue
            # A leading "probe && source" clobbers $? and PIPESTATUS.
            # Probe only in the case expansion, returning the incoming status
            # on success. A separate token distinguishes a prior exit 74 from
            # a rejected script. Keep the invocation (including its argument
            # expansions) in the caller and only in the successful arm.
            checked = (
                f'case "$({fn}_rc=$?; if {fn} source 3 {word} >&2; '
                f'then builtin printf ok; exit "${fn}_rc"; else exit "$?"; fi)" in\n'
                f'ok) {invocation}\n;;\n'
                '*) (exit "$?") ;;\nesac'
            )
        else:
            checked = f"{fn} {mode} {site.argument + 2} {invocation}"
        parts.extend((raw[cursor:site.start], checked.encode()))
        cursor = site.end
    if not parts:
        return command
    parts.append(raw[cursor:])
    # Bash 3.2's command builtin can swallow an explicit || fallback under
    # errexit. Use the external interpreter only, never a Python function.
    probe = shlex.join(("python3", "-I", "-B", "-c", _probe_source()))
    guard = _guard(probe + ' "${!2-}" "$1"', "return")
    return (f"{fn}() {{\n{guard}"
            '  if [ "$1" = source ]; then return 0; fi\n'
            '  shift 2\n  "$@"\n}\n' + b"".join(parts).decode())


def target_script(plan: BashPlan, staged: list[dict] | None) -> TargetScript | None:
    """Observe exactly one named direct input. No directory walk or PATH lookup."""
    call = plan.script
    if not call or not call.path:
        return None
    token, direct = call.path, call.direct
    path = PurePosixPath(token)
    if (not path.parts or path.is_absolute() or is_sensitive_path("/" + str(path))
            or any(ord(c) < 32 for c in token)
            or set(path.parts) & {"..", ".ssh", ".git", ".harness", ".research"}
            or any(path == PurePosixPath(item["dst"]) for item in staged or [])):
        return None
    # Keep the exact probe bound to the submitted content, not the login
    # host's files or a later version of the node.
    return TargetScript(str(path), ("python3", "-I", "-B", "-c", _probe_source(), str(path), str(int(direct))))


def check_staged_script(invocation: tuple[str, bool] | None, dst: str, raw: bytes) -> None:
    if invocation and PurePosixPath(invocation[0]) == PurePosixPath(dst):
        problem = script_error(invocation, raw)
        if problem:
            raise StagedScriptError(problem)
