"""Check one MPI world inside a managed job. Only the diagnostic may be retried."""
import argparse
from contextlib import nullcontext
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile


def python_rank():
    from mpi4py import MPI

    comm = MPI.COMM_WORLD
    total = comm.allreduce(1, op=MPI.SUM)
    if comm.rank == 0:
        print("MPI library:", MPI.Get_library_version().splitlines()[0])
        maps = Path("/proc/self/maps")
        try:
            libraries = {line.split()[-1] for line in maps.read_text(errors="replace").splitlines()
                         if "/libmpi" in line or "/libpmi" in line}
            print("Mapped:", *sorted(libraries))
        except OSError as error:
            print("Library paths unavailable:", error)
    print(f"MPI_CHECK rank={comm.rank} size={comm.size} allreduce={total}",
          "PMI_RANK=" + os.getenv("PMI_RANK", "-"),
          "PMIX_RANK=" + os.getenv("PMIX_RANK", "-"), flush=True)


C_PROBE = r"""
#include <mpi.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
int main(int argc, char **argv) {
    int rank, size, one = 1, total, length;
    char version[MPI_MAX_LIBRARY_VERSION_STRING];
    MPI_Init(&argc, &argv);
    MPI_Comm_rank(MPI_COMM_WORLD, &rank);
    MPI_Comm_size(MPI_COMM_WORLD, &size);
    MPI_Allreduce(&one, &total, 1, MPI_INT, MPI_SUM, MPI_COMM_WORLD);
    if (rank == 0) {
        MPI_Get_library_version(version, &length);
        printf("MPI library: %.*s\n", (int)strcspn(version, "\r\n"), version);
    }
    const char *pmi = getenv("PMI_RANK"), *pmix = getenv("PMIX_RANK");
    printf("MPI_CHECK rank=%d size=%d allreduce=%d PMI_RANK=%s PMIX_RANK=%s\n",
           rank, size, total, pmi ? pmi : "-", pmix ? pmix : "-");
    MPI_Finalize();
    return 0;
}
"""


def check(launcher, program, ranks=2):
    argv = shlex.split(launcher)
    if not argv:
        raise SystemExit("Provide the launcher executable and its options.")
    binary = shutil.which(argv[0])
    if not binary:
        raise SystemExit(f"Missing launcher: {argv[0]}")
    print("Launcher:", launcher, "->", os.path.realpath(binary), flush=True)
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, errors="replace")
    lines = (version.stdout or version.stderr or "unknown").strip().splitlines()
    print("Version:", " ".join(lines[:2]), flush=True)
    result = subprocess.run([*argv, "-n", str(ranks), *program], stdout=subprocess.PIPE,
                            text=True, errors="replace")
    print(result.stdout, end="")
    print("Launcher exit:", result.returncode, flush=True)
    rows = re.findall(r"\bMPI_CHECK rank=(\d+) size=(\d+) allreduce=(\d+)(?=\s|$)", result.stdout)
    if result.returncode or len(rows) != ranks or result.stdout.count("MPI_CHECK") != ranks:
        return "inconclusive"
    if set(rows) == {(str(i), str(ranks), str(ranks)) for i in range(ranks)}:
        return "connected"
    if set(rows) == {("0", "1", "1")}:
        return "singletons"
    return "inconclusive"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ranks", type=int, default=2, help="probe ranks in the allocation (default: 2)")
    parser.add_argument("--launcher", required=True, help="launcher and options without -n")
    parser.add_argument("--alternate", help="one explicitly permitted alternative, without -n")
    parser.add_argument("--mpicc", help="target MPI C wrapper; default uses this Python's mpi4py")
    args = parser.parse_args()
    if args.ranks < 2:
        parser.error("MPI communication needs at least two ranks")
    scratch = tempfile.TemporaryDirectory(dir=".") if args.mpicc else nullcontext()
    with scratch as folder:
        program = [sys.executable, str(Path(__file__).resolve()), "--rank"]
        if args.mpicc:
            source = Path(folder).resolve() / "check.c"
            source.write_text(C_PROBE, encoding="utf-8")
            exe = str(source.with_suffix(""))
            subprocess.run([args.mpicc, str(source), "-o", exe], check=True)
            if shutil.which("ldd"):
                deps = subprocess.run(["ldd", exe], capture_output=True, text=True)
                print(*(line for line in deps.stdout.splitlines()
                        if "libmpi" in line or "libpmi" in line), sep="\n")
            program = [exe]
        launcher = args.launcher
        result = check(launcher, program, args.ranks)
        if result == "singletons":
            print("Separate MPI worlds: check PMI/PMIx compatibility.", flush=True)
            if args.alternate and shlex.split(args.alternate) != shlex.split(launcher):
                launcher = args.alternate
                result = check(launcher, program, args.ranks)
        print("MPI probe:", result, launcher)
        return 0 if result == "connected" else 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--rank"]:
        python_rank()
    else:
        sys.exit(main())
