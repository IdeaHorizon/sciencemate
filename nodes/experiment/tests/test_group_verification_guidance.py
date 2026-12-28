"""The examples sent to a model must be usable as finish verification groups."""

import asyncio
import json

import pytest

from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import get_tool, to_openai_schema
from nodes.experiment.tools import obligations, task_verification
from shared.tools.library.skill_tools import _load_skill


@pytest.mark.parametrize("field", ["agree", "when"])
def test_finish_teaches_complete_parseable_group_examples(field, monkeypatch):
    bootstrap(force=True)
    params = to_openai_schema(get_tool("finish"))["function"]["parameters"]
    assert "verification" not in params["required"]
    verification = params["properties"]["verification"]
    group = verification["items"]["properties"]
    method = group["checks"]["items"]["properties"]
    assert field not in method
    assert field in verification["description"] and "checks" in verification["description"]
    description = group[field]["description"]
    assert "{" in description
    example, _ = json.JSONDecoder().raw_decode(description[description.index("{"):])

    monkeypatch.setattr(obligations, "task_source", lambda _: "Inspect result files.")
    monkeypatch.setattr(obligations, "frozen", lambda _: [])
    plan = task_verification.prepare(None, [example])
    assert not plan.get("issues")
    assert all(check["kind"] == "file" and not check["required"] for check in plan["checks"])
    requirement, = plan["requirements"]
    if field == "agree":
        assert requirement["agree"] is True and len(requirement["check_names"]) >= 2
        assert all("json_value" in check for check in plan["checks"])
    else:
        assert requirement["condition"]["below"] == example["when"]["below"]
        assert requirement["condition"]["check_name"] not in requirement["check_names"]
        assert "command" in description


def test_loaded_scientific_skill_teaches_check_placement_and_boolean_values(tmp_path):
    bootstrap(force=True)
    loaded = asyncio.run(_load_skill(State.new("experiment", tmp_path), "scientific-results"))
    assert loaded["status"] == "success"
    body = loaded["body_markdown"]
    assert all(term in body for term in ("agree", "when", "checks", "同层"))
    assert "json_equals" in body and "布尔" in body
