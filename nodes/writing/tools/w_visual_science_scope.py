"""Keep the scope of an actual scientific opinion when final-page work follows it."""
import hashlib
import re
from pathlib import Path

from core.review_revision import _record, native_critique
from .w_common import paper_dir, render_dir, worktree_root
from .w_deliver import manuscript_revision, read_report_observation, render_freshness, review_evidence_manifest
from .w_project import review_source_manifest


def _printed_change(state, meta, exact):
    if not meta.get("render_binding"):
        return "no reviewed PDF" if exact else None
    # The same source can render different text (e.g. generated statistics).
    # A matching text observation never vouches for the current page pixels.
    render = read_report_observation(render_dir(state) / "render_report.json")
    if render_freshness(state, render):
        return "current printed content unavailable"
    if render["pdf_sha256"] == meta["render_binding"].get("pdf_sha256"):
        return None
    if exact:
        return "final PDF differs from the reviewed PDF"
    texts = []
    for path, binding in ((Path(meta["pages_path"]), meta["render_binding"]),
                          (render_dir(state) / "pages.txt", render)):
        raw = path.read_bytes()
        if "sha256:" + hashlib.sha256(raw).hexdigest() != binding.get("pages_sha256"):
            return "printed text not bound to the compared PDF"
        texts.append(raw.split())
    return "printed content changed across layout revisions" if texts[0] != texts[1] else None


def layout_review_scope(state, review, *, exact=False):
    """Scheduling observation only. Never promote an opinion to a different subject."""
    result = {"needs_read": True, "reason": "no bound independent opinion", "visual_status": "unverified",
              "reviewed_subject": review.get("review_subject"), "critique_artifact_id": review.get("critique_artifact_id")}
    if not result["critique_artifact_id"]:
        return result
    try:
        _, opinion = native_critique(state, result["critique_artifact_id"], review.get("critique_version"))
        pin = opinion["review_subject"]
        subject = _record(state, pin["artifact_id"], pin["version"])
        meta = subject["metadata"]
        original = meta["source_manifest"]
        current = review_source_manifest(state) if meta.get("review_subject_mode") == "source_only" else manuscript_revision(state)
        result.update(reviewed_subject=pin, reviewed_source_revision=original["revision"], current_source_revision=current["revision"])
        if review_evidence_manifest(state)["revision"] != meta["evidence_revision"]:
            return {**result, "reason": "scientific evidence changed"}
        if exact and (opinion.get("review_request") or {}).get("kind") != "full":
            return {**result, "reason": "whole-paper review requested"}
        if exact and original["revision"] != current["revision"]:
            return {**result, "reason": "final source differs from the reviewed source"}
        printed_change = _printed_change(state, meta, exact)
        if printed_change:
            return {**result, "reason": printed_change}
        if original["revision"] == current["revision"]:
            return {**result, "needs_read": False, "reason": "same source and observed scientific evidence"}
        # Accept only a narrow directly inspectable typesetting difference. Every
        # other edit, including figures, captions, tables and citations, is reread.
        if any(original.get(k) != current.get(k) for k in ("project", "lookup_inventory")):
            return {**result, "reason": "project or compilation inputs changed"}
        before = {r["path"]: r["sha256"] for r in original["files"]}
        after = {r["path"]: r["sha256"] for r in current["files"]}
        changed = [p for p in before if before[p] != after.get(p)]
        if not changed or before.keys() != after.keys() or any(not p.endswith(".tex") for p in changed):
            return {**result, "reason": "source or asset inputs changed"}
        snapshots = {r["path"]: r["snapshot_path"] for r in meta.get("source_snapshots", [])}
        root = (worktree_root(state) or paper_dir(state).parent).resolve()
        frozen = Path(meta["frozen_inputs_root"]).resolve() if meta.get("frozen_inputs_root") else None
        for name in changed:
            old = Path(snapshots[name]) if name in snapshots else frozen / name
            now = (root / name).resolve()
            if not now.is_relative_to(root) or not old.resolve().is_relative_to(paper_dir(state).resolve() / "review_snapshots"):
                return {**result, "reason": "snapshot source unavailable"}
            prior, present = old.read_bytes(), now.read_bytes()
            if ("sha256:" + hashlib.sha256(prior).hexdigest() != before[name]
                    or "sha256:" + hashlib.sha256(present).hexdigest() != after[name]):
                return {**result, "reason": "snapshot source hash differs"}
            # In verbatim/code or under redefined commands, page-break tokens can
            # be literal data. Preserve the independent read in those cases.
            if re.search(rb"\\(?:verb|catcode|(?:re)?newcommand|def|let)\b|\\begin\{(?:verbatim|lstlisting|minted)", prior):
                return {**result, "reason": "source changed in a document with custom TeX or literal code"}
            breaks = rb"(?m)^[ \t]*\\(?:newpage|clearpage)[ \t]*\r?\n"
            if re.sub(breaks, b"", prior) != re.sub(breaks, b"", present):
                return {**result, "reason": "manuscript content changed"}
        return {**result, "needs_read": False, "reason": "only standalone pagination commands changed",
                "changed_files": changed, "scope": "The cited opinion remains bound to its original subject and pages."}
    except (OSError, ValueError, TypeError, KeyError):
        return {**result, "reason": "unable to establish unchanged scientific inputs"}
