"""Host-only exact quotation checks on one immutable UTF-8 edition.

The host supplies bytes, a separately trusted SHA-256 pin, a passage and a
quotation for each call. Keep the inputs for replay. Receipts commit to them
by digest and byte location. Digests can be guessed for short quotations, so
only share a receipt with readers authorized to know the quotation.

A match establishes occurrence alone. No document text or metadata becomes
an instruction, an attribution of authorship or a claim of truth.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256

from . import inquiry
from .research_learning import encode
from .science_graph import Graph

_DOMAIN = "textual scholarship"
_PROTOCOL = "utf8-exact-quotation-v1"
_QUESTION = "Does the specified passage contain the exact quotation?"
_CLAIM = "The quotation occurs verbatim within the specified byte range of this edition."
_RIVAL = "The quotation is absent from that passage."
_FALSIFIER = "An exhaustive exact search of the pinned passage finds no occurrence."


@dataclass(frozen=True, slots=True, kw_only=True)
class FrozenPassage:
    """Host-selected nonempty [start, end) span in raw UTF-8 bytes, including any BOM."""

    document: bytes = field(repr=False)
    sha256: str
    start: int
    end: int

    def __post_init__(self):
        raw = self.document
        if type(raw) is not bytes or not 0 < len(raw) <= 16 * 1024 * 1024:
            raise ValueError("expected immutable document bytes, maximum 16 MiB")
        if type(self.sha256) is not str or sha256(raw).hexdigest() != self.sha256:
            raise ValueError("document fingerprint mismatch")
        if (
            type(self.start) is not int
            or type(self.end) is not int
            or not 0 <= self.start < self.end <= len(raw)
        ):
            raise ValueError("invalid passage byte range")
        raw.decode("utf-8", errors="strict")
        for offset in (self.start, self.end):
            if offset < len(raw) and raw[offset] & 0xC0 == 0x80:
                raise ValueError("passage boundary splits a UTF-8 code point")


def _inputs(passage, quotation):
    if type(passage) is not FrozenPassage:
        raise ValueError("a frozen passage is required")
    # Revalidate the pin and snapshot the immutable values for both checks.
    p = replace(passage)
    if type(quotation) is not str or not 0 < len(quotation) <= 4096 or not quotation.strip():
        raise ValueError("a nonblank, bounded quotation is required")
    raw = quotation.encode("utf-8")
    if len(raw) > 4096:
        raise ValueError("quotation exceeds 4096 bytes")
    contract = dict(
        domain=_DOMAIN,
        mode="document",
        protocol=_PROTOCOL,
        scope=dict(document_sha256=p.sha256, start_byte=p.start, end_byte=p.end),
        spec=dict(quotation_sha256=sha256(raw).hexdigest(), quotation_bytes=len(raw)),
    )
    return p, contract


def register_quote(
    g: Graph, *, passage: FrozenPassage, quotation: str, key: str, probability: float | None = None
):
    """Freeze the only proposition this adapter can test."""
    _, contract = _inputs(passage, quotation)
    spec = contract.pop("spec")
    return inquiry.register(
        g,
        key=key,
        **contract,
        plan=dict(
            question=_QUESTION,
            claim=_CLAIM,
            rival=_RIVAL,
            falsifier=_FALSIFIER,
            spec=spec,
            probability=probability,
        ),
    )


def _result(passage_bytes, start, end):
    found = start is not None
    return dict(
        verdict="support" if found else "refute",
        summary=_CLAIM if found else _RIVAL,
        method=(
            "Exact byte search and independent Unicode search, no normalization. "
            "Offsets are absolute half-open byte ranges. Only the first occurrence is reported."
        ),
        witness=dict(
            passage_sha256=sha256(passage_bytes).hexdigest(),
            match_start_byte=start,
            match_end_byte=end,
        ),
    )


def _bytes_check(p, quotation):
    needle = quotation.encode("utf-8")
    span = p.document[p.start : p.end]
    hit = span.find(needle)
    if hit < 0:
        return _result(span, None, None)
    return _result(span, p.start + hit, p.start + hit + len(needle))


def _unicode_check(p, quotation):
    # Strict decoding on both sides independently rejects split code points.
    # Locate the span by character count, then reconstruct each hit boundary
    # from the opposite ends of the edition.
    whole = p.document.decode("utf-8")
    prefix = p.document[: p.start].decode("utf-8")
    suffix = p.document[p.end :].decode("utf-8")
    text = whole[len(prefix) : len(whole) - len(suffix)]
    before, hit, after = text.partition(quotation)
    span = text.encode("utf-8")
    if not hit:
        return _result(span, None, None)
    start = len(prefix.encode("utf-8")) + len(before.encode("utf-8"))
    end = len(p.document) - len(suffix.encode("utf-8")) - len(after.encode("utf-8"))
    return _result(span, start, end)


def certify_quote(
    g: Graph,
    *,
    passage: FrozenPassage,
    quotation: str,
    registration: str,
    expected_digest: str,
    notify: bool = True,
):
    """Check only a matching local registration, using host-supplied inputs."""
    p, contract = _inputs(passage, quotation)
    trial = g.get(registration)
    if (
        not trial
        or not trial["local"]
        or trial["origin"] != "inquiry"
        or trial["digest"] != expected_digest
        or encode(trial["contract"]) != encode(contract)
        or trial["title"] != _QUESTION
        or trial["statement"] != _CLAIM
        or trial["rival"] != _RIVAL
        or trial["falsifier"] != _FALSIFIER
    ):
        raise ValueError("registration does not match the pinned quotation check")
    return inquiry.certify(
        g,
        registration=registration,
        expected_digest=expected_digest,
        source=p.sha256,
        lineage=f"utf8-edition/{p.sha256}",
        measure=lambda spec: _bytes_check(p, quotation),
        reference=lambda spec: _unicode_check(p, quotation),
        notify=notify,
    )
