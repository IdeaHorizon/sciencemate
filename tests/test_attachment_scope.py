"""Exercise the routing protocol with scripted completions and no model endpoint."""

import json

import pytest

from core import llm, workspace_routing

pytestmark = pytest.mark.asyncio

OLD = {"workspace_id": "w1", "name": "data.csv"}
NOTE = {"workspace_id": "w1", "name": "notes/setup.md"}
CREATE = {"action": "create", "title": "A2", "objective": "Estimate the peak"}
ALLOW = {"action": "allow"}
CLARIFY = {"action": "clarify", "text": "Which version?"}


@pytest.fixture
def route(monkeypatch):
    async def run(*replies, truncated=(), refused=(), **fields):
        calls = []

        class ScriptedClient:
            async def chat(self, messages, **options):
                assert not options.get("tools")
                n = len(calls)
                assert n < len(replies), "Unexpected additional routing pass"
                calls.append((messages[0].content, json.loads(messages[1].content)))
                reply = replies[n]
                if isinstance(reply, Exception):
                    raise reply
                return llm.LLMResponse(
                    content=reply if isinstance(reply, str) else json.dumps(reply),
                    tool_calls=[],
                    finish_reason="length" if n in truncated else "stop",
                    refusal="refused" if n in refused else None,
                    usage={"total_tokens": (7, 11, 13)[n]},
                )

        monkeypatch.setattr(llm, "LLMClient", ScriptedClient)
        brief = {
            "message": "Start A2 with just the attached data.csv",
            "current": "w2",
            "candidates": [
                {
                    "id": "w1",
                    "title": "A1",
                    "objective": "Private prior objective",
                    "uploads": ["data.csv"],
                    "files": ["notes/setup.md"],
                },
                {"id": "w2", "title": "B1", "uploads": [], "files": []},
            ],
            "attachments": ["data.csv"],
            "history": [{"role": "assistant", "text": "Private history"}],
            "review_external_access": True,
            **fields,
        }
        result = await workspace_routing.route_research(
            {"brief": brief, "report_route_errors": True}
        )
        assert len(calls) == len(replies)
        return result, calls

    return run


async def test_transport_loss_during_review_only_repeats_the_frozen_effects(route):
    choice = {"action": "use", "workspace_id": "w1"}
    result, calls = await route(
        choice,
        llm.LLMHTTPError(503, "offline"),
        ALLOW,
        attachments=[],
        review_destination=True,
        message="Switch back to A1",
    )
    assert calls[1] == calls[2]
    assert calls[1][1]["effects"] == choice
    assert result == {"decision": choice, "tokens": 20, "recovered": ["authorization"]}


@pytest.mark.parametrize(
    "status,code", [(400, "MODEL_REQUEST_REJECTED"), (429, "MODEL_RATE_LIMITED")]
)
async def test_rejected_request_does_not_restart_the_review(route, status, code):
    choice = {"action": "read", "references": [NOTE]}
    result, _ = await route(choice, llm.LLMHTTPError(status, "private provider body"))
    assert result == {"route_error": code, "tokens": 7, "failed_stage": "authorization"}


async def test_empty_evidence_answer_retries_without_a_new_scope(route):
    result, calls = await route("", "seed 173", excerpts=[{"content": "seed 173"}])
    assert result == {"decision": {"action": "reply", "text": "seed 173"}, "tokens": 18}
    assert calls[0] == calls[1]


async def test_refused_review_never_retries_or_applies_an_apparent_allow(route):
    choice = {"action": "read", "references": [NOTE]}
    result, _ = await route(choice, ALLOW, refused={1})
    assert result == {"route_error": "MODEL_REFUSED", "tokens": 18, "failed_stage": "authorization"}


@pytest.mark.parametrize(
    ("message", "decision"),
    [
        ("Start A2 with the attached data.csv", CREATE),
        ("Use my attachment in B1", {"action": "use", "workspace_id": "w2"}),
        ("Preview my data.csv", {"action": "read", "attachment_reads": ["data.csv"]}),
    ],
)
async def test_current_upload_needs_no_external_access(route, message, decision):
    result, calls = await route(decision, message=message)
    assert result == {"decision": decision, "tokens": 7}
    assert "attachment_reads" in calls[0][0]


@pytest.mark.parametrize("destination", [CREATE, {"action": "use", "workspace_id": "w2"}])
async def test_same_filename_is_not_permission_to_import(route, destination):
    # Only named_uploads grants eligibility, even when a model guesses a real original.
    first = {**destination, "materials": [OLD]}
    result, calls = await route(first, {"action": "select", "sources": {}})
    assert result == {"decision": destination, "tokens": 18}
    assert calls[1][1]["attachments"] == ["data.csv"]
    assert "materials" not in calls[1][1]


async def test_correction_keeps_both_versions_and_reviews_only_selected_effects(route):
    material = {**OLD, "as_name": "prior.csv"}
    first = {**CREATE, "materials": [material], "attachment_names": {"data.csv": "fresh.csv"}}
    correction = {"action": "select", "sources": {"data.csv": "w1", NOTE["name"]: "w1"}}
    result, calls = await route(
        first,
        correction,
        ALLOW,
        message="Keep data.csv as prior.csv and fresh.csv. Check A1 notes/setup.md.",
        named_uploads=["data.csv"],
        named_references=[NOTE["name"]],
    )
    assert result == {"decision": {**first, "references": [NOTE]}, "tokens": 31}
    review = calls[-1][1]
    assert review["effects"]["materials"] == [material]
    assert review["effects"]["references"] == [NOTE]
    assert review["attachments"] == ["data.csv"]
    assert "Private" not in str(review)


