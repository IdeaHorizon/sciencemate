"""A bounded reading view of an opinion. Its native record owns every finding."""
from __future__ import annotations

import json


def manuscript_review_history(store, heads):
    """Index native reviewer saves by the exact manuscript version and body hash."""
    # Reviewers often read a frozen copy with its own artifact ID. Match only
    # the same author, manuscript scope, compiled source and rendered bytes.
    editions = {}
    aliases = {}
    for head in heads.values():
        if head.artifact_type != "manuscript":
            continue
        for save in head.saves:
            meta = save.get("metadata") or {}
            scope = meta.get("manuscript_scope") or {}
            if not isinstance(scope, dict) or save.get("produced_by_node_type") != "writing":
                continue
            source, pdf = meta.get("source_revision"), meta.get("pdf_sha256")
            author = save.get("produced_by_run_id")
            identity = (author, scope.get("project_id"), scope.get("session_id"), scope.get("manuscript_path"), source, pdf)
            if not all(isinstance(v, str) and v for v in identity):
                continue
            pin = (head.artifact_id, save["version"], save.get("sha256"))
            if meta.get("snapshot_for_run_id") == author:
                aliases[pin] = identity
            else:
                editions.setdefault(identity, []).append(pin)
    history = {}
    for head in heads.values():
        if head.artifact_type != "review_critique":
            continue
        for save in head.saves:
            if save.get("produced_by_node_type") != "_reviewer":
                continue
            subject = (save.get("metadata") or {}).get("review_subject")
            if not isinstance(subject, dict):
                continue
            key = (subject.get("artifact_id"), subject.get("version"), subject.get("content_hash"))
            if not isinstance(key[0], str) or type(key[1]) is not int or not isinstance(key[2], str):
                continue
            status = "unverified"
            try:
                opinion = json.loads(store.body_for_save(head, save) or "null")
            except (OSError, ValueError):
                opinion = None
            if isinstance(opinion, dict) and opinion.get("review_subject") == subject:
                if opinion.get("_composed_by") == "compose_review_critique":
                    status = "partial_opinion" if opinion.get("review_incomplete") else "submitted"
                elif opinion.get("_composed_by") == "reviewer_critique_lands_hook":
                    status = "observations_only"
            observation = {"status": status, "at": save["created_at"], "id": head.artifact_id, "version": save["version"]}
            for pin in [key, *editions.get(aliases.get(key), [])]:
                history.setdefault(pin, []).append(observation)
    return history


def manuscript_review_status(metadata, observations):
    # A later partial read can coexist with an earlier opinion on identical bytes.
    states = {row["status"] for row in observations}
    native = metadata.get("native_review") or {}
    if not states and metadata.get("review_status") == "bound":
        # Older reviews may be stored with the independent reader. The author
        # can carry the authenticated receipt from that reader at submission.
        if (isinstance(native, dict) and all(native.get(field) for field in
                ("artifact_id", "version", "content_hash", "reviewer_run_id", "review_subject"))
                and isinstance(native.get("review_incomplete"), bool)):
            states.add("partial_opinion" if native["review_incomplete"] else "submitted")
        else:
            states.add("unverified")
    return next((s for s in ("submitted", "partial_opinion", "unverified", "observations_only")
                 if s in states), "no_record")


def review_status_text(status, english=False):
    labels = {
        "submitted": ("已有同版独审意见", "Independent opinion submitted for this version"),
        "partial_opinion": ("已有同版独审意见，部分范围未核查", "Independent opinion submitted with unchecked scope"),
        "observations_only": ("独审留下了阶段记录，尚未提交最终意见", "Reviewer observations saved; final opinion pending"),
        "no_record": ("未查到同版独审意见", "No independent opinion on record for this version"),
        "unverified": ("无法核实同版独审状态", "Independent review status unavailable"),
    }
    return labels[status][int(english)]


def _excerpt(value, length):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value if len(text) <= length else text[:length] + "…"


# Names refer to arrays in the deposited native opinion, including older records.
FINDING_GROUPS = ("concerns", "comments", "final_claim_checks", "revision_review.assessments", "published_findings")


def finding_rows(opinion, group):
    if group not in FINDING_GROUPS:
        raise ValueError("Unknown review finding group")
    container = opinion
    for key in group.split("."):
        container = container.get(key) if isinstance(container, dict) else None
    return container if isinstance(container, list) else []


