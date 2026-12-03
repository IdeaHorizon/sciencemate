"""Missing evidence cannot imply a recommendation or a known older subject."""
import asyncio
from nodes.writing.tools.w_deliver import review_consistency, review_binding_errors


def test_absent_review_does_not_invent_an_upstream_research_requirement():
    notes = review_consistency({})
    assert any("缺失" in note for note in notes)
    assert not any("转交" in note or "建议" in note for note in notes)


def test_explicit_recommendation_remains_attributed_and_requires_owner_judgment():
    notes = review_consistency({"verdict":"major_concerns", "recommended_action":{"action":"redirect_upstream"}})
    assert any("redirect_upstream" in note and "负责人" in note for note in notes)


def test_absent_review_is_unverified_not_a_review_of_a_known_older_version():
    errors = asyncio.run(review_binding_errors(None, {}, {"source_revision":"actual-source", "pdf_sha256":"actual-pdf"}))
    assert any("未记录" in note for note in errors)
    assert not any("另一版" in note or "旧稿" in note for note in errors)


def test_nonempty_unbound_report_and_known_stale_identity_are_distinguished():
    missing = asyncio.run(review_binding_errors(None, {"verdict":"approve"},
        {"source_revision":"actual-source", "pdf_sha256":"actual-pdf"}))
    assert any("未记录可核对的源码" in note for note in missing)
    assert any("未记录可核对的 PDF" in note for note in missing)
    assert not any("另一版" in note for note in missing)
    stale = asyncio.run(review_binding_errors(None,
        {"source_revision":"older-source", "pdf_sha256":"older-pdf"},
        {"source_revision":"actual-source", "pdf_sha256":"actual-pdf"}))
    assert sum("另一版" in note for note in stale) == 2
