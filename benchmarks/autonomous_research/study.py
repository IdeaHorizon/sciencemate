"""One invocation, isolated projects and fully automatic progression. Never retries a case."""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .trial import CONTROL, SEQUENCE, protocol, save


def launch(inputs, output):
    def arm(names):
        for name in names:
            with (output / f"{name}.log").open("x") as f:
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "benchmarks.autonomous_research.trial",
                        name,
                        "--inputs",
                        str(inputs),
                        "--output",
                        str(output),
                    ],
                    stdout=f,
                    stderr=subprocess.STDOUT,
                )
            print(name, result.returncode, flush=True)
            if result.returncode:
                raise RuntimeError(f"trial infrastructure interrupted: {name}")

    output.mkdir(parents=True, exist_ok=False)
    start = time.monotonic()
    save(output / "lock.json", dict(files=protocol(), sequence=SEQUENCE, control=CONTROL))
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(arm, SEQUENCE)
        b = pool.submit(arm, CONTROL)
        a.result()
        b.result()
    save(output / "timing.json", dict(seconds=time.monotonic() - start))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--inputs", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    launch(args.inputs.resolve(), args.output.resolve())