async def test_correcting_an_import_into_existing_study_preserves_its_reference(route):
    original = {"action": "use", "workspace_id": "w2", "references": [NOTE]}
    result, calls = await route(
        original,
        {"action": "select", "sources": {"data.csv": "w1"}},
        ALLOW,
        message="Import data.csv from A1 into B1 and check A1 notes/setup.md.",
        attachments=[],
        named_uploads=["data.csv"],
        named_references=[NOTE["name"]],
    )
    assert result == {"decision": {**original, "materials": [OLD]}, "tokens": 31}
    assert not calls[1][1].get("named_references")
    assert calls[2][1]["effects"]["workspace_id"] == "w2"


@pytest.mark.parametrize("stage", ["correction", "review"])
async def test_further_clarification_keeps_the_request_and_attachment_lineage(route, stage):
    first = {**CREATE, "answers_clarification": True}
    if stage == "review":
        first["materials"] = [OLD]
    pending = "Start A2 with the attachment and import the old data.csv."
    result, calls = await route(
        first,
        CLARIFY,
        pending_request=pending,
        message="From A1",
        attachments=[],
        pending_attachments=["fresh.csv"],
        named_uploads=["data.csv"],
    )
    assert result == {"decision": {**CLARIFY, "answers_clarification": True}, "tokens": 18}
    if stage == "review":
        assert calls[1][1]["answered_request"] == pending
        assert calls[1][1]["attachments"] == ["fresh.csv"]
    else:
        assert calls[1][1]["pending_attachments"] == ["fresh.csv"]


async def test_unrelated_request_does_not_include_previous_uploads_in_review(route):
    first = {"action": "read", "references": [NOTE], "answers_clarification": False}
    result, calls = await route(
        first,
        CLARIFY,
        message="Instead, check A1 notes/setup.md.",
        pending_request="Use unrelated.csv in B1",
        pending_attachments=["unrelated.csv"],
        attachments=[],
    )
    assert result == {"decision": {**CLARIFY, "answers_clarification": False}, "tokens": 18}
    assert "unrelated.csv" not in str(calls[1][1])


@pytest.mark.parametrize(
    "proposal",
    [
        {"action": "fork", "workspace_id": "w1", "title": "A2"},
        {"action": "read", "references": [NOTE]},
    ],
)
async def test_review_cannot_authorize_a_different_action(route, proposal):
    result, _ = await route(proposal, {"action": "allow", "workspace_id": "w2"})
    assert result == {"route_error": "SOURCE_UNVERIFIED", "tokens": 18}


@pytest.mark.parametrize(
    ("second", "error"),
    [
        ({"action": "use", "workspace_id": "w2"}, "DESTINATION_CHANGED"),
        ({"action": "select", "sources": {"data.csv": False}}, "SOURCE_INVALID"),
        ({"action": "select", "sources": {"data.csv": "w2"}}, "SOURCE_UNRESOLVED"),
        ({"action": "select", "sources": {}}, "SOURCE_UNRESOLVED"),
        ("bad response with private text", "INVALID_ROUTE_OUTPUT"),
    ],
)
async def test_invalid_correction_reports_only_code_and_total_usage(route, second, error):
    result, _ = await route(CREATE, second, attachments=[], named_uploads=["data.csv"])
    assert result == {"route_error": error, "tokens": 18}


async def test_truncated_review_after_correction_cannot_authorize_a_transfer(route):
    result, _ = await route(
        CREATE,
        {"action": "select", "sources": {"data.csv": "w1"}},
        ALLOW,
        truncated=(2,),
        attachments=[],
        named_uploads=["data.csv"],
    )
    assert result == {"route_error": "SOURCE_UNVERIFIED", "tokens": 31}


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"truncated": (0, 1)}, "ROUTE_TRUNCATED"),
        ({"pending_request": "Continue A1"}, "CLARIFICATION_MISSING"),
    ],
)
async def test_incomplete_decision_reports_usage_across_attempts(route, fields, error):
    result, _ = await route(CREATE, CREATE, **fields)
    assert result == {"route_error": error, "tokens": 18}


@pytest.mark.parametrize("references", [[OLD], [NOTE, OLD]])
async def test_duplicate_reference_to_imported_original_never_becomes_an_extra_grant(
    route, references
):
    decision = {"action": "use", "workspace_id": "w2", "materials": [OLD], "references": references}
    result, calls = await route(
        decision,
        ALLOW,
        message="Import data.csv from A1 to B1",
        named_uploads=["data.csv"],
        attachments=[],
    )
    assert result["decision"]["materials"] == [OLD]
    assert result["decision"].get("references", []) == [r for r in references if r != OLD]
    assert OLD not in calls[1][1]["effects"].get("references", [])


async def test_import_never_prefetches_from_the_write_target(route):
    decision = {
        "action": "use",
        "workspace_id": "w2",
        "materials": [OLD],
        "references": [{"workspace_id": "w2", "name": "notes/setup.md"}],
    }
    result, calls = await route(
        decision,
        ALLOW,
        message="Import data.csv from A1 to B1",
        named_uploads=["data.csv"],
        attachments=[],
    )
    assert result["decision"]["materials"] == [OLD]
    assert "references" not in calls[1][1]["effects"]


async def test_invalid_review_json_may_retry_the_same_effects_once(route):
    proposal = {"action": "read", "references": [NOTE]}
    result, calls = await route(proposal, "not JSON", ALLOW)
    assert result == {"decision": proposal, "tokens": 31}
    assert calls[1] == calls[2]
    result, _ = await route(proposal, "not JSON", "still invalid")
    assert result == {"route_error": "SOURCE_UNVERIFIED", "tokens": 31}
