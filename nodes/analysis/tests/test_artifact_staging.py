"""Plan drafts, workflow diagnostics and publication are independent actions."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from core import paths
from core.ledger import sha256_text
from core.loader import load_harness
from core.loop_hooks import get_loop_hook
from core.state import State
from core.tool_registry import execute
from nodes.analysis import hooks  # noqa: F401 - register legacy profile hooks
from nodes.analysis.tests.test_output_validator import _minimal_research_plan


@pytest.fixture
def state(tmp_path: Path) -> State:
    load_harness("analysis")
    return State.new(node_type="analysis", base_dir=tmp_path)


def test_legacy_audit_cannot_publish_or_replace_a_new_draft(state):
    old_plan = _minimal_research_plan()
    old = state.save_artifact("research_plan", "Research_Plan", old_plan)
    new_text = old_plan + "\nA new matched control.\n"
    staged = asyncio.run(execute("stage_analysis_draft", state, artifact_type="research_plan", content=new_text))
    for content in ("", old_plan):
        result = asyncio.run(execute("audit_computational_workflow", state, content=content,
                                     plan_name="Research_Plan", auto_save=True))
        assert result["status"] == ("error" if not content else "success")
        assert not result["auto_saved"]
    assert len(state.artifact_versions(old["id"])) == 1
    assert paths.analysis_drafts_dir(state).joinpath("research_plan.md").read_text() == new_text
    assert staged["sha256"] == sha256_text(new_text)


def test_public_targeted_check_can_repeat_without_publishing(state):
    body = _minimal_research_plan()
    staged = asyncio.run(execute("stage_analysis_draft", state, artifact_type="research_plan", content=body))
    again = asyncio.run(execute("stage_analysis_draft", state, artifact_type="research_plan", content=body))
    assert again["draft_status"] == "reused"
    assert again["staged_file"] == staged["staged_file"]
    for _ in range(2):
        result = asyncio.run(execute("validate_analysis_outputs", state,
                                     workflow_source={"draft_path": staged["staged_file"]}))
        assert result["status"] == "success" and result["passed"]
        assert result["subject"]["sha256"] == staged["sha256"]
        assert result["results"][0]["task_rows_audited"] > 0
        assert result["artifact_id"] is None
    assert state.list_artifacts("research_plan") == []
    assert state.list_artifacts("analysis_output_validation") == []
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    assert sum(row["event"] == "plan_draft_saved" for row in events) == 1


def test_historical_published_plan_and_edited_draft_audit_different_bytes(state):
    body = _minimal_research_plan()
    first = state.save_artifact("research_plan", "Research_Plan", body)
    changed = body + "\nRevised causal question.\n"
    state.save_artifact("research_plan", "Research_Plan", changed)
    selector = {"artifact_id": first["id"], "artifact_version": first["version"]}
    observed = asyncio.run(execute("validate_analysis_outputs", state, workflow_source=selector))
    assert observed["subject"] == {"kind": "published_plan", **selector, "sha256": sha256_text(body)}
    assert state.read_artifact(first["id"])["content_hash"] == sha256_text(changed)
    bad = asyncio.run(execute("validate_analysis_outputs", state,
                              workflow_source={**selector, "content": "ambiguous"}))
    assert bad["status"] == "error"


def test_staged_bytes_and_old_audit_checkpoints_stay_unpublished(state):
    plan = _minimal_research_plan()
    state.hook_state["last_audited_research_plan"] = plan
    state.append_transcript("tool_call", name="audit_computational_workflow",
                            args={"content": plan, "auto_save": True})
    state.append_transcript("tool_result", name="audit_computational_workflow",
                            result_preview={"passed": True})
    asyncio.run(execute("stage_analysis_draft", state, artifact_type="research_plan", content=plan))
    assert get_loop_hook("artifact_recovery").on_end is None
    assert state.list_artifacts("research_plan") == []


@pytest.mark.parametrize("source", [{}, {"draft_path": "missing-plan.md"},
                                    {"artifact_id": "research_plan__missing", "artifact_version": 1},
                                    {"content": "\n "}])
def test_missing_subject_is_an_error_without_publishing(state, source):
    result = asyncio.run(execute("validate_analysis_outputs", state, workflow_source=source))
    assert result["status"] == "error"
    assert state.list_artifacts("research_plan") == []



def test_multiple_plan_checks_inspect_exact_draft_and_preserve_all_conflicts(state):
    table = ("| Step | 任务 | prerequisites | key_params | outputs |\n|---|---|---|---|---|\n"
             "| S1 | clean | — | fixed sample | data |\n"
             "| S2 | analyze | S1(fail) | paired comparison | results |\n"
             "| S3 | report | S1 | full results | report |\n")
    graph = "```mermaid\nflowchart TD\nS1 --> S2\nS2 --> S3\n```\n"
    result = asyncio.run(execute("validate_analysis_outputs", state,
                                 checks=["computational_workflow_coherence", "research_plan_complete",
                                         "threshold_grounding", "resource_feasibility"],
                                 workflow_source={"content": graph + table}))
    assert result["status"] == "success" and result["subject"]["sha256"] == sha256_text(graph + table)
    row = result["results"][0]
    assert row["task_rows_audited"] == 3
    assert any("S1 --> S3" in issue["message"] for issue in row["issues"])
    assert any("S2 --> S3" in issue["message"] for issue in row["issues"])
    assert result["failed_checks"] == ["computational_workflow_coherence", "research_plan_complete"]
    assert not state.list_artifacts("research_plan")


def test_narrative_is_unverified_and_a_table_alone_exposes_a_real_cycle(state):
    r = asyncio.run(execute("validate_analysis_outputs", state, workflow_source={
        "content": "We will compare three blinded replicates and retain failed measurements."}))
    assert r["passed"] is None and r["unverified_checks"] == ["computational_workflow_coherence"]
    assert not r["failed_checks"]
    assert not r["artifact_id"]
    cycle = ("| Step | 任务 | 前置 | 参数 | 产出 |\n|---|---|---|---|---|\n"
             "| S1 | prepare | S2 | fixed samples | dataset |\n"
             "| S2 | compare | S1 | paired testing | dataset |\n")
    result = asyncio.run(execute("validate_analysis_outputs", state, workflow_source={"content": cycle}))
    assert result["passed"] is False and result["results"][0]["task_rows_audited"] == 2
    assert "循环" in result["results"][0]["reasoning"]


def test_presentation_conditional_and_grouped_dependencies_do_not_invent_missing_steps(state):
    table = ("| Step | task | prerequisites | parameters | outputs |\n|---|---|---|---|---|\n"
             "| **S0** | setup | — | fixed sizes | samples |\n"
             "| _S2_ | measure | `S0` | single CPU | metric |\n"
             "| S3 | retry | **S2** fail | fixed seeds | metric |\n"
             "| S8b–S12b | control | S2 | same measurements | results |\n"
             "| S13 | compare | S9b, S10b | fixed rule | report |\n")
    checks = ["research_plan_complete", "computational_workflow_coherence"]
    def observe(text):
        return asyncio.run(execute("validate_analysis_outputs", state, checks=checks,
                                   workflow_source={"content": text}))

    r = observe(table)
    assert r["unverified_checks"] == checks and not r["failed_checks"]
    assert r["results"][0]["grouped_steps"] == ["S8b–S12b"]
    assert "S2 fail" not in r["results"][0]["reasoning"]

    broken = observe(table.replace("S9b, S10b", "S7b, S10b"))
    assert broken["failed_checks"] == checks
    assert "S7b" in broken["results"][0]["reasoning"]
    assert "S10b" not in broken["results"][0]["reasoning"]
    ungrouped = table.replace("S8b–S12b", "S8b").replace("S9b, S10b", "S8b")
    assert observe(ungrouped)["passed"] is True
    assert not state.list_artifacts("research_plan")


@pytest.mark.parametrize("name", ["computational_workflow_coherence", "research_plan_complete"])
def test_direct_text_edges_and_unreadable_layout_have_separate_receipts(state, name):
    table = ("| Step | Task | Prerequisites | Outputs |\n|---|---|---|---|\n"
             "| acquire | collect | — | records |\n| check | inspect | acquire | QC |\n"
             "| infer | fit | check | estimates |\n| share | publish | infer | report |\n")
    drawing = "```text\nacquire ──> check → share\n  │conditional\n  └──> infer\n```\n"
    result = asyncio.run(execute("validate_analysis_outputs", state, checks=[name],
                                 workflow_source={"content": drawing + table}))
    row = result["results"][0]
    assert row["passed"] is False
    assert "check → share" in row["reasoning"]
    assert "unverified" in row["reasoning"]
    diagram = row["text_diagrams"][0]
    assert set(map(tuple, diagram["checked_edges"])) == {("acquire", "check"), ("check", "share")}
    assert diagram["unverified_lines"] == [3, 4]
    assert ["infer", "share"] in list(map(list, diagram["table_edges_not_verified"]))


def test_partial_diagram_scope_is_preserved_on_both_public_checks(state):
    table = ("| Step | Task | Prerequisites | Outputs |\n|---|---|---|---|\n"
             "| fetch-x | retrieve | — | records |\n| QC_2 | inspect | fetch-x | quality data |\n"
             "| 汇总 | summarize | QC_2 | results |\n")
    for drawing in ["~~~ascii\nfetch-x -> QC_2\n  │\n  └─ accepted records\n~~~\n",
                    "```dot\ndigraph G { a -> b }\n```\n",
                    "```text\nunknownA -> unknownB\n```\n",
                    "fetch-x -> QC_2\n",
                    "```diagram\nfetch-x, QC_2 -> QC_2, 汇总\n```\n"]:
        result = asyncio.run(execute("validate_analysis_outputs", state,
                                     checks=["computational_workflow_coherence", "research_plan_complete"],
                                     workflow_source={"content": drawing + table}))
        assert result["passed"] is None and not result["failed_checks"]
        assert all(not row["text_diagrams"][0]["fully_compared"] for row in result["results"])

    drawing = "```python\nvalue = '汇总 -> fetch-x'\n```\n\nfetch-x -> QC_2 → 汇总\n"
    result = asyncio.run(execute("validate_analysis_outputs", state,
                                 workflow_source={"content": drawing + table}))
    assert result["passed"] is True
    diagrams = result["results"][0]["text_diagrams"]
    assert len(diagrams) == 1 and diagrams[0]["fully_compared"]


def test_named_plan_checks_verify_same_bytes_across_sources_and_report_scope(state):
    from core.project_workspace import working_directory

    state.hook_state["node_inputs"] = {"return_artifact": "analysis_report"}
    state.hook_state["research_goal_parsed"] = {"must_cover_themes": ["optical absorption"]}
    report_path = working_directory(state) / "analysis-report.md"
    report_body = "The optical absorption follows the recorded calibration spectrum."
    report_path.write_text(report_body, encoding="utf-8")
    plan = "Compare the warm versus cold spectra; use the same calibrant for both."
    published = state.save_artifact("research_plan", "optics", plan)
    staged = asyncio.run(execute("stage_analysis_draft", state, artifact_type="research_plan", content=plan))
    checks = ["comparison_protocol_complete", "user_goal_coverage"]
    selectors = [{}, {"workflow_source": {"artifact_id": published["id"], "artifact_version": 1}},
                 {"workflow_source": {"draft_path": staged["staged_file"]}}]
    for selector in selectors:
        result = asyncio.run(execute("validate_analysis_outputs", state, checks=checks, save_report=False,
                                     coverage_report_path=str(report_path), **selector))
        assert result["status"] == "success"
        plan_row, report_row = result["results"]
        assert plan_row["passed"] is None and plan_row["subject"]["sha256"] == sha256_text(plan)
        assert report_row["passed"] is True and report_row["subject"]["sha256"] == sha256_text(report_body)
        assert result["failed_checks"] == []
    assert len(state.artifact_versions(published["id"])) == 1


def test_published_reassessment_does_not_reopen_plan_diagnostics_by_default(state):
    plan = "Compare the warm versus cold spectra using paired observations."
    state.save_artifact("research_plan", "optics", plan)
    state.save_artifact("analysis_report", "reassessment", "The experiment resolved the calibration error.",
                        metadata={"record": "scientific_assessment"})
    observed = asyncio.run(execute("validate_analysis_outputs", state, save_report=False))
    assert not {row["name"] for row in observed["results"]} & {
        "comparison_protocol_complete", "cost_instrumentation", "resource_feasibility", "definition_fidelity", "user_goal_coverage",
    }
    assert not state.list_artifacts("analysis_output_validation")
    observed = asyncio.run(execute("validate_analysis_outputs", state, checks=["comparison_protocol_complete"],
                                   save_report=False))
    assert observed["unverified_checks"] == ["comparison_protocol_complete"]
    assert "科学复判已登记" in observed["message"]


def test_specific_unit_definitions_do_not_require_an_approval_phrase():
    from nodes.analysis.tools.comparison_protocol import assess_comparison_protocol, extract_comparison_protocol

    text = """Paired spectroscopy: surface versus core.
