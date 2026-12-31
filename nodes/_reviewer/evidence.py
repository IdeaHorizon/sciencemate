"""Small, version-bound comparison evidence for an independent review.

Only the assigned record and its pinned tabular observations are considered.
Reading this view never records a completed review, a file read or a finding.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from core.llm import framework_notice, is_framework_notice
from core.project_review_scope import SCOPE_TYPE
from core.review_revision import _record
from core.secrets import redact
from shared.lib.external_content import render_frame
from shared.lib.source_text import file_revision

_SLOT = "review_evidence"


def _select(row, fields):
    return {k: row[k] for k in fields if k in row and row[k] is not None}


def _has_denominators(row):
    counts = row.get("counts")
    return (
        isinstance(counts, dict)
        and bool(counts)
        and all(
            isinstance(arm, dict) and type(arm.get("denominator")) is int and arm["denominator"] > 0
            for arm in counts.values()
        )
    )


def _measurements(rows):
    for row in rows:
        if not isinstance(row, dict):
            continue
        # Omit prior recommendations and author decisions. Retain the measured
        # comparison as a group so that a missing denominator cannot look like zero.
        sample = _select(
            row,
            (
                "dispatch_id",
                "test_id",
                "comparison_kind",
                "comparison",
                "sources_current",
                "conformance",
                "input_integrity",
            ),
        )
        observations = row.get("observations") or []
        seen = [
            _select(o, ("attempt", "counts", "rule", "threshold", "value", "conformance"))
            for o in observations
            if isinstance(o, dict)
        ]
        if not seen:
            yield 0, {**sample, "gap": "no bound measurement"}
        # One complete observation (including all arms) is the smallest
        # comparable unit. A long series must not obscure its only failed run.
        for index, obs in enumerate(seen):
            entry = {**sample, "observations": [obs]}
            if len(seen) > 1:
                entry.update(observation=index + 1, total_observations=len(seen))
            if not _has_denominators(obs):
                entry["gap"] = "denominators unavailable for one or more measurements"
            if obs.get("conformance") == "failed":
                yield -1, entry
            elif (
                row.get("sources_current") is not True
                or row.get("conformance") != "passed"
                or "gap" in entry
            ):
                yield 0, entry
            else:
                yield 2, entry


def _tables(state, rows, dependencies):
    from core.evidence_reader import _source
    from nodes.writing.tools.w_claims import _resolve_source

    if not state.project_worktree:
        return
    root = Path(state.project_worktree).resolve()
    candidates = [
        r
        for r in rows
        if isinstance(r, dict)
        and isinstance(r.get("path"), str)
        and Path(r["path"]).suffix.lower() in {".csv", ".tsv"}
    ]
    for row in candidates[:4]:
        sha = row.get("sha256")
        name = row["path"]
        text = None
        try:
            path = root / name
            if (
                isinstance(sha, str)
                and path.is_relative_to(root)
                and _resolve_source(state, str(path)) == path
            ):
                dependencies.append(file_revision(path))
                text = _source(state, str(path), sha.removeprefix("sha256:"))
        except (ValueError, OSError, RuntimeError):
            text = None
        if not text:
            dependencies.append(None)  # A transient gap needs a fresh check.
            yield 0, {"gap": "assigned table unavailable or version mismatch"}
            continue
        opening = text if len(text) <= 640 else text[:641].rpartition("\n")[0]
        if not opening:
            yield 0, {"path": name, "sha256": sha, "gap": "no complete line in the table preview"}
            continue
        yield 1, {"path": name, "sha256": sha, "opening": opening, "partial": len(text) > 640}
    if len(candidates) > 4:
        yield 0, {"additional_tables_not_checked": len(candidates) - 4}


def _candidates(state, record, dependencies):
    if record["type"] == SCOPE_TYPE:
        body = json.loads(record["content"])
        if body.get("scope") == "uploaded_originals":
            yield from _tables(state, body.get("sources", []), dependencies)
        return
    if record["type"] != "manuscript":
        return
    from core.review_dialogue import reading_view
    from nodes.writing.tools.w_comparison_evidence import author_comparison_notice

    meta = reading_view(state, record)["metadata"] or {}
    manifest = meta.get("evidence_manifest") or {}
    yield from _measurements(manifest.get("study_comparisons") or [])
    numerical = meta.get("numerical_comparisons") or {}
    if numerical:
        gaps = numerical.get("read_gaps") or []
        if gaps:
            yield 0, {"numerical_sources_unverified": len(gaps)}
        # Use the same exact operands, baselines and limitations as read_claim_context.
        try:
            notice = author_comparison_notice(numerical)
        except (KeyError, ValueError, AttributeError, TypeError):
            yield 0, {"gap": "incomplete numerical comparison"}
            notice = {}
        if notice.get("sources"):
            yield 1, notice
    yield from _tables(state, manifest.get("files") or [], dependencies)


def _packet(ctx, key, dependencies):
    aid, version, expected = key
    try:
        record = _record(ctx.state, aid, version)
        if record["version"] != version or (expected and record["content_hash"] != expected):
            raise ValueError("subject changed")
        candidates = sorted(_candidates(ctx.state, record, dependencies), key=lambda item: item[0])
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError):
        dependencies.append(None)
        return framework_notice(
            "Assigned evidence could not be verified. Recheck the pinned subject before relying on comparisons."
        )
    if not candidates:
        return None
    budget = min(
        4800, max(600, int(getattr(ctx.harness, "max_context_tokens", 120000) or 120000) // 10)
    )
    shown = []
    omitted_failures = 0
    for priority, row in candidates:
        line = json.dumps(redact(row), ensure_ascii=False, separators=(",", ":"))
        if len(line) <= budget:
            shown.append(line)
            budget -= len(line)
        elif priority < 0:
            omitted_failures += 1
    locator = dict(
        artifact_id=aid,
        version=version,
        content_hash=record["content_hash"],
        omitted=len(candidates) - len(shown),
    )
    if omitted_failures:
        locator["failed_observations_not_shown"] = omitted_failures
    return framework_notice(
        "Evidence from the assigned revision. Verify allocation, independent units, denominators "
        "and contrary observations against the underlying records. A partial table or an omitted "
        "measurement cannot establish absence. Use read_artifact for the pinned record.\n"
        + render_frame(
            "\n".join([json.dumps(locator), *shown]), via="resources", source="review evidence"
        )
    )


def review_evidence(ctx):
    """Reuse the already rendered frozen view. Reopen its pin after eviction or reassignment."""
    from core.loop_hooks import include_supplement

    if not include_supplement(ctx.harness, _SLOT):
        return None
    state = ctx.state
    inputs = state.hook_state.get("node_inputs") or {}
    pin = inputs.get("project_review_assignment") or {}
    aid = inputs.get("artifact_id")
    version = pin.get("version") if pin else inputs.get("subject_version")
    if (
        state.node_type != "_reviewer"
        or not isinstance(aid, str)
        or type(version) is not int
        or (pin and (pin.get("artifact_id") != aid or not pin.get("content_hash")))
        or (not pin and inputs.get("source_node_type") != "writing")
    ):
        return None
    key = [aid, version, pin.get("content_hash")]
    previous = state.hook_state.get(_SLOT) or {}
    message = None
    # Assignment metadata is immutable. A referenced table in the working copy may
    # have changed between consecutive turns, even without a new assignment.
    if previous.get("key") == key and all(
        revision and file_revision(Path(revision[0])) == tuple(revision)
        for revision in previous.get("dependencies", ())
    ):
        if previous["digest"] is None:
            return None
        message = next(
            (
                m
                for m in ctx.messages
                if m.context_slot == _SLOT
                and is_framework_notice(m)
                and hashlib.sha256(m.content.encode()).hexdigest() == previous["digest"]
            ),
            None,
        )
    if message is None:
        dependencies = []
        message = _packet(ctx, key, dependencies)
        digest = hashlib.sha256(message.content.encode()).hexdigest() if message else None
        state.hook_state[_SLOT] = {"key": key, "digest": digest, "dependencies": dependencies}
    if message:
        ctx.require_slot(_SLOT, evidence=message.content, tools=("read_artifact",))
    return message
