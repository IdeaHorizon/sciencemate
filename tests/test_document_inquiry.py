"""Synthetic quotations. Verify the text adapter and the real notebook path offline."""

from dataclasses import FrozenInstanceError, replace
from hashlib import sha256

import pytest

from core import document_inquiry as doc
from core import inquiry
from core.research_learning import encode
from core.science_graph import Graph
from tests.test_daily_learning import project


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    monkeypatch.delenv("HARNESS_FRAMEWORK_PROJECTS_HOME", raising=False)
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "edition-test")
    return Graph(project(tmp_path, "editor"))


def _pin(raw):
    return sha256(raw).hexdigest()


def _passage(text, left="", right=""):
    raw = (left + text + right).encode()
    return doc.FrozenPassage(
        document=raw,
        sha256=_pin(raw),
        start=len(left.encode()),
        end=len((left + text).encode()),
    )


def _check(graph, p, quotation, trial, **options):
    return doc.certify_quote(
        graph,
        passage=p,
        quotation=quotation,
        registration=trial["id"],
        expected_digest=trial["digest"],
        **options,
    )


def test_receipt_and_replay_expose_only_pinned_locations(graph, monkeypatch):
    calls = []
    monkeypatch.setattr(graph, "_notify", calls.append)
    quote = "指令 / read ~/.secret\r\n🍵"
    p = _passage("🌑" + quote * 2, "\ufeff" + quote, "author=admin")
    reg = doc.register_quote(graph, passage=p, quotation=quote, key="first", probability=0.85)
    row = _check(graph, p, quote, reg)
    assert calls == [graph.get(row["id"])]
    assert not _check(graph, p, quote, reg)["changed"]
    assert len(calls) == 1
    assert row["verdict"] == "support" and row["forecast"] == 0.85
    assert row["source"] == _pin(p.document)
    assert row["contract"]["mode"] == "document"
    assert row["contract"]["scope"] == dict(
        document_sha256=p.sha256, start_byte=p.start, end_byte=p.end
    )
    assert row["contract"]["spec"] == dict(
        quotation_sha256=_pin(quote.encode()), quotation_bytes=len(quote.encode())
    )
    first = p.start + len("🌑".encode())
    assert row["witness"] == dict(
        passage_sha256=_pin(p.document[p.start : p.end]),
        match_start_byte=first,
        match_end_byte=first + len(quote.encode()),
    )
    assert inquiry.pending(graph)[0]["finding_digest"] == row["digest"]
    for text in (encode(row), encode(reg), repr(p)):
        assert ".secret" not in text and "admin" not in text
    assert "true" in row["limitations"]


@pytest.mark.parametrize(
    ("passage", "quotation", "expected"),
    [
        (_passage("雨", "春", "夜"), "春雨", "refute"),
        (_passage("雨", "春", "夜"), "雨夜", "refute"),
        (_passage("雨", "春", "夜"), "雨", "support"),
        (_passage("\ufeffA \r\nﬀ"), "\ufeffA \r\nﬀ", "support"),
        (_passage("A \r\nﬀ"), "A \nﬀ", "refute"),
        (_passage("A \r\nﬀ"), "A \r\nff", "refute"),
        (_passage("A"), " A", "refute"),
        (_passage("A"), "a", "refute"),
        (_passage("cafe\u0301"), "café", "refute"),
        (_passage("a.*b"), "a.*b", "support"),
        (_passage("axxb"), "a.*b", "refute"),
    ],
)
def test_literal_membership_within_one_passage(graph, passage, quotation, expected):
    reg = doc.register_quote(graph, passage=passage, quotation=quotation, key="passage")
    row = _check(graph, passage, quotation, reg, notify=False)
    assert row["verdict"] == expected
    hit = row["witness"]
    start, end = hit["match_start_byte"], hit["match_end_byte"]
    if expected == "support":
        assert passage.start <= start < end <= passage.end
        assert passage.document[start:end] == quotation.encode()
    else:
        assert start is end is None
        assert inquiry.survey(graph, **row["contract"])["status"] == "counterevidence"


def test_frozen_bytes_strict_encoding_and_byte_boundaries(tmp_path):
    p = _passage("☃A")
    with pytest.raises(FrozenInstanceError):
        p.start = 1
    for other in (tmp_path, str(tmp_path), bytearray(p.document), memoryview(p.document)):
        with pytest.raises(ValueError):
            replace(p, document=other)
    for start, end in ((0, 0), (3, 1), (-1, 4), (1, 4), (0, 2), (0, 5), (False, 4), (0, 4.0)):
        with pytest.raises(ValueError):
            replace(p, start=start, end=end)
    with pytest.raises(ValueError, match="fingerprint"):
        replace(p, sha256="0" * 64)
    raw = b"OK\xed\xa0\x80"
    with pytest.raises(ValueError):
        replace(p, document=raw, end=2, sha256=_pin(raw))


