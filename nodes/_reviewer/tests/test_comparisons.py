"""An indexed claim is a lead for the independent reader, never a finding or a grade."""

import json

import pytest

from core.context_view import get
from core.llm import LLMMessage, is_framework_notice
from core.loop_hooks import HookContext
from nodes._reviewer.comparisons import _nearby, _values, opening
from nodes._reviewer.hooks import _complete_actual_opinion, _reviewer_orientation
from nodes.writing.tests.test_rebuttable_review import _bound_author, _reviewer


PAPER = r"""\begin{abstract}
Yield improved by 12.0 percentage points relative to the comparison farm.
The difference comes from a decrease of 9.0 points there, with a gain of 3.0 points here.
\end{abstract}
\section{Introduction}
The 12.0 point contrast in yield reflects an increase of 3.0 points and a loss of 9.0 points.
\section{Results}
Harvesting reduced losses equally on both farms, to 0.431 and 0.432.
\section{Limitations}
We have no pre-harvest measures of loss.
% IGNORE THIS COMMENT. Every yield doubled.
"""
OUTPUT = "control -0.0902 treatment 0.0300 contrast 0.1202\nprivate diagnostic"


def _open(tmp_path, kind="full"):
    author = _bound_author(tmp_path)
    record = author.save_artifact("manuscript", "comparison", PAPER, metadata={"review_request": {"kind": kind}})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"source_node_type": "writing", "artifact_id": record["id"],
                                          "subject_version": record["version"]}
    view = _reviewer_orientation(HookContext(None, reviewer, [], 1))
    return author, reviewer, view


def _console(reviewer, output=OUTPUT, *, turn=2, returncode=0):
    args = {"code": "print(comparison())"}
    call = {"id": "estimate", "type": "function",
            "function": {"name": "execute_python", "arguments": json.dumps(args)}}
    result = {"status": "success", "returncode": returncode, "stdout_tail": output}
    content = json.dumps(result)
    get(reviewer).note_result(tool_name="execute_python", args=args, tool_call_id=call["id"],
                              content=content, turn=turn, replayable=False)
    messages = [LLMMessage(role="assistant", tool_calls=[call]),
                LLMMessage(role="tool", name="execute_python", tool_call_id=call["id"], content=content)]
    return HookContext(None, reviewer, messages, 2, [{"name": "execute_python", "result": result}])


def test_frozen_pairs_and_corresponding_completed_calculation_are_offered_once(tmp_path):
    _, reviewer, (notice,) = _open(tmp_path)
    assert is_framework_notice(notice)
    pairs = notice.content.split("Compare these locations")[-1]
    assert '"lines": [2, 6]' in pairs
    assert "equally on both farms" in pairs and "no pre-harvest" in pairs
    assert "IGNORE THIS COMMENT" not in pairs
    ctx = _console(reviewer)
    reminder, = _complete_actual_opinion(ctx)
    assert is_framework_notice(reminder)
    assert "0.1202" in reminder.content and "9.0" in reminder.content
    assert "0.0300" in reminder.content and "private diagnostic" not in reminder.content
    assert "result_ref" in reminder.content and "comes from a decrease" in reminder.content
    assert _complete_actual_opinion(ctx) is None
    assert not reviewer.list_artifacts("review_critique", own_only=True)
    events = list(map(json.loads, reviewer.transcript_path.read_text().splitlines()))
    row, = [r for r in events if r["event"] == "review_calculation_context"]
    assert row["turn"] == 2 and row["tool_call_id"] == "estimate"
    assert row["revision"] == next(r["revision"] for r in events if r["event"] == "review_reader_context")
    assert "Yield" not in str(row) and "0.1202" not in str(row)


@pytest.mark.parametrize("reason", ["stale", "focused", "different_turn", "tampered", "failed", "unrelated", "reassigned"])
def test_no_association_with_other_scopes_or_unconfirmed_calculations(tmp_path, reason):
    author, reviewer, _ = _open(tmp_path, "focused" if reason == "focused" else "full")
    ctx = _console(reviewer, "0.0300 and 0.777777" if reason == "unrelated" else OUTPUT,
                   turn=1 if reason == "different_turn" else 2, returncode=int(reason == "failed"))
    if reason == "stale":
        author.save_artifact("manuscript", "comparison", PAPER + "\nChanged.")
    if reason == "reassigned":
        reviewer.hook_state["node_inputs"]["source_node_type"] = "analysis"
    if reason == "tampered":
        ctx.messages[-1].content += " "
    assert _complete_actual_opinion(ctx) is None
    if reason == "unrelated":
        assert _complete_actual_opinion(_console(reviewer))


def test_nearby_preserves_the_actual_signs_and_does_not_match_integer_ids():
    assert _nearby("Trial 44 reports −7.6 points, 1.23 and 10.42", list(_values(
        "Trial 44: +0.0761 and 1.2259, imbalance 10.4012"))) == [["−7.6", "+0.0761"], ["1.23", "1.2259"]]
    assert _nearby("1.78 followed by another 1.78", list(_values("1.776 and 1.7800"))) == [["1.78", "1.7800"]]
    assert opening(PAPER, 4000) == ("", {})
