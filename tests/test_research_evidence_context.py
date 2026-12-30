"""Host validates the model's citations and controls the worker projection."""

import json

import pytest

from core.workspace_routing import _cited_reply, scope_notice

EXCERPTS = [dict(source="S1", content="重采样 713"), dict(source="S2", content="种子 173")]
A = dict(source="S1", quote="713")
B = dict(source="S2", quote="173")


def test_evidence_spans_are_source_bound_and_unicode_safe():
    raw = json.dumps(dict(answer="Q71 713, Q17 173", citations=[B, A]))
    result = _cited_reply(raw, EXCERPTS)
    assert result["decision"] == dict(action="reply", text="Q71 713, Q17 173")
    assert result["citations"] == [
        dict(source="S2", start=3, end=6),
        dict(source="S1", start=4, end=7),
    ]


@pytest.mark.parametrize(
    "citations",
    [
        [],
        [A],
        [A, A],
        [dict(A, quote="173"), B],
        [A, dict(B, quote="")],
        [A, dict(B, source="S3")],
        [A, dict(B, workspace_id="private")],
        [A, B] * 25,
        [A, dict(B, source=[])],
    ],
)
def test_never_accept_missing_or_forged_sources(citations):
    with pytest.raises(ValueError):
        _cited_reply(json.dumps(dict(answer="Q71 713", citations=citations)), EXCERPTS)


def test_scope_notice_only_projects_worker_fields():
    context = dict(
        version=2,
        destination="private",
        instruction_message_id="private",
        sources=[dict(workspace_id="private", sha256="private")],
        inputs=[dict(name="input.csv", origin="private", sha256="private", label="Q17")],
        source_catalog=[dict(source="S1", label_at_selection="Q27")],
        direction_changes=["Use RMSE"],
        registered_question="target question",
    )
    notice = scope_notice(context)
    assert "private" not in notice
    for expected in ("Q17", "Q27", "input.csv", "Use RMSE", "target question"):
        assert expected in notice
