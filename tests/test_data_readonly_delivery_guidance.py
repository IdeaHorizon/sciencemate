"""Direct inspection has no publication ritual; requested delivery remains a real writer."""
import asyncio
import hashlib
from types import SimpleNamespace
from core.bootstrap import bootstrap
from core.context_engine import build_messages
from core.loader import load_harness
from core.skill_registry import get_skill
from core.tool_registry import get_tool,execute
from nodes.data.tools.deliver import _report_missing_delivery
from tests.test_data_ordinary_service import _state


def test_actual_data_prompt_allows_direct_readonly_answer_and_discloses_delivery_writes(tmp_path):
    bootstrap();state=_state(tmp_path);h=load_harness("data")
    prompt="\n".join(m.content or "" for m in build_messages(h,state,
        {"spec":"Inspect the existing sources only; do not create files or a dataset."}))
    assert "answer directly" in prompt and "do not call deliver_data" in prompt
    assert "no new files or dataset records" in prompt
    assert "copies supplied files" in prompt and "manifest plus a dataset record" in prompt
    assert "no delivery registration is required" in prompt


def test_model_visible_delivery_tool_explains_its_actual_persistent_effects():
    bootstrap();tool=get_tool("deliver_data")
    assert "writes manifest.json plus a dataset record" in tool.description
    assert "not a link-only return" in tool.description
    assert "answer directly and do not call" in tool.description
    assert "passing original inputs creates copies" in tool.parameters_schema["properties"]["files"]["description"]


def test_active_data_skill_does_not_restore_delivery_as_a_finish_requirement(tmp_path):
    bootstrap();state=_state(tmp_path)
    loaded=asyncio.run(execute("load_skill",state,name="ai4s_scientific_preprocessing"))
    assert loaded["status"]=="success",loaded
    body=loaded["body_markdown"]
    assert "may finish with a direct answer" in body
    assert "do not call deliver_data" in body and "no registration is required" in body
    assert "creates persistent outputs" in body and "manifest is written" in body


def test_actual_end_observation_does_not_copy_sources_or_mint_dataset_records(tmp_path):
    bootstrap();state=_state(tmp_path)
    source=state.project_worktree/"sources"/"existing.csv";source.parent.mkdir(exist_ok=True)
    source.write_text("x,y\n1,2\n")
    def inventory():
        return {str(p.relative_to(state.project_worktree)):hashlib.sha256(p.read_bytes()).hexdigest()
                for p in state.project_worktree.rglob("*") if p.is_file() and ".git" not in p.parts}
    before=inventory();assert not state.list_artifacts(own_only=True)
    assert asyncio.run(_report_missing_delivery(SimpleNamespace(state=state),{})) is None
    assert inventory()==before and not state.list_artifacts(own_only=True)
    assert "data_delivery" not in state.hook_state and state.hook_state["data_delivery_observation"]["registered"] is False
    assert not state.hook_state.get("blockers")
