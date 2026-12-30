"""Compare planned jobs, real Bash effects and the files returned by the agent."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from nodes.experiment.tools import managed_ssh, shell_plan, resource_manager as rm
from nodes.experiment.tests.test_managed_project_ssh import (  # noqa: F401
    RESOURCE_ID, _status, _submit, state, supervisor,
)
from core import tool_registry


def render(scheduler, command):
    return rm._script_for(scheduler, command, 'test_shell', 1, 1, 0, .125,
                          1, None, None, None, None, remote=True)


@pytest.mark.parametrize("scheduler", ["slurm", "pbs"])
@pytest.mark.parametrize("command, expected", [
    ("cd build\r\nprintf OK > ../out", b"OK"),
    ("printf OK > out\r\nprintf done", b"OK"),
    ("printf OK |\r\ncat > out", b"OK"),
    ("printf '%s' 'a\r\nb' > out", b"a\r\nb"),
    ("cat > out <<'EOF'\r\nx\r\ny\r\nEOF\r\nprintf done", b"x\r\ny\r\n"),
    ("cat > out <<'EOF'\r\nx\ny\nEOF\nprintf done", b"x\ny\n"),
    ("# say hello\r\nprintf '%s' '路径 空格' > out", "路径 空格".encode()),
    ("printf '%s' 'a\r\nb' > out\r\nprintf '%s' \"literal ' \\$HOME\" >> out", b"a\r\nbliteral ' $HOME"),
    ("printf '%s' x\\  > out", b"x "),
    ("cd missing || printf expected > out", b"expected"),
])
def test_batch_body(scheduler, command, expected, tmp_path):
    data = render(scheduler, command).encode()
    assert b"\r\n" not in data
    if os.name == "nt":
        return  # The native Linux suite also executes each generated script.
    (tmp_path / "build").mkdir()
    (tmp_path / "job.sh").write_bytes(data)
    result = subprocess.run(["/bin/bash", "job.sh"], cwd=tmp_path, capture_output=True,
                            env={**os.environ, "PBS_O_WORKDIR": str(tmp_path)}, timeout=10)
    assert result.returncode == 0, result
    assert (tmp_path / "out").read_bytes() == expected


@pytest.mark.parametrize("command", [
    "cd build/child && cd .. && printf OK > out",
    "cd '目录 名/child' && printf OK > ../out",
    "cd a || exit 2; cd .. && printf OK > out",
    "(cd a/b && cd ../.. && printf OK > out)",
    "bash -c 'cd a && printf OK > ../out'",
])
def test_parent_inside_job(command):
    assert not rm._ssh_submission_path_guard("/job", "/job", [], command, confine_to_workdir=True)


@pytest.mark.parametrize("command", [
    "cd ..", "cd build && cd ../..", "cd build || printf WRONG > ../out",
    "(cd build); printf WRONG > ../out", "cd build && printf WRONG > ../../out",
    "cd build && touch ../.git/config", "cd build && printf WRONG > /etc/file",
    "cd build && cd .. && cd ..", "cd build | cat; printf WRONG > ../out",
    "cd \"$dest\" && printf WRONG > ../out",
])
def test_relative_escape_remains_blocked(command):
    error = rm._ssh_submission_path_guard("/job", "/job", [], command, confine_to_workdir=True)
    assert error and error["job_submitted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("cmd", ["bash sample.sh", "./sample.sh", ". ./sample.sh"])
async def test_staged_script_is_not_silently_changed(state, supervisor, cmd):
    source = state.root / "s"
    data = b"#!/bin/bash\r\ncd build\r\nprintf OK > out\r\n"
    source.write_bytes(data)
    r = await tool_registry.execute("submit_job", state, scheduler="ssh", resource_id=RESOURCE_ID,
                                    command=cmd, dry_run=True, stage_in=[{"src":str(source),"dst":"sample.sh"}])
    assert source.read_bytes() == data
    assert r.get("reason") == "shell_script_crlf", r
    assert r["job_submitted"] is False
    assert not any(action in ("submit", "put") for action, _ in supervisor[0])


@pytest.mark.skipif(os.name == "nt", reason="Linux supervisor requires a POSIX host")
@pytest.mark.asyncio
@pytest.mark.parametrize("command, paths, expected", [
    ("printf OK > out\r\nprintf done", ["out"], {"out":b"OK"}),
    ("mkdir build\r\ncd build\r\nprintf OK > ../out", ["out"], {"out":b"OK"}),
    ("printf OK \\\r\n > out", ["out"], {"out":b"OK"}),
    ("printf '' > empty", ["empty"], {"empty":b""}),
    ("printf hello", ["missing"], {}),
    ("printf OK > out", ["missing", "out"], {"out":b"OK"}),
])
async def test_ssh_reports_exact_files_and_gaps(state, supervisor, command, paths, expected):
    result = await _submit(state, command=command, output_paths=paths, foreground_wait_s=7)
    assert result["state"] == "succeeded" and result["exit_code"] == 0
    for r in (result, await _status(state, result["job_id"])):
        info = r["output_collection"]
        assert info["status"] == ("complete" if len(paths)==len(expected) else "partial"), info
        assert {Path(f["remote_path"]).name:Path(f["path"]).read_bytes() for f in info["files"]} == expected
        assert {Path(f["remote_path"]).name for f in info["unavailable"]} == set(paths)-set(expected)
        assert all(f["reason"] == "missing" for f in info["unavailable"]), info
    assert sum(action == "submit" for action,_ in supervisor[0]) == 1


@pytest.mark.parametrize("reason, kind, field", [
    ("missing", "missing", None),
    ("deleted", "missing", "deleted"),
    ("unchanged", "file", None),
    ("not_a_file", "directory", None),
    ("identity_unavailable", "file", "unknown"),
    ("identity_unavailable", "error", None),
])
def test_declared_output_gaps_describe_only_the_frozen_window(reason, kind, field):
    request = {"cwd": "experiment-jobs/one", "output_paths": ["sub/out", "new"]}
    path = "/project/experiment-jobs/one/sub/out"
    observation = {"remote_snapshot": {"entries": {
        path: {"kind": kind}, "/project/experiment-jobs/two/sub/out": {"kind": "file"},
    }}}
    if field:
        observation[field] = [path]
    report = {"status": "complete", "files": [{"remote_path": "/project/experiment-jobs/one/new"}],
              "unavailable": []}
    managed_ssh._account_declared_outputs(report, request, observation)
    assert report["status"] == "partial"
    assert report["unavailable"] == [
        {"declared_path": "sub/out", "remote_path": path, "reason": reason}
    ]


@pytest.mark.skipif(os.name == "nt", reason="Supervisor uses POSIX process groups")
@pytest.mark.asyncio
async def test_pre_upgrade_attempt_cannot_relaunch_with_new_payload(state, supervisor, monkeypatch):
    args = {"command": "printf old > out\r\ntrue", "output_paths": ["out"], "foreground_wait_s": 5}
    with monkeypatch.context() as old:
        # Recreate the old producer without changing the registered tool
        # that will subsequently have to reconcile the existing attempt.
        old.setattr(managed_ssh.shell_plan, "prepare", lambda cmd: shell_plan.BashPlan(cmd, cmd, ()))
        before = await managed_ssh.submit(
            state, resource_id=RESOURCE_ID, dry_run=False, walltime_minutes=1, **args
        )
    intents = [row for row in managed_ssh.ledger.open_ledger(state).records() if row["kind"] == "intent"]
    assert [r["ssh_request"]["command"] for r in intents] == ["set -eo pipefail\n" + args["command"]]
    assert shell_plan.prepare(args["command"]).command != args["command"]
    after = await _submit(state, **args)
    assert before["job_id"] == after["job_id"]
    assert after.get("submission_plan_changed") and after["do_not_resubmit"], after
    assert not after["safe_retry_same_request"] and "retry_note" not in after
    assert sum(action == "submit" for action, _ in supervisor[0]) == 1


@pytest.mark.parametrize("command", [
    "cd build\r\nprintf OK > out", "printf '%s' 'x\r\ny' > out",
    "cd '目录 名' && cd .. && printf OK > out",
])
def test_public_slurm_plan_and_bytes(tmp_path, command):
    import asyncio
    import hashlib
    from nodes.experiment.tests.test_slurm_ssh_lifecycle import _state

    result = asyncio.run(rm._submit_job(
        _state(tmp_path), command=command, scheduler="slurm",
        slurm_target={"host": "cluster-login"}, workdir="/scratch/a project",
        walltime_minutes=5, dry_run=True,
    ))
    assert result["status"] == "success", result
    script = Path(result["script_path"]).read_bytes()
    assert result["command"] == shell_plan.prepare(command).command
    assert b"\r\n" not in script
    assert hashlib.sha256(script).hexdigest() == result["script_sha256"]


@pytest.mark.parametrize("cmd", ["bash s", "./s", "source ./s"])
def test_remote_slurm_checks_declared_stage_bytes_without_contacting_cluster(tmp_path, cmd):
    import asyncio
    from nodes.experiment.tests.test_slurm_ssh_lifecycle import _state

    current = _state(tmp_path)
    source = current.root / "s"
    data = b"#!/bin/bash\r\ncd build\r\nprintf OK > out\r\n"
    source.write_bytes(data)
    result = asyncio.run(rm._submit_job(
        current, command=cmd, scheduler="slurm", slurm_target={"host": "cluster-login"},
        workdir="/scratch/a project", dry_run=True, walltime_minutes=5,
        stage_in=[{"src": str(source), "dst": "s", "mode": "0755"}],
    ))
    assert result.get("reason") == "shell_script_crlf", result
    assert not result["job_submitted"] and source.read_bytes() == data


def test_staging_non_script_and_data_are_not_rewritten():
    shell_plan.check_staged_script(("s", False), "other", b"cd build\r\n")
    shell_plan.check_staged_script(("s", False), "s", b"printf '%s' 'x\r\ny' > out\n")
    shell_plan.check_staged_script(("s", True), "s", b"\x7fELF\0\r\n")
    shell_plan.check_staged_script(None, "s", b"cd build\r\n")


@pytest.mark.parametrize("command, altered", [
    ("(cd missing; printf wrong > out); echo after", True),
    ("(false; echo wrong) > out; echo after", True),
    ("if (false); then echo no; fi", False),
    ("(exit 2) || echo handled", False),
    ("(exit 2) & wait", False),
    ("(exit 2) | cat", False),
    ("fn() { (exit 2); }; fn || echo fallback", False),
    ("cat <<'EOF'\n(false); echo x\nEOF\n", False),
])
def test_job_only_observes_required_foreground_groups(command, altered):
    plan = shell_plan.prepare_job(command)
    assert plan.strict is altered and shell_plan.prepare_job(plan) is plan
    assert not shell_plan.prepare(command).strict


@pytest.mark.parametrize("cmd", [
    "bash /other/file", "source file", "bash ../s", 'bash "$script"', "bash -c 'echo OK'",
    "./.ssh/s", "bash './.git/config'", "bash ./a && bash b", "bash a | cat", "echo ./s",
])
def test_no_target_reads_outside_literal_job_script(cmd):
    assert shell_plan.target_script(shell_plan.prepare_job(cmd), []) is None


@pytest.mark.parametrize("cmd", [
    "./'dir name/小 测试.sh'", '"./dir name/小 测试.sh"', r"./dir\ name/小\ 测试.sh",
    r"bash dir\ name/小\ 测试.sh", "'bash' 'dir name/小 测试.sh'",
])
def test_target_script_path_is_the_shell_value(cmd):
    plan = shell_plan.prepare_job(cmd)
    assert shell_plan.target_script(plan, []).path == "dir name/小 测试.sh"
    assert shell_plan.target_script(plan, [{"dst": "dir name/小 测试.sh"}]) is None


def test_staged_or_unknown_does_not_authorize_a_directory_scan():
    plan = shell_plan.prepare_job("bash '目录 名/run.sh'")
    assert shell_plan.target_script(plan, [{"dst": "./目录 名/run.sh"}]) is None
    probe = shell_plan.target_script(plan, [])
    assert probe.path == "目录 名/run.sh"
    assert not probe.failure({"returncode": 74, "stderr": "unrelated error"})
    assert not probe.failure({"exit_code": 0, "stderr": "shell_script_crlf 1"})
    assert not probe.failure({"returncode": 74, "stderr": "shell_script_crlf 1",
                              "transport_error": "completion_unobserved"})


@pytest.mark.parametrize("data,bad", [
    (b"#!/bin/bash\r\nprintf hello\n", 1),
    (b"#!/bin/bash\nprintf '%s\\n' hi > out\r\n", 2),
    (b"#!/bin/bash\nprintf 'a\r\nb' > out\n", None),
    (b"#!/bin/bash\nprintf 'a\r\nb' > out\ncd build\r\n", 4),
    (b"#!/bin/bash\ncat <<'EOF'\na\r\nb\r\nEOF\n", None),
    (b"#!/bin/bash\n# comment\r\nprintf ok\n", None),
    (b"#!/bin/bash\nprintf ok # note\r\n", None),
    (b"#!/bin/bash\nprintf ok\n", None),
    (b"#!/usr/bin/python3\r\nprint('ok')\r\n", None),
])
def test_portable_probe_only_reports_proven_shell_lines(data, bad):
    from nodes.experiment.tools import script_probe
    assert script_probe.proven_line(data.decode(), True) == bad


@pytest.mark.skipif(os.name == "nt", reason="POSIX job filesystem")
def test_reader_ignores_aliases_nonregular_and_large_inputs(tmp_path, monkeypatch):
    from nodes.experiment.tools import script_probe
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "目录 名"
    folder.mkdir()
    script = folder / "s.sh"
    script.write_bytes(b"cd work\r\n")
    read = script_probe.read_relative
    assert read("目录 名/s.sh") == script.read_bytes()
    Path("alias").symlink_to(folder, target_is_directory=True)
    Path("link").symlink_to(script)
    os.mkfifo("pipe")
    Path("big").write_bytes(b"x" * (script_probe.LIMIT + 1))
    for p in ("link", "pipe", "big", "目录 名", "../s", ".git/config"):
        assert read(p) is None
    # The kernel rejects a symlink in an intermediate directory. The
    # standalone probe turns this into an unknown, never a CRLF diagnosis.
    with pytest.raises(OSError):
        read("alias/s.sh")
    probe = shell_plan.target_script(shell_plan.prepare_job("bash alias/s.sh"), [])
    completed = subprocess.run(probe.argv, capture_output=True, timeout=5)
    assert completed.returncode == 0 and not completed.stdout
    assert completed.stderr == b"shell_script_unchecked inaccessible\n"
    os.link(script, "hard")
    assert read("hard") is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX job shell")
@pytest.mark.parametrize("mode", ["bad", "changed", "ok", "disconnect", "unconfirmed"])
@pytest.mark.asyncio
async def test_project_ssh_existing_script(state, supervisor, tmp_path, monkeypatch, mode):
    import hashlib
    from core import remote_resources
    from shared.lib import dangerous_commands
    calls = supervisor[0]
    cmd = "bash sample.sh"
    plan = await tool_registry.execute("submit_job", state, scheduler="ssh", resource_id=RESOURCE_ID,
                                       command=cmd, output_paths=["out"], dry_run=True, walltime_minutes=1)
    assert not any(a in {"exec", "put", "submit"} for a, _ in calls)
    scope = hashlib.sha256(state.project_id.encode()).hexdigest()[:24]
    work = tmp_path / "remote" / "harness-workspaces" / scope / plan["workdir"]
    assert work.resolve().is_relative_to(tmp_path.resolve())
    work.mkdir(parents=True)
    script = work / "sample.sh"
    bad = b"printf wrong > out\r\nprintf done\n"
    initial = bad if mode == "bad" else b"printf ok > out\n"
    script.write_bytes(initial)
    handler = remote_resources._handler

    async def intercept(st, action, params):
        if action == "submit" and mode == "changed":
            script.write_bytes(bad)
        if action == "exec" and mode == "disconnect":
            raise OSError("connection lost during script inspection")
        return await handler(st, action, params)

    monkeypatch.setattr(remote_resources, "_handler", intercept)
    if mode == "unconfirmed":
        monkeypatch.setattr(dangerous_commands, "bypass_enabled", lambda: False)
        monkeypatch.setattr(dangerous_commands, "is_confirmed", lambda *_: False)
    result = await _submit(state, command=cmd, output_paths=["out"], foreground_wait_s=6)
    actions = [a for a, _ in calls]
    assert "put" not in actions and actions.count("submit") == int(mode in {"ok", "changed"})
    assert script.read_bytes() == (bad if mode == "changed" else initial)
    assert not (work / "out\r").exists()
    if mode == "unconfirmed":
        assert result["status"] == "pause" and "exec" not in actions
    elif mode == "disconnect":
        assert result["reason"] == "ssh_resource_probe_failed"
    elif mode == "bad":
        assert result["reason"] == "shell_script_crlf" and result["blocker"]["line"] == 1
        assert not result["job_submitted"]
    elif mode == "changed":
        assert result["exit_code"] == 74 and not (work / "out").exists()
    else:
        assert result["exit_code"] == 0 and (work / "out").read_bytes() == b"ok"


def test_slurm_probe_only_after_target_approval(tmp_path, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace
    from shared.lib import dangerous_commands as danger
    from nodes.experiment.tests.test_slurm_ssh_lifecycle import PROBE, _state, slurm_ssh

    st = _state(tmp_path)
    cwd = "/scratch/a project"
    files = SimpleNamespace(check_paths=lambda *_a, **_k: {"ok": True, "workdir": cwd, "output_dir": cwd})
    monkeypatch.setattr(slurm_ssh, "probe", lambda target: PROBE)
    monkeypatch.setattr(rm, "_slurm_files", lambda: files)
    monkeypatch.setattr(rm, "_submit_sync", lambda *_a, **_k: pytest.fail("unexpected sbatch"))
    monkeypatch.setattr(danger, "bypass_enabled", lambda: False)
    monkeypatch.setattr(danger, "is_confirmed", lambda *_a: False)
    monkeypatch.setattr(danger, "build_pause_payload", lambda state, **k: {"status": "pause", "text": k["text"]})
    checks = []

    def observe(target, argv, **kwargs):
        assert target["host"] == "cluster-login"
        assert kwargs["expected_identity"] == {"user": "researcher", "cluster": "research"}
        assert argv[4] == cwd and argv[-2] == "sample.sh"
        checks.append(argv)
        return {"returncode": 74, "stderr": "shell_script_crlf 2\n", "command_completed": True}

    monkeypatch.setattr(slurm_ssh, "run", observe)
    args = dict(command="bash sample.sh", scheduler="slurm", slurm_target={"host": "cluster-login"},
                workdir=cwd, walltime_minutes=5, dry_run=False)
    pause = asyncio.run(rm._submit_job(st, **args))
    assert not checks and pause["status"] == "pause", pause
    probe = shell_plan.target_script(shell_plan.prepare_job(args["command"]), [])
    assert json.loads(pause["text"])["target_script_check"] == probe.approval
    monkeypatch.setattr(danger, "is_confirmed", lambda _state, text: text == pause["text"])
    result = asyncio.run(rm._submit_job(st, **args))
    assert len(checks) == 1 and result["reason"] == "shell_script_crlf", result
    assert result["job_submitted"] is False
    monkeypatch.setattr(slurm_ssh, "run", lambda *_a, **_k: {
        "transport_error": "target_identity_mismatch", "command_completed": False,
        "returncode": 74, "stderr": "shell_script_crlf 2\n",
    })
    lost = asyncio.run(rm._submit_job(st, **args))
    assert lost["reason"] == "target_identity_mismatch" and not lost["job_submitted"]


@pytest.mark.parametrize("cmd, expected", [
    ('S=demo.sh; bash "$S"', "demo.sh"),
    ('export S=demo.sh; sh "$S"', "demo.sh"),
    ('D="dir name"; S=demo; bash -e "$D/${S}.sh"', "dir name/demo.sh"),
    ('S=demo.sh && bash "$S"', "demo.sh"),
    ('S=old; S=new; bash "$S"', "new"),
    ('S=./demo; source "$S"', "./demo"),
    ('S=demo.sh bash "$S"', None),  # transient assignment follows expansion
    ('S=$(echo demo.sh); bash "$S"', None),
    ('S=demo; bash "${S:-wrong}"', None),
    ('S="../demo"; bash "$S"', None),
    ('false && bash "$S"', None),
    ('S=demo; echo \'bash "$S"\'', None),
])
def test_script_binding_is_not_a_host_environment_guess(monkeypatch, cmd, expected):
    monkeypatch.setenv("S", "not-the-target.sh")
    binding = shell_plan.bash_semantics.direct_shell_script(cmd)
    assert (binding[0] if binding else None) == expected


@pytest.mark.parametrize("path", [
    "/absolute", "../script", "d/../../script", "./.ssh/key", "./.env",
    "-c", "d/credential.key", "private/ssh/key", "a\nb", r"C:\secret",
])
def test_dynamic_probe_rejects_nonlocal_or_reserved_arguments(path):
    assert shell_plan.script_probe.runtime_input(path, "shell") is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX script execution")
@pytest.mark.parametrize("cmd,rc,result,count", [
    ('bash "$S"', 74, None, 0),
    ('bash -e "$S"', 74, None, 0),
    ('bash "$S" || printf handled > out', 0, b"handled", 0),
    ('S=$(echo once >> calls; printf bad.sh); bash "$S"', 74, None, 1),
    ('bash "$(echo once >> calls; printf bad.sh)"', 74, None, 1),
    ('bash "$(echo once >> calls; printf ok.sh)" "a b" "" "*"', 0, b'3:a b::*', 1),
    ('if false; then bash "$S"; else echo skip > out; fi', 0, b"skip\n", 0),
    ('for S in ok.sh bad.sh; do bash "$S"; done', 74, b'0:::', 0),
    ('S=ok.sh bash "$S"', 74, None, 0),
    ('set -- kept; source "./$F"; printf "%s %s" "$KEPT" "$1" > out', 0, b"ok kept", 0),
    ('S=bad.sh; . "./$S"', 74, None, 0),
    ('"./$S"', 74, None, 0),
])
def test_job_checks_expanded_operand_once(tmp_path, cmd, rc, result, count):
    script = tmp_path / "bad.sh"
    data = b"#!/bin/bash\nprintf wrong > out\r\nprintf done\n"
    with os.fdopen(os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700), "wb") as handle:
        handle.write(data)
    (tmp_path / "ok.sh").write_bytes(b"""printf '%s:%s:%s:%s' "$#" "$1" "$2" "$3" > out\n""")
    (tmp_path / "vars").write_bytes(b"KEPT=ok\n")
    payload = render("slurm", cmd)
    proc = subprocess.run(["/bin/bash", "-c", payload], cwd=tmp_path, capture_output=True,
                          env={**os.environ, "S": "bad.sh", "F": "vars", "SLURM_SUBMIT_DIR": str(tmp_path)},
                          timeout=10)
    assert proc.returncode == rc, proc
    if rc == 74:
        assert b"shell_script_crlf 2" in proc.stderr
    assert script.read_bytes() == data and not (tmp_path / "out\r").exists()
    out = tmp_path / "out"
    assert (out.read_bytes() if out.exists() else None) == result
    counter = tmp_path / "calls"
    assert (counter.read_bytes() if counter.exists() else b"") == b"once\n" * count


@pytest.mark.asyncio
async def test_static_assigned_staged_script_is_refused_without_running(state, supervisor):
    source = state.root / "s"
    source.write_bytes(b"printf hello > output\r\n")
    result = await tool_registry.execute(
        "submit_job", state, scheduler="ssh", resource_id=RESOURCE_ID, dry_run=True,
        command='S=demo.sh; bash "$S"', stage_in=[{"src": str(source), "dst": "demo.sh"}],
    )
    assert result["reason"] == "shell_script_crlf" and not result["job_submitted"]
    assert not any(a in {"exec", "put", "submit"} for a, _ in supervisor[0])


@pytest.mark.parametrize("cmd", [
    "bash -o pipefail sample.sh", "bash -euo pipefail -- sample.sh args",
    "/usr/bin/bash --norc -O extglob sample.sh", "sh -ex sample.sh", "bash +o pipefail sample.sh",
])
def test_script_options_identify_only_the_file_operand(cmd):
    plan = shell_plan.prepare_job(cmd)
    assert plan.script.path == "sample.sh"
    assert plan.sites.calls == (plan.script,)
    assert plan.launch_digest


@pytest.mark.parametrize("cmd", [
    "bash -c 'echo sample.sh'", "bash -o pipefail -ec 'echo sample.sh'",
    "bash -s sample.sh", "bash -n sample.sh", "bash -o noexec sample.sh",
    "printf '%s' 'bash sample.sh'", "cat <<EOF\nbash sample.sh\nEOF\n",
])
def test_never_promote_syntax_data_or_disabled_execution_to_script(cmd):
    plan = shell_plan.prepare_job(cmd)
    assert not plan.sites.calls and not plan.launch_digest


@pytest.mark.skipif(os.name == "nt", reason="POSIX script execution")
@pytest.mark.parametrize("cmd", [
    "cd sub && bash sample.sh", "cd sub; true && bash sample.sh",
    "if true; then cd sub && bash sample.sh; fi",
    "case yes in yes) cd sub && bash sample.sh;; esac",
    "cd sub && bash -euo pipefail -- sample.sh",
    "cd sub && source ./sample.sh", "cd sub && . ./sample.sh",
    "cd sub && bash sample.sh | cat", "cd sub && (bash sample.sh)",
    'cd sub && bash -o pipefail "$S"', 'cd sub && S=sample.sh; bash "$S"',
])
@pytest.mark.parametrize("valid", [True, False])
def test_script_in_taken_branch_checks_effective_cwd(tmp_path, cmd, valid):
    sub = tmp_path / "sub"
    sub.mkdir()
    data = b"printf OK > result" + (b"\n" if valid else b"\r\n") + b"printf done\n"
    # The same name in the entry cwd always has the opposite line ending.
    (tmp_path / "sample.sh").write_bytes(b"printf other\n" if not valid else b"printf other\r\n")
    (sub / "sample.sh").write_bytes(data)
    plan = shell_plan.prepare_job(cmd)
    assert plan.script is None and plan.launch_digest
    proc = subprocess.run(["/bin/bash", "-eo", "pipefail", "-c", plan.launch], cwd=tmp_path,
                          env={**os.environ, "S": "sample.sh"}, capture_output=True, timeout=10)
    assert proc.returncode == (0 if valid else 74), proc
    assert (sub / "sample.sh").read_bytes() == data
    assert {p.name: p.read_bytes() for p in sub.glob("result*")} == ({"result": b"OK"} if valid else {})
    if not valid:
        assert b"shell_script_crlf 1" in proc.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX script execution")
@pytest.mark.parametrize("start, call, previous, pipeline", [
    ("false | true ||", "source ./vars", 1, "1 0"),
    ("fail() { return 74; }; fail ||", '. "./$FILE"', 74, "74"),
    ("true &&", "source ./vars", 0, "0"),
    ("PATH=/no/python; false ||", ". ./vars", 1, "1"),
])
def test_source_preserves_caller_status_and_scope(tmp_path, start, call, previous, pipeline):
    (tmp_path / "vars").write_text(
        'printf "%s:%s:%s:%s:%s\\n" "$?" "${PIPESTATUS[*]}" "$1" "$2" "$3"\n'
        'declare kept="a b"\nreturn 37\n'
    )
    cmd = (f'set -- outer; FILE=vars; count=0; {start} {call} "$?" "${{PIPESTATUS[*]}}" '
           '"$((++count))" || printf "%s:%s:%s:%s" "$?" "$kept" "$1" "$count"')
    plan = shell_plan.prepare_job(cmd)
    assert plan.launch_digest
    proc = subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", plan.launch],
                          cwd=tmp_path, capture_output=True, timeout=10)
    assert proc.returncode == 0, proc
    assert proc.stdout == f"{previous}:{pipeline}:{previous}:{pipeline}:1\n37:a b:outer:1".encode()
    if "PATH=" in start:
        assert b"shell_script_unchecked python_unavailable" in proc.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX script execution")
def test_source_bad_script_still_stops_before_argument_expansion(tmp_path):
    (tmp_path / "bad").write_bytes(b"printf ran > result\r\nprintf done\n")
    plan = shell_plan.prepare_job('false || source ./bad "$(printf expanded > calls)" || printf "%s" "$?"')
    proc = subprocess.run(["/bin/bash", "-eo", "pipefail", "-c", plan.launch],
                          cwd=tmp_path, capture_output=True, timeout=10)
    assert proc.returncode == 0 and proc.stdout == b"74", proc
    assert b"shell_script_crlf 1" in proc.stderr
    assert not (tmp_path / "calls").exists() and not (tmp_path / "result").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX script execution")
@pytest.mark.parametrize("cmd, expected", [
    ("false && bash bad; printf skip", b"skip"),
    ("X=$(false) && bash bad; printf skip", b"skip"),
    ("if false; then bash bad; else printf skip; fi", b"skip"),
    ("bash bad 2>errors || printf fallback", b"fallback"),
    ("source ./vars && printf '%s' \"$v\"", b"preserved"),
    ("printf 'input\\n' | bash read.sh 'a b' '*' ''", b"input:3:a b:*:"),
])
def test_script_position_preserves_other_effects(tmp_path, cmd, expected):
    (tmp_path / "bad").write_bytes(b"printf wrong > out\r\nprintf done\n")
    (tmp_path / "vars").write_bytes(b"v=preserved\n")
    (tmp_path / "read.sh").write_bytes(b'IFS= read -r s; printf "%s:%s:%s:%s:%s" "$s" "$#" "$1" "$2" "$3"\n')
    plan = shell_plan.prepare_job(cmd)
    assert plan.script is None
    proc = subprocess.run(["/bin/bash", "-eo", "pipefail", "-c", plan.launch],
                          cwd=tmp_path, capture_output=True, timeout=10)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, expected, b""), proc
    assert not list(tmp_path.glob("out*"))
    if expected == b"fallback":
        assert b"shell_script_crlf 1" in (tmp_path / "errors").read_bytes()


def test_an_unresolved_assignment_may_prevent_a_literal_call():
    plan = shell_plan.prepare_job('X=$(false) && bash bad')
    assert plan.script is None and shell_plan.target_script(plan, []) is None
    assert plan.launch_digest and plan.sites.calls[0].path == 'bad'


def test_large_staged_inputs_reuse_the_bounded_reader():
    sp = shell_plan.script_probe
    data = b"#" + b"x" * sp.LIMIT + b"\nprintf ok > out\r\n"
    with pytest.raises(shell_plan.StagedScriptError) as error:
        shell_plan.check_staged_script(("s", False), "s", data)
    assert error.value.report["blocker"]["line"] == 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX script execution")
@pytest.mark.parametrize("missing", [True, False])
def test_unavailable_probe_reports_uncertainty_without_changing_exit(tmp_path, missing):
    (tmp_path / "ok").write_bytes(b"printf ok\nexit 7\n")
    if not missing:
        failing_probe = shutil.which("false", path=os.defpath)
        assert failing_probe
        (tmp_path / "python3").symlink_to(failing_probe)
    plan = shell_plan.prepare_job("/bin/bash ok")
    probe = shell_plan.target_script(plan, [])
    reason = b"python_unavailable" if missing else b"probe_failed"
    for cmd in (probe.guard + plan.command, plan.launch):
        proc = subprocess.run(["/bin/bash", "-eo", "pipefail", "-c", cmd],
                              cwd=tmp_path, env={"PATH": str(tmp_path)}, capture_output=True, timeout=10)
        assert (proc.returncode, proc.stdout) == (7, b"ok")
        assert proc.stderr == b"shell_script_unchecked " + reason + b"\n"