def opinion_prefix(body):
    """Read completed JSON members from an old first window. Never close a cut string."""
    decoder = json.JSONDecoder()

    def entries(pos, members):
        found = {}
        while pos < len(body):
            pos = skip(pos)
            key = None
            try:
                key, pos = decoder.raw_decode(body, pos)
                pos = skip(pos)
                if not isinstance(key, str) or body[pos:pos + 1] != ":":
                    break
                pos = skip(pos + 1)
                value, end = decoder.raw_decode(body, pos)
            except ValueError:
                if members and isinstance(key, str) and key in FINDING_GROUPS and body[pos:pos + 1] == "[":
                    rows = []
                    pos = skip(pos + 1)
                    while pos < len(body):
                        try:
                            row, end = decoder.raw_decode(body, pos)
                        except ValueError:
                            if body[pos:pos + 1] == "{":
                                partial = entries(pos + 1, False)
                                if partial:
                                    rows.append(partial)
                            break
                        rows.append(row)
                        pos = skip(end)
                        if body[pos:pos + 1] != ",":
                            break
                        pos = skip(pos + 1)
                    found[key] = rows
                break
            delimiter = skip(end)
            if body[delimiter:delimiter + 1] not in (",", "}") and not isinstance(value, (str, list, dict)):
                break  # A trailing number could still acquire more digits.
            found[key] = value
            if body[delimiter:delimiter + 1] != ",":
                break
            pos = delimiter + 1
        return found

    def skip(pos):
        while pos < len(body) and body[pos].isspace():
            pos += 1
        return pos

    start = skip(0)
    return entries(start + 1, True) if body[start:start + 1] == "{" else {}


def concern_index(opinion, *, partial=False):
    """Preserve native row addresses and identify observations inherited from a prior subject."""
    group = "concerns" if opinion.get("concerns") or "comments" not in opinion else "comments"
    rows = finding_rows(opinion, group)
    entries = []
    for index, row in enumerate(rows[:24]):
        label = (row.get("title") or row.get("description") or row.get("summary") or row.get("concern_id")
                 if isinstance(row, dict) else row)
        entry = {"index": index, "title": _excerpt(label or "", 145)}
        if isinstance(row, dict) and row.get("unassessed_in_current_review") is True:
            entry["unassessed_in_current_review"] = True
        entries.append(entry)
    inherited = sum(isinstance(row, dict) and row.get("unassessed_in_current_review") is True for row in rows)
    result = {"finding_group": group, "entries": entries, "observed_rows" if partial else "row_count": len(rows)}
    reaffirmed = sum(isinstance(r, dict) and bool(r.get("revision_origin"))
                    and not r.get("unassessed_in_current_review") for r in rows)
    result.update(observed_current_count=len(rows) - inherited, newly_reported_count=len(rows) - inherited - reaffirmed,
                  reassessed_outstanding_count=reaffirmed)
    if inherited:
        result["unassessed_previous_count"] = inherited
    return result


def review_observations(opinion, *, partial=False):
    """Preserve actionable original wording and locations, including dissent."""
    observations = []
    candidates = []
    index_view = concern_index(opinion, partial=partial)
    current = index_view["finding_group"]
    for field in ("final_claim_checks", current, "published_findings", "revision_review.assessments"):
        rows = finding_rows(opinion, field)
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            if field == "final_claim_checks" and row.get("status") not in {"contradicted", "unverified"}:
                continue
            status = row.get("status")
            priority = (0 if status == "contradicted" or row.get("severity") in {"critical", "major", "blocker"}
                        else 2 if status == "unverified" else 1)
            if row.get("unassessed_in_current_review") is True:
                priority = 3
            candidates.append((priority, field, index, row))
    for _, field, index, row in sorted(candidates, key=lambda value: value[0])[:8]:
        observations.append({"field": field, "index": index, **{
            k: _excerpt(row[k], limit) for k, limit in (
                ("concern_id", 100), ("target_id", 100), ("location", 160),
                ("key", 120), ("text", 520),
                ("status", 32), ("disposition", 48), ("unassessed_in_current_review", 8),
                ("revision_disposition", 48), ("severity", 40), ("title", 170),
                ("description", 360), ("summary", 200), ("suggestion", 220),
                ("basis", 160), ("evidence", 180), ("rationale", 360), ("references", 200)
            ) if row.get(k)}})
    result = {"concern_index": index_view,
            **({"partial_window": True} if partial else {}),
            **{key: _excerpt(opinion[key], limit) for key, limit in (
                ("summary", 1000), ("verdict", 64), ("recommended_action", 200),
                ("review_scope", 200), ("critique_artifact_id", 180), ("subject_artifact_id", 180))
               if opinion.get(key)},
            **({"unverified_checks": _excerpt(opinion["unverified_checks"], 600)} if opinion.get("unverified_checks") else {}),
            **({"comments": _excerpt(opinion["comments"], 600)} if opinion.get("comments") and
               opinion.get("concerns") and opinion["comments"] != opinion["concerns"] else {}),
            "findings": observations, "finding_count": len(candidates)}
    if opinion.get("reused_existing_observation"):
        result["reused_existing_observation"] = True
        change = opinion.get("response_change")
        if isinstance(change, dict):
            result["response_change"] = {key: _excerpt(change[key], limit) for key, limit in (
                ("path", 600), ("reviewed_sha256", 80), ("current_sha256", 80),
                ("status", 40), ("next", 300)) if change.get(key)}
    # Leave room for the versioned tool envelope in the transported 12k excerpt.
    # Drop whole lower-priority detailed rows, retaining their native index.
    while observations and len(json.dumps(result, ensure_ascii=False)) > 9500:
        observations.pop()
    return result
