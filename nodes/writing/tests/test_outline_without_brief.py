"""Actual outline persistence without creating an administrative prerequisite."""
import asyncio
import copy

from core.tool_registry import execute
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools.w_brief import load_outline
from nodes.writing.tools.w_common import paper_dir, read_yaml


def test_fixture_outline_saves_via_registered_tool_without_a_brief(tmp_path):
    state = _state(tmp_path)
    root = paper_dir(state)
    outline = read_yaml(root / "outline.yaml")
    (root / "brief.yaml").unlink()
    (root / "outline.yaml").unlink()
    before = {p.name: p.read_bytes() for p in (root / "manuscript/sections").glob("*.tex")}
    expected_parts = [row["id"] for row in outline["parts"]]
    result = asyncio.run(execute("write_outline", state, outline=copy.deepcopy(outline)))
    assert result["status"] in {"success", "success_with_issues"}, result
    assert not (root / "brief.yaml").exists()
    assert result["parts"] == expected_parts
    assert load_outline(state)["parts"] == outline["parts"]
    assert not any("体裁" in issue for issue in result["issues"])
    assert set(result["section_paths"]) == set(expected_parts)
    # Saving a plan does not silently create or rewrite any manuscript section.
    assert {p.name: p.read_bytes() for p in (root / "manuscript/sections").glob("*.tex")} == before


def test_no_brief_does_not_remove_safe_section_path_filter(tmp_path):
    state = _state(tmp_path)
    root = paper_dir(state)
    (root / "brief.yaml").unlink()
    result = asyncio.run(execute("write_outline", state, outline={"parts": [
        {"id": "../../outside", "claims": []}, {"id": "actual_argument", "claims": []}]}))
    assert result["status"] == "success_with_issues", result
    assert set(result["section_paths"]) == {"actual_argument"}
    assert not (root / "brief.yaml").exists()
    assert not (state.project_worktree.parent / "outside.tex").exists()
