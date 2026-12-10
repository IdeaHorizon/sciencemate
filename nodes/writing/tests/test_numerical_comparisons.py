"""Comparison navigation on real files and native Analysis/author/reviewer records."""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from core.loop_hooks import HookContext
from core.state import State
from nodes.writing.hooks import _current_working_context
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tools import w_deliver, w_referee
from nodes.writing.tools.w_claims import read_claim_context
from nodes.writing.tools.w_common import manuscript_dir
from nodes.writing.tools.w_comparison_evidence import _table_match, _weights


def _deposit(author, vector):
    analysis = State.new("analysis", author.root.parent, project_id=author.project_id, session_id=author.session_id,
                         project_worktree=author.project_worktree)
    analysis.append_transcript("run_start", node_type="analysis", parent_run_id=author.run_id)
    src = author.project_worktree / "plan"
    src.mkdir(exist_ok=True)
    errors, report = src / "fit.json", src / "comparison.md"
    errors.write_text(json.dumps({"sensors": {"standard_error": vector, "weighting": "inverse_variance"}}))
    # Different metric shares the endpoint; treatment rows appear before the baseline.
    report.write_text("| setting | mean yield | flux |\n|---|---|---|\n| adjusted | 18 | 18 |\n"
                      "| baseline | 14 | 7 |\n\n> The mean yield moves from 12 to 18.\n")
    refs = [{"path": str(f), "status": "available", "sha256": hashlib.sha256(f.read_bytes()).hexdigest()}
            for f in (errors, report)]
    analysis.save_artifact("analysis_report", "sensor_assessment", "Compare the reported error scale and yield.",
        metadata={"record": "scientific_assessment", "parent_run_id": author.run_id,
                  "session_id": author.session_id, "evidence_observations": refs})
    return errors


