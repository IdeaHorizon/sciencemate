"""Recheck the original comparison reviews in order with the current independent reviewer."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path

from benchmarks.daily_research import series, trial


async def main(root):
    output = root / "review-replay.json"
    if output.exists():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory() as folder:
        home = Path(folder).resolve()
        trial.setup(home)
        os.environ.update(LLM_STREAM="0", HARNESS_DISABLE_SEMANTIC_DEDUP="1")
        from core import learning_review
        from core.bootstrap import bootstrap
        from core.llm import LLMClient
        from core.study_runtime import execute

        bootstrap()
        assert os.environ["LLM_MODEL"] == "deepseek"
        records = []

        class Reviewer(LLMClient):
            async def chat(self, *args, **kwargs):
                response = await super().chat(*args, **kwargs)
                records[-1].update(model=response.response_model, finish=response.finish_reason)
                return response

        model = Reviewer(timeout=90, max_retries=0)
        for track in ["prediction", "panel"]:
            if track == "panel":
                trial.panel_design()
            for i in trial.TRACKS[track]:
                pid = f"{track}-{i:02d}-full"
                original = json.loads((root / (track + "s") / (pid + ".json")).read_text())
                source = series.data(root / "inputs", i)
                state = trial.workspace(home, pid)
                _, history, ref = trial.configure(state, track, "full", i, *source)
                assert ref() == original["reference"]
                await execute(state, original["attempts"][0]["choice"])
                assert history == original["attempts"]
                record = dict(id=pid, original=original["reviews"][0]["status"])
                records.append(record)
                review = await learning_review.work_once(state, model, daily_tokens=20000)
                record.update(
                    status=review["status"], reason=review["reason"], tokens=review["tokens"]
                )
                trial.save(output, records)
                print(pid, record["original"], record["status"], record["reason"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    asyncio.run(main(parser.parse_args().folder.resolve()))
