"""Read-only inventory of project KBs. No imports, migrations or model requests.

Run as python -m scripts.audit_research_questions <archive-or-project> [...]
Pass --preview for excerpts of untrusted records, subject to the same permissions
as the original projects. The default returns IDs, risks and digest metadata only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from core.scientific_questions import question_digest, question_view


def _inside(root: Path, entry: Path) -> bool:
    return entry.resolve().is_relative_to(root) and not entry.is_symlink()


def _reports(root: Path):
    """Offer source locators, not invented opinions about absent judgments."""
    for start in (root / "sessions" / "paper", root):
        for directory in ("experiments", "plan", "analysis"):
            base = start / directory
            if not _inside(root, base) or not base.is_dir():
                continue
            for entry in sorted(base.rglob("*.md")):
                if not _inside(root, entry) or not entry.is_file():
                    continue
                if any(s in entry.stem.lower() for s in ("report", "finding", "result")):
                    yield entry.relative_to(root).as_posix()


def candidates(project: Path, *, namespace: str, preview: bool):
    """Project-local, non-executable review candidates. Files remain untouched."""
    project = project.resolve(strict=True)
    stores = [
        file
        for file in (
            project / "kb_claims.jsonl",
            project / ".research" / "knowledge" / "kb_claims.jsonl",
        )
        if _inside(project, file) and file.is_file()
    ]
    if len(stores) > 1:
        raise ValueError(f"ambiguous legacy and managed stores in {namespace}")
    found = False
    for file in stores:
        with file.open("rb") as stream:
            for index, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                found = True
                view = question_view(row, project_id=namespace)
                output = {
                    "project": namespace,
                    "kind": "review_claim",
                    "line": index,
                    "source_sha256": hashlib.sha256(line).hexdigest(),
                    **{
                        k: view[k]
                        for k in (
                            "claim_id",
                            "question_id",
                            "revision",
                            "version",
                            "status",
                            "fingerprint",
                            "blockers",
                            "distinct_source_hashes",
                        )
                    },
                    "eligible": False,
                }
                if preview:
                    output["untrusted_preview"] = question_digest(row)
                yield output
    if not found:
        yield {
            "project": namespace,
            "kind": "no_claims",
            "eligible": False,
            "reports_to_review": sorted(set(_reports(project)))[:20],
        }


def audit(roots: Iterable[Path], *, preview=False):
    seen = set()
    records = []
    counts = Counter()
    for root in roots:
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"expected a directory: {root}")
        matches = sorted(root.glob("runs/*/projects/*"))
        batch = [
            p
            for p in matches
            if _inside(root, p) and p.is_dir() and any(p.glob("runs/*/transcript.jsonl"))
        ]
        for project in batch or [root]:
            st = project.stat()
            identity = (st.st_dev, st.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            # Include the full project path in the digest to disambiguate
            # repeated study/paper namespaces. Do not print absolute paths.
            suffix = hashlib.sha256(str(project.resolve()).encode()).hexdigest()[:16]
            name = f"{root.name}/{project.relative_to(root)}#{suffix}"
            for candidate in candidates(project, namespace=name, preview=preview):
                if candidate["kind"] == "review_claim":
                    counts.update(candidate["blockers"])
                records.append(candidate)
    return {
        "mode": "audit_only",
        "projects": len(seen),
        "claims": sum(r["kind"] == "review_claim" for r in records),
        "without_claims": sum(r["kind"] == "no_claims" for r in records),
        "blockers": counts,
        "records": records,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", type=Path, nargs="+")
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    print(json.dumps(audit(args.roots, preview=args.preview), ensure_ascii=False, indent=2))
