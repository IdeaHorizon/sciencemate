"""Local bibliographic identifiers for navigation and review. No resolver verdicts."""
from __future__ import annotations

import re
from dataclasses import dataclass

from shared.contrib.literature_identity import ARXIV_DOI, arxiv_reference, normalize_doi


@dataclass(frozen=True)
class ReferenceIdentity:
    doi: str = ""
    arxiv: str = ""
    version: str = ""
    error: str = ""

    @property
    def work_ids(self) -> tuple[str, ...]:
        return tuple(f"{kind}:{number}" for kind, number in (("doi", self.doi), ("arxiv", self.arxiv)) if number)


def reference_identity(fields: dict) -> ReferenceIdentity:
    """Match stable identifiers only. Keep conflicting assertions out of both indexes."""
    data = {k: v.strip() for k, v in fields.items() if isinstance(v, str) and v.strip()}
    doi = normalize_doi(data.get("doi"))
    url = data.get("url", "")
    if re.match(r"https?://(?:dx\.)?doi\.org/", url, re.I):
        linked = normalize_doi(re.split(r"[?#]", url)[0])
        if doi and linked != doi:
            return ReferenceIdentity(error="conflicting_doi")
        doi = linked
    if doi and not re.fullmatch(r"10\.\d{4,9}/[^\s<>]+", doi):
        return ReferenceIdentity(error="invalid_doi")
    data["doi"] = doi
    if data.get("eprint") and any(data.get(k, "").casefold() == "arxiv" for k in ("archiveprefix", "eprinttype")):
        # A second assertion must agree, including any explicit version.
        eprint = arxiv_reference({"arxiv_id": data["eprint"]})
        original = arxiv_reference(data)
        if eprint.error or original.error:
            return ReferenceIdentity(error=eprint.error or original.error)
        if original.number and (original.number != eprint.number or
                                (original.version and eprint.version and original.version != eprint.version)):
            return ReferenceIdentity(error="conflicting_arxiv_id")
        data["arxiv_id"] = eprint.identifier if eprint.version else original.identifier or eprint.identifier
    ref = arxiv_reference(data)
    if ref.error:
        return ReferenceIdentity(error=ref.error)
    if doi.startswith(ARXIV_DOI):
        doi = ""
    if not doi and not ref.number:
        return ReferenceIdentity(error="missing_stable_identifier")
    return ReferenceIdentity(doi=doi, arxiv=ref.number, version=ref.version)
