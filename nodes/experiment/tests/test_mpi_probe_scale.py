"""Runtime evidence for the requested diagnostic scale, independent of allocation."""
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


PROBE = Path(__file__).parents[1] / "skills/hpc-build/validation/mpi_probe.py"


def world(n):
    return "".join(f"MPI_CHECK rank={i} size={n} allreduce={n}\n" for i in reversed(range(n)))


@pytest.mark.parametrize(("n", "output", "rc", "expected"), [
    (12, world(12), 0, "connected"),
    (4, world(2), 0, "inconclusive"),
    (4, world(2) * 2, 0, "inconclusive"),
    (4, world(4).replace("rank=2", "rank=3"), 0, "inconclusive"),
    (4, world(4).replace("allreduce=4", "allreduce=4.5", 1), 0, "inconclusive"),
    (4, world(4) + "MPI_CHECK rank=1\n", 0, "inconclusive"),
    (4, world(4), 1, "inconclusive"),
    (4, world(1) * 3, 0, "inconclusive"),
    (4, world(1) * 4, 0, "singletons"),
    (4, world(1) * 4, 1, "inconclusive"),
])
def test_probe_requires_exact_rank_set_and_reduction(monkeypatch, n, output, rc, expected):
    check = runpy.run_path(str(PROBE))["check"]
    monkeypatch.setattr("shutil.which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", lambda argv, **_: subprocess.CompletedProcess(
        argv, rc, output, ""))
    assert check("primary", ["probe"], n) == expected


def test_diagnostic_alternate_preserves_requested_scale(monkeypatch):
    main = runpy.run_path(str(PROBE))["main"]
    launched = []

    def run(argv, **kwargs):
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "test", "")
        launched.append(argv)
        return subprocess.CompletedProcess(argv, 0, world(1) * 4 if len(launched) == 1 else world(4))

    monkeypatch.setattr("shutil.which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", run)
    args = [str(PROBE), "--launcher", "primary", "--ranks", "4"]
    monkeypatch.setattr(sys, "argv", args)
    assert main() == 1
    assert len(launched) == 1
    launched.clear()
    monkeypatch.setattr(sys, "argv", args + ["--alternate", "other"])
    assert main() == 0
    assert [argv[:3] for argv in launched] == [["primary", "-n", "4"], ["other", "-n", "4"]]
    assert launched[0][3:] == launched[1][3:]


@pytest.mark.parametrize("n", ["1", "0", "-2"])
def test_no_single_rank_communication_claim(monkeypatch, n):
    main = runpy.run_path(str(PROBE))["main"]
    monkeypatch.setattr(sys, "argv", [str(PROBE), "--launcher", "primary", "--ranks", n])
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected launch"))
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