def test_native_edit_and_pinned_review_keep_keyed_relations_and_the_correct_baseline(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    author.session_id = "sensorrun"
    fragment = manuscript_dir(author) / "sections/results.tex"
    fragment.write_text(r"""\section{Results}

Elm has 36 times the weight of the next-heaviest sensor, with standard error 0.08.

Mean yield moved from 12 to 18.

\begin{table}\begin{tabular}{ccc}
standard error & sensor & shift \\
0.65 & Ash & evening \\
0.3 & Elm & evening \\
0.2 & Oak & morning \\
0.1 & Elm & morning \\
0.6 & Ash & morning \\
0.5 & Oak & evening \\
\end{tabular}\end{table}
""")
    errors = _deposit(author, {"Oak": 0.2, "Ash": 0.6, "Elm": 0.1})
    full = read_claim_context(author)["numerical_comparisons"]
    hook = _current_working_context(HookContext(SimpleNamespace(), author, [], 1)).content
    assert 'next_heaviest_denominators' in hook and 'reported_baseline' in hook
    weights = full["evidence"][0]["inverse_variance_candidates"][0]
    assert weights["numerator"] == "Elm" and weights["next_heaviest_denominators"] == ["Oak"]
    assert [(r["denominator"], float(r["weight_ratio"])) for r in weights["ratios"]] == [("Oak", 4), ("Ash", 36)]
    table, = weights["table_matches"]
    assert table["shared_columns"] == {"shift": "morning"}
    assert {r[1]: r[0] for r in table["rows"]} == {"Oak": "0.2", "Ash": "0.6", "Elm": "0.1"}
    baseline, = full["evidence"][1]["reported_baseline_tables"][0]["endpoint_candidates"]
    assert (baseline["metric_column"], baseline["manuscript_from"], baseline["reported_baseline"],
            baseline["candidate_treatment"], baseline["reported_change_end_minus_baseline"]) == ("mean yield", "12", "14", "adjusted", "4")

    async def capture_subject(state, attempt):
        return attempt["subject_artifact_id"]
    monkeypatch.setattr(w_referee, "_dispatch_review_attempt", capture_subject)
    snapshot = asyncio.run(w_referee._referee_review(author))
    saved = asyncio.run(w_deliver._submit_manuscript(author, quality_status="draft"))
    assert saved["status"] == "success", saved
    fragment.write_text(fragment.read_text().replace("36 times", "4 times"))
    errors.write_text('{"sensors":{"standard_error":{"Elm":7}}}')
    current = read_claim_context(author)["numerical_comparisons"]
    assert current["read_gaps"] and not any("inverse_variance_candidates" in v for v in current["evidence"])
    for subject in (snapshot, saved["artifact"]["id"]):
        reviewer = State.new("_reviewer", author.root.parent, project_id=author.project_id,
                             session_id=author.session_id, project_worktree=author.project_worktree)
        rec = author.read_artifact(subject)
        reviewer.hook_state["node_inputs"] = {"artifact_id": subject, "source_node_type": "_project",
            "project_review_assignment": {"artifact_id": subject, "version": rec["version"], "content_hash": rec["content_hash"]}}
        frozen = read_claim_context(reviewer)["numerical_comparisons"]
        assert frozen == full and "36 times" in str(frozen["passages"])
        reviewer.hook_state["node_inputs"]["project_review_assignment"]["content_hash"] = "different"
        assert "numerical_comparisons" not in read_claim_context(reviewer)


@pytest.mark.parametrize("vector", [{"N": 0, "S": 2}, {"1": 3, "1.0": 1}, {"a": 2}, {"p": None, "q": 1}])
def test_missing_invalid_or_indistinct_errors_leave_ratios_open(vector):
    check = _weights(("uncertainties",), vector, [])
    assert "limitation" in check and "ratios" not in check


def test_ambiguous_strata_and_ties_do_not_supply_a_unique_comparator():
    table = [({}, ["stratum", "object", "se"], [
        ["east", "a", "1"], ["west", "a", "2"], ["east", "b", "2"], ["west", "b", "1"]])]
    assert _table_match({"a": 1, "b": 1}, table) == ([], 0)
    unknown = _weights(("se",), {"a": 1, "b": 2}, table)
    assert "ratios" not in unknown and "unverified" in unknown["limitation"]
    tied = _weights(("se",), {"a": 1, "b": 1, "c": 2}, table, {"field": "weighting", "value": "inverse_variance"})
    assert tied["largest_weight_objects"] == ["a", "b"] and "numerator" not in tied


def test_reported_standard_errors_need_a_located_weight_definition():
    from nodes.writing.tools.w_comparison_evidence import _weight_definition
    origin = {"path": "plan/study.py", "sha256": "source bytes"}
    script = ('w = {T: 1.0 / sig[T] ** 2 for T in WINDOW}\n'
              'res = {"sigma": sig}\nwith open("c3_c5.json", "w") as f: pass\n')
    seen = _weight_definition([(origin, script)], "c3_c5.json", "sigma", None)
    assert seen["line"] == 1 and seen["path"] == origin["path"]
    assert _weight_definition([(origin, script)], "unrelated.json", "sigma", None) is None
    assert _weight_definition([(origin, script)], "c3_c5.json", "missing_field", None) is None
    assert _weight_definition([(origin, script)], "c3_c5.json", "sigma", "sample_size") is None
    reader = script.replace('"w") as f', '"r") as f')
    assert _weight_definition([(origin, reader)], "c3_c5.json", "sigma", None) is None
    other_scope = script.replace('res =', 'def different_fit():\n    res =')
    assert _weight_definition([(origin, other_scope)], "c3_c5.json", "sigma", None) is None
    actual = _weights(("c3", "sigma"), {"2.24": .0014, "2.26": .0077, "2.28": .0122, "2.3": .0175}, [], seen)
    assert actual["next_heaviest_denominators"] == ["2.26"]
    assert {r["denominator"]: round(float(r["weight_ratio"]), 2) for r in actual["ratios"]} == {
        "2.26": 30.25, "2.28": 75.94, "2.3": 156.25}
