"""A named handoff mirrors the child's own saved artifact, including revisions."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import shared.tools.builtin  # noqa: F401  # register shared filesystem tools
from core.project_workspace import (
    ProjectWorkspaceError,
    validate_deliverable_projection,
)
from core.state import State
from core.tool_registry import execute


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   capture_output=True, text=True)


def _worktree(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test Platform")
    _git(root, "config", "user.email", "platform@example.test")
    (root / "project.yaml").write_text("schema_version: 2\nname: Test\n", encoding="utf-8")
    for directory in ("literature", "hypothesis", "data", "experiment", "postprocess", "writing"):
        (root / directory).mkdir()
        (root / directory / "README.md").write_text(f"# {directory}\n", encoding="utf-8")
    _git(root, "add", "--all")
    _git(root, "commit", "-m", "Initialize Project")
    return root


def _literature(tmp_path: Path, contract: dict | None) -> tuple[State, Path]:
    project = _worktree(tmp_path)
    state = State.new("literature", tmp_path / "runtime",
                      project_id="project-1", project_worktree=project)
    if contract is not None:
        state.hook_state["_deliverable_projection"] = contract
    return state, project


# ── 判据（两端同一份）─────────────────────────────────────────────────────

def test_validator_accepts_root_and_own_scope(tmp_path: Path) -> None:
    project = _worktree(tmp_path)
    assert validate_deliverable_projection(
        project, "literature", "LITERATURE_REVIEW.md") == "LITERATURE_REVIEW.md"
    assert validate_deliverable_projection(
        project, "literature", "literature/REVIEW.md") == "literature/REVIEW.md"


@pytest.mark.parametrize("bad", [
    "paper/REVIEW.md",              # 别的节点的作用域
    "artifacts/x.json",               # 框架状态签名
    "literature/artifacts/x.json",    # 同上（节点内的 artifacts 命名空间）
    ".research/releases/x.md",        # 框架状态
    "project.yaml",                   # 平台管理的配置
    "../escape.md",                   # 越界
    "/tmp/abs.md",                    # 绝对路径
    "",                               # 空
])
def test_validator_rejects_everything_owned(tmp_path: Path, bad: str) -> None:
    project = _worktree(tmp_path)
    with pytest.raises(ProjectWorkspaceError):
        validate_deliverable_projection(project, "literature", bad)


# ── 落盘端：save_artifact 的必经之路上投影 ────────────────────────────────

@pytest.mark.asyncio
async def test_framework_projects_the_named_file(tmp_path: Path) -> None:
    state, project = _literature(
        tmp_path, {"artifact_type": "survey_report", "path": "LITERATURE_REVIEW.md"})
    out = await execute("save_artifact", state, artifact_type="survey_report",
                        name="wmles", content="# 综述\n\n结论。\n")
    assert out["status"] == "success", out
    assert out.get("deliverable_projected_to") == "LITERATURE_REVIEW.md"
    assert (project / "LITERATURE_REVIEW.md").read_text() == "# 综述\n\n结论。\n"


@pytest.mark.asyncio
async def test_resave_updates_the_projection(tmp_path: Path) -> None:
    state, project = _literature(
        tmp_path, {"artifact_type": "survey_report", "path": "LITERATURE_REVIEW.md"})
    await execute("save_artifact", state, artifact_type="survey_report",
                  name="wmles", content="v1\n")
    await execute("save_artifact", state, artifact_type="survey_report",
                  name="wmles", content="v2\n")
    assert (project / "LITERATURE_REVIEW.md").read_text() == "v2\n"


@pytest.mark.asyncio
async def test_other_types_do_not_project(tmp_path: Path) -> None:
    state, project = _literature(
        tmp_path, {"artifact_type": "survey_report", "path": "LITERATURE_REVIEW.md"})
    out = await execute("save_artifact", state, artifact_type="literature_index",
                        name="idx", content="{}")
    assert out["status"] == "success"
    assert "deliverable_projected_to" not in out
    assert not (project / "LITERATURE_REVIEW.md").exists()


@pytest.mark.asyncio
async def test_no_contract_means_no_projection(tmp_path: Path) -> None:
    state, project = _literature(tmp_path, None)
    out = await execute("save_artifact", state, artifact_type="survey_report",
                        name="wmles", content="# 综述\n")
    assert out["status"] == "success"
    assert not (project / "LITERATURE_REVIEW.md").exists()


@pytest.mark.asyncio
async def test_projection_failure_is_loud_not_silent(tmp_path: Path) -> None:
    """契约在派发端验过，但落盘端还要守一遍（两端可能隔了一次重派）。
    投影失败不牺牲账——success 照回，失败原因在结果里吵出来。"""
    state, project = _literature(
        tmp_path, {"artifact_type": "survey_report", "path": "paper/REVIEW.md"})
    out = await execute("save_artifact", state, artifact_type="survey_report",
                        name="wmles", content="# 综述\n")
    assert out["status"] == "success"
    assert "deliverable_projection_error" in out
    assert not (project / "paper/REVIEW.md").exists()


def _parent(tmp_path):
    from core.bootstrap import bootstrap

    bootstrap()
    state = State.new("_orchestrator", tmp_path / "runs",
                      project_id="project-1", project_worktree=_worktree(tmp_path))
    state.hook_state["_callable_nodes"] = ["*"]
    return state


@pytest.mark.asyncio
async def test_unknown_delivery_type_is_corrected_before_any_child_work(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    child = AsyncMock()
    monkeypatch.setattr("core.executor.execute_node", child)
    state = _parent(tmp_path)
    result = await execute("run_node", state, node_type="literature", task="查新",
                           deliverable={"artifact_type": "literature_review",
                                        "path": "literature/landscape.md"})
    child.assert_not_awaited()
    assert result["error_code"] == "invalid_deliverable"
    assert "survey_report" in result["available_artifact_types"]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_named_report_across_real_dispatch_and_revision(tmp_path, monkeypatch, batch):
    from core.llm import LLMResponse

    state = _parent(tmp_path)
    path = "literature/landscape.md"
    calls = [
        ("survey_report", "first"),
        ("survey_report", "revised"),
        ("literature_index", "{}"),
    ]
    requests = []

    async def chat(self, messages, **kwargs):
        tools = {t["function"]["name"]: t["function"] for t in kwargs["tools"]}
        requests.append((messages[0].content, tools))
        if not calls:
            return LLMResponse(content="done", finish_reason="stop", usage={}, tool_calls=[])
        kind, content = calls.pop(0)
        args = {"artifact_type": kind, "name": "test", "content": content}
        return LLMResponse(content="", finish_reason="tool_calls", usage={}, tool_calls=[{
            "id": f"call_{len(requests)}", "type": "function",
            "function": {"name": "save_artifact", "arguments": json.dumps(args)}}])

    monkeypatch.setattr("core.llm.LLMClient.chat", chat)
    job = {"node_type": "literature", "task": "查新",
           "deliverable": {"path": path, "artifact_type": "survey_report"}}
    if batch:
        result = (await execute("run_nodes_parallel", state, jobs=[job]))["results"][0]
    else:
        result = await execute("run_node", state, **job)

    assert result["status"] == "success", result
    system, tools = requests[0]
    assert "write_file" not in tools and "write_file" not in json.dumps(tools["save_artifact"])
    assert "没有通用文件写入权限" in system
    assert path in system and "survey_report" in system and "save_artifact" in system
    assert (state.project_worktree / path).read_bytes() == b"revised"
    assert result["deliverable_receipt"] == {
        **job["deliverable"], "artifact_id": "survey_report__test", "version": 2, "status": "saved"}


@pytest.mark.asyncio
async def test_native_evidence_tool_projects_without_a_second_save(tmp_path):
    from core.bootstrap import bootstrap

    bootstrap()
    path = "literature/lookup.json"
    state, project = _literature(
        tmp_path, {"artifact_type": "literature_evidence_package", "path": path})
    result = await execute("finalize_evidence_package", state, name="lookup",
                           queries_json=["test"], included_papers_json=[],
                           unknowns_json=["no full text"], evidence_summary="partial")
    assert result["status"] == "success", result
    assert json.loads((project / path).read_text())["evidence_summary"] == "partial"
    assert state.hook_state["_deliverable_receipt"]["artifact_id"] == result["artifact_id"]


def test_redirected_destination_leaves_saved_report_and_other_files_intact(tmp_path):
    path = "literature/review.md"
    state, project = _literature(tmp_path, {"artifact_type": "survey_report", "path": path})
    validate_deliverable_projection(project, state.node_type, path)
    original = project / "data/README.md"
    before = original.read_bytes()
    (project / path).symlink_to(original)
    result = state.save_artifact("survey_report", "review", "new report")
    assert result.get("deliverable_projection_error")
    assert state.read_artifact(result["id"])["content"] == "new report"
    assert original.read_bytes() == before


def test_forwarded_input_cannot_publish_on_behalf_of_child(tmp_path):
    from core.artifact_provenance import forwarded, produced

    path = "literature/review.md"
    state, project = _literature(tmp_path, {"artifact_type": "survey_report", "path": path})
    source = forwarded(produced("literature", "prior"),
                       via_node_type=state.node_type, via_run_id=state.run_id)
    state.save_artifact("survey_report", "prior", "old report", provenance=source)
    assert not (project / path).exists()
    assert "_deliverable_receipt" not in state.hook_state


@pytest.mark.asyncio
async def test_completed_lookup_does_not_claim_a_missing_file(tmp_path, monkeypatch):
    from core.llm import LLMResponse

    async def chat(self, messages, **kwargs):
        return LLMResponse(content="No accessible evidence.", finish_reason="stop",
                           usage={}, tool_calls=[])

    monkeypatch.setattr("core.llm.LLMClient.chat", chat)
    state = _parent(tmp_path)
    target = {"artifact_type": "survey_report", "path": "literature/landscape.md"}
    result = await execute("run_node", state, node_type="literature", task="查新",
                           deliverable=target)
    assert result["deliverable_receipt"] == {**target, "status": "not_saved"}
    assert not (state.project_worktree / target["path"]).exists()


def test_read_only_delivery_cannot_replace_a_competing_file(tmp_path, monkeypatch):
    from core.project_workspace import project_deliverable
    from core.side_effect_contract import declare_read_only

    state, root = _literature(tmp_path, None)
    declare_read_only(state)
    target = root / "literature" / "summary.txt"

    def competing_writer(state, root, path):
        assert path == target
        path.write_text("user")
        return True

    monkeypatch.setattr("core.sandbox.delivery_path_authorized", competing_writer)
    with pytest.raises(ProjectWorkspaceError, match="changed before publication"):
        project_deliverable(state, "literature/summary.txt", "agent")
    assert target.read_text() == "user"
    assert not list(target.parent.glob(".publish-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("name,outcome", [("clean.txt", "success"), ("manifest.json", "partial")])
async def test_registration_cannot_replace_present_or_previous_members(tmp_path, name, outcome):
    from nodes.data.tools.deliver import deliver_data

    root = _worktree(tmp_path)
    state = State.new("data", tmp_path / "runs", project_worktree=root)
    source = root / "data" / name
    original = b'{"score":17}\n'
    source.write_bytes(original)
    other = root / "data/another.txt"
    other.write_bytes(b"another")
    state.hook_state["_deliverable_projection"] = {
        "path": f"data/{name}", "artifact_type": "dataset",
    }
    for member in (name, other.name, name):
        result = await deliver_data(state, files=[member], summary="measurements", outcome=outcome)
        assert result["status"] == "error" and "独立路径" in result["error"]
        assert state.hook_state["_deliverable_receipt"]["status"] == "failed"
        assert source.read_bytes() == original
        archive = Path(result["files"][0]["path"])
        assert archive.read_bytes() == (root / "data" / member).read_bytes()
        assert state.read_artifact(result["artifact"]["id"])


def test_result_publication_requires_ownership_and_unchanged_previous_bytes(tmp_path):
    root = _worktree(tmp_path)
    state = State.new("experiment", tmp_path / "runs", project_worktree=root)
    path = "experiments/score.json"
    dest = root / path
    dest.parent.mkdir(exist_ok=True)
    dest.write_bytes(b'{"score":17}')
    state.hook_state["_deliverable_projection"] = {"path": path, "artifact_type": "clean_results"}

    def save(body, name="summary"):
        return state.save_artifact("clean_results", name, body,
                                   metadata={"record_kind": "experiment_delivery"})

    assert "deliverable_projection_error" in save('{"delivery":1}')
    assert dest.read_bytes() == b'{"score":17}'
    state.hook_state["_deliverable_projection"]["path"] = "experiments/report.json"
    report = dest.with_name("report.json")
    for version in (2, 3):
        body = json.dumps({"delivery": version})
        assert save(body)["deliverable_projected_to"] == "experiments/report.json"
        assert report.read_text() == body
    assert "deliverable_projection_error" in save("other", "different")
    report.write_bytes(b"local edit")
    assert "deliverable_projection_error" in save("next")
    assert report.read_bytes() == b"local edit"