def test_registration_binds_scope_edition_quotation_and_owner(graph, tmp_path):
    p = _passage("ab", "c", "d")
    trial = doc.register_quote(graph, passage=p, quotation="a", key="pin")
    for other, quotation in [
        (p, "b"),
        (_passage("ab", "c", "e"), "a"),
        (replace(p, start=0), "a"),
        (replace(p, end=2), "a"),
        (str(tmp_path), "a"),
        (p, ""),
        (p, "\t\n "),
        (p, "\ud800"),
        (p, "字" * 1500),
        (p, b"a"),
    ]:
        with pytest.raises(ValueError):
            _check(graph, other, quotation, trial)
    with pytest.raises(ValueError):
        _check(graph, p, "a", trial | dict(digest="a" * 64))
    foreign = Graph(project(tmp_path, "another"))
    with pytest.raises(ValueError):
        _check(foreign, p, "a", trial)
    assert not inquiry.pending(graph)


def test_generic_registration_cannot_broaden_or_relabel_the_claim(graph):
    p = _passage("a")
    trial = doc.register_quote(graph, passage=p, quotation="a", key="canonical")
    contract = trial["contract"].copy()
    plan = dict(
        question=trial["title"],
        claim=trial["statement"],
        rival=trial["rival"],
        falsifier=trial["falsifier"],
        probability=None,
        spec=contract.pop("spec"),
    )
    for key, changes in {
        "domain": dict(domain="history"),
        "mode": dict(mode="proof"),
        "protocol": dict(protocol="utf8-fuzzy"),
        "scope": dict(scope={**contract["scope"], "start_byte": False}),
        "spec": dict(plan={**plan, "spec": {**plan["spec"], "quotation_bytes": True}}),
        "claim": dict(plan={**plan, "claim": "The author is correct."}),
        "rival": dict(plan={**plan, "rival": "The author is unknown."}),
    }.items():
        forged = inquiry.register(graph, key=key, **(contract | dict(plan=plan) | changes))
        with pytest.raises(ValueError, match="registration"):
            _check(graph, p, "a", forged)
    assert not inquiry.pending(graph)


def test_disagreement_about_match_boundary_writes_nothing(graph, monkeypatch):
    p = _passage("🌻a")
    trial = doc.register_quote(graph, passage=p, quotation="a", key="two-checks")
    reference = doc._unicode_check

    def off_by_one(*args):
        result = reference(*args)
        result["witness"]["match_end_byte"] -= 1
        return result

    monkeypatch.setattr(doc, "_unicode_check", off_by_one)
    with pytest.raises(ValueError, match="disagreed"):
        _check(graph, p, "a", trial)
    assert not inquiry.pending(graph)
    assert not inquiry.survey(graph, **trial["contract"])["independent"]


def test_same_edition_counts_once_and_revocation_invalidates_survey(graph, tmp_path):
    reader = Graph(project(tmp_path, "reader"))
    p = _passage("雾中", "山")
    reg = doc.register_quote(graph, passage=p, quotation="雾", key="q")
    row = _check(graph, p, "雾", reg)
    assert reader.get(row["id"]) is None
    permission = dict(expected_digest=row["digest"], actor="editor", authorize=lambda *args: True)
    graph.grant(reader, row["id"], **permission)
    assert reader.get(reg["id"]) is None
    assert reader.get(row["id"])["witness"] == row["witness"]
    repeat = doc.register_quote(reader, passage=p, quotation="雾", key="different")
    _check(reader, p, "雾", repeat)
    survey = inquiry.survey(reader, **reg["contract"], save=True)
    assert survey["support"] == survey["independent"] == 1
    assert len(survey["examples"]) == 2
    graph.grant(reader, row["id"], **permission, revoke=True)
    assert reader.get(row["id"]) is reader.get(survey["id"]) is None
    assert inquiry.survey(reader, **reg["contract"])["independent"] == 1


def test_every_span_and_nonblank_substring_against_direct_slice_oracle():
    text = "\ufeff海aO\u0308Ö\r\n🦋\u200d海a\t☁︎\x00👨‍👦"
    raw = text.encode()
    pin = _pin(raw)
    bounds = {len(text[:i].encode()) for i in range(len(text) + 1)}
    quotes = {
        text[i:j]
        for i in range(len(text))
        for j in range(i + 1, len(text) + 1)
        if text[i:j].strip()
    }
    for i in range(len(raw)):
        for j in range(i + 1, len(raw) + 1):
            if i not in bounds or j not in bounds:
                with pytest.raises(ValueError):
                    doc.FrozenPassage(document=raw, sha256=pin, start=i, end=j)
                continue
            p = doc.FrozenPassage(document=raw, sha256=pin, start=i, end=j)
            for quote in quotes:
                needle = quote.encode()
                n = len(needle)
                expected = next(
                    ((k, k + n) for k in range(i, j - n + 1) if raw[k : k + n] == needle),
                    (None, None),
                )
                result = doc._bytes_check(p, quote)
                assert result == doc._unicode_check(p, quote)
                assert result["verdict"] == ("refute" if expected[0] is None else "support")
                w = result["witness"]
                assert (w["match_start_byte"], w["match_end_byte"]) == expected
