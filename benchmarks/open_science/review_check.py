"""Post-study format check. One fresh isolated review of every guided source.
No exclusion by score or failure. No storage, grants or changes to any project.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path

from . import daily, trial


def sources(root):
    from core.science_curator import PROMPT

    from .audit import _review_source

    projects = trial.d.read(root / "real/results.json")
    rows = [
        (row, PROMPT, _review_source(row["finding"]))
        for row in projects
        if row["wave"] < 3 and row["arm"] == "full"
    ]
    if len(rows) != 12:
        raise ValueError("expected all source projects")
    return rows


def manifest(root):
    from .audit import _wire

    return dict(
        code=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        requests={row["id"]: list(_wire(prompt, source)) for row, prompt, source in sources(root)},
    )


async def run(root, out, config):
    import httpx

    from core.llm import LLMMessage

    async with httpx.AsyncClient(timeout=httpx.Timeout(125, connect=18)) as http:
        for row, prompt, source in sources(root):
            folder = out / row["id"]
            folder.mkdir()
            client = daily.client(config, http, folder, review=True)
            try:
                await client.chat([LLMMessage("system", prompt), LLMMessage("user", source)])
            except Exception as exc:
                trial.d.save(folder / "failure.json", dict(failed=type(exc).__name__))
            print(row["id"], len(client.usage), flush=True)


def verify(root, out):
    from .audit import _derive

    def parse(text, record):
        try:
            proposals = _derive(text, record)
            return "valid" if proposals else "abstain"
        except (ValueError, KeyError, TypeError) as exc:
            return str(exc)[:100]

    reg = manifest(root)
    if reg != trial.d.read(out / "registration.json"):
        raise ValueError("registration mismatch")
    report = []
    for row, _, _ in sources(root):
        folder = out / row["id"]
        for filename, sha in zip(
            ("attempts.jsonl", "wire.jsonl"), reg["requests"][row["id"]], strict=True
        ):
            if trial.d.read(folder / filename)["sha256"] != sha:
                raise ValueError("request mismatch")
        before = trial.d.read(root / "real" / (row["id"] + "-full") / "review/review.json")
        path = folder / "responses.jsonl"
        after = trial.d.read(path) if path.exists() else {}
        report.append(
            dict(
                id=row["id"],
                original=parse(before["answer"], row["finding"]),
                revised=parse(after.get("content"), row["finding"]) if after else "missing",
            )
        )
    return report


def main():
    from dotenv import dotenv_values

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--run", type=Path)
    args = parser.parse_args()
    out = args.root / "review-check"
    if args.run:
        config = dotenv_values(args.run / "harness-framework" / ".env")
        config = {
            k: config[k] for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_CONTEXT_WINDOW")
        }
        if config["LLM_MODEL"] != "deepseek" or not config["LLM_API_KEY"]:
            raise ValueError("expected configured deepseek")
        os.environ.update(config)
        logging.disable(logging.CRITICAL)
        with tempfile.TemporaryDirectory() as tmp:
            trial.d.initialize(Path(tmp).resolve())
            out.mkdir(exist_ok=False)
            trial.d.save(out / "registration.json", manifest(args.root))
            asyncio.run(run(args.root, out, config))
    print(json.dumps(verify(args.root, out), indent=2))


if __name__ == "__main__":
    main()