- `common_sample`: the two spectra on each of eighty retained chips
- **common_denominator**: per square millimetre of masked area in each chip
- `comparable_ops`: the same two reference peaks at every temperature
- env_failure_policy: retain failed readings in the corresponding loss table
- `unified_definitions`: q = 4π sin(θ)/λ in both arms; λ is recorded in Å.
- `unified_definitions`: r = I₁/I₂ in every replicate; both peaks use calibrated areas.
"""
    protocol = extract_comparison_protocol(text)
    assert "4π" in protocol["unified_definitions"] and "I₁/I₂" in protocol["unified_definitions"]
    result = assess_comparison_protocol(plan=text)
    assert result["passed"] is True
    assert "does not verify" in result["reason"]

def test_plan_assignment_implicit_and_explicit_subject_use_identical_default(state):
    state.hook_state["node_inputs"] = {"return_artifact": "research_plan"}
    original = _minimal_research_plan()
    published = state.save_artifact("research_plan", "plan", original)
    implicit = asyncio.run(execute("validate_analysis_outputs", state))
    explicit = asyncio.run(execute("validate_analysis_outputs", state, workflow_source={
        "artifact_id": published["id"], "artifact_version": 1}))
    assert implicit["artifact_id"] is None and explicit["artifact_id"] is None
    assert not state.list_artifacts("analysis_output_validation")
    assert implicit["subject"] == explicit["subject"]
    assert implicit["results"] == explicit["results"]
    assert [row["name"] for row in implicit["results"]] == ["computational_workflow_coherence"]


def test_definition_check_uses_the_selected_plan_when_no_protocol_was_requested(state):
    state.hook_state["node_inputs"] = {"locked_taxonomy": [
        {"label": "site risk", "definition": "probability of failure at a single site"},
        {"label": "system odds", "definition": "probability of failure divided by probability of success"},
    ]}
    body = "site risk: probability of failure at a single site\nsystem odds: probability of failure divided by probability of success"
    def observe(source):
        return asyncio.run(execute("validate_analysis_outputs", state, checks=["definition_fidelity"],
                                   workflow_source={"content": source}))["results"][0]

    assert observe(body)["passed"] is True
    assert observe(body.replace("system odds", "system risk"))["passed"] is False
    assert not state.list_artifacts("pre_registration")


def test_default_plan_audit_retains_requested_cost_check_and_locked_labels_after_assessment(state):
    from nodes.analysis.tests.test_cost_instrumentation import _INSTRUMENTATION

    state.hook_state["node_inputs"] = {
        "return_artifact": "research_plan", "require_cost_instrumentation": True,
        "locked_taxonomy": ["surface flux", "interior flux"],
    }
    body = _minimal_research_plan() + "\n" + _INSTRUMENTATION.replace("挂接 workflow Step ID：S1,", "挂接 workflow Step ID：S99,")
    pub = state.save_artifact("research_plan", "adopted", body)
    state.save_artifact("analysis_report", "reassessment", "The new observations have been evaluated.",
                        metadata={"record": "scientific_assessment"})
    for target in [{}, {"workflow_source": {"artifact_id": pub["id"], "artifact_version": 1}},
                   {"workflow_source": {"content": body}}]:
        observed = asyncio.run(execute("validate_analysis_outputs", state, **target))
        rows = {row["name"]: row for row in observed["results"]}
        assert observed["passed"] is False
        assert set(observed["failed_checks"]) == {"definition_fidelity", "cost_instrumentation"}
        assert "S99" in rows["cost_instrumentation"]["reasoning"]
        assert set(rows["definition_fidelity"]["missing_labels"]) == {"surface flux", "interior flux"}
        assert "resource_feasibility" not in rows and "comparison_protocol_complete" not in rows
    named = asyncio.run(execute("validate_analysis_outputs", state, checks=["computational_workflow_coherence"]))
    assert [row["name"] for row in named["results"]] == ["computational_workflow_coherence"]


def test_report_assignment_with_named_goals_keeps_coverage_after_reassessment(state):
    state.hook_state["node_inputs"] = {"return_artifact": "analysis_report", "must_cover_themes": ["permeability", "retention"]}
    report = state.save_artifact("analysis_report", "reassessment", "Measured permeability declined.",
                                 metadata={"record": "scientific_assessment"})
    state.save_artifact("research_plan", "old plan", "We will investigate retention and permeability.")
    observed = asyncio.run(execute("validate_analysis_outputs", state, save_report=False))
    rows = {row["name"]: row for row in observed["results"]}
    assert observed["failed_checks"] == ["user_goal_coverage"]
    assert rows["user_goal_coverage"]["subject"]["artifact_id"] == report["id"]
    assert rows["user_goal_coverage"]["missing_in_report"] == ["retention"]
    assert "comparison_protocol_complete" not in rows


def test_taxonomy_definitions_bind_to_their_own_label(state):
    risk = "the marginal probability of failure in one sample"
    odds = "failure probability divided by success probability"
    state.hook_state["node_inputs"] = {"locked_taxonomy": [
        {"label": "site risk", "definition": risk}, {"label": "system odds", "definition": odds},
    ]}

    def observe(text):
        return asyncio.run(execute("validate_analysis_outputs", state, checks=["definition_fidelity"],
                                   workflow_source={"content": text}))["results"][0]

    assert observe(f"site risk means {risk}.\nsystem odds is defined as {odds}.")["passed"] is True
    swapped = f"| Definition | Term |\n|---|---|\n| {odds} | site risk |\n| {risk} | system odds |"
    observed = observe(swapped)
    assert observed["passed"] is False
    assert set(observed["conflicting_definitions"]) == {"site risk", "system odds"}
    assert all(row["conflicting_definitions"] for row in observed["per_entry"])
    ambiguous = f"We discuss site risk and system odds. Consider {odds} or {risk}."
    assert observe(ambiguous)["passed"] is None
    assert observe(ambiguous.replace("site risk", "offsite risk"))["missing_labels"] == ["site risk"]
    # An earlier correct protocol cannot hide a contradictory binding in the plan.
    state.save_artifact("pre_registration", "prospective", f"site risk: {risk}\nsystem odds: {odds}")
    assert observe(swapped)["passed"] is False
