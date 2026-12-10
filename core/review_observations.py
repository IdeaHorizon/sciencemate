"""A bounded reading view of an opinion. Its native record owns every finding."""
from __future__ import annotations

import json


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
