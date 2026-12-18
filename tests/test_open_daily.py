import json

import pytest

from benchmarks.open_science import daily
from core.bootstrap import bootstrap
from core.llm import LLMResponse


@pytest.mark.asyncio
async def test_dispatch_through_experiment_loop(tmp_path, monkeypatch):
    bootstrap()
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "benchmark")
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_ORG_HOME", str(tmp_path / "org"))
    pytest.importorskip("plotly")
    case = daily.cases()[0]
    out = tmp_path / "trace"
    out.mkdir()
    spec = dict(x="sepal_width", y="petal_width", direction="positive")
    plan = dict(
        question="Covary?",
        claim="Large together",
        rival="Weak",
        falsifier="Misses bound",
        spec=spec,
        probability=0.6,
    )

    class Scientist:
        usage = []

        async def chat(self, *args, **kwargs):
            i = len(self.usage)
            self.usage.append({"tokens": 42})
            usage = dict(total_tokens=42, prompt_tokens=32, completion_tokens=10)
            if i > 2:
                return LLMResponse("Done", [], "stop", usage)
            action, data = [
                ("instrument", {}),
                ("discover", dict(spec=spec)),
                ("confirm", dict(plan=plan)),
            ][i]
            call = dict(
                type="function",
                id=f"test-{i}",
                function=dict(
                    name="research_learning",
                    arguments=json.dumps(dict(operation=action, science=data)),
                ),
            )
            return LLMResponse(None, [call], "tool_calls", usage)

    entry = await daily.one(tmp_path, out, case, "cold", 1, [], lambda path: Scientist())
    assert entry["status"] != "error", entry
    assert entry["session"]["finding"], entry["trace"][-6:]
    assert entry["session"]["finding"]["forecast"] == 0.6
    assert entry["report"]
    assert not entry["session"]["reviewed"]
