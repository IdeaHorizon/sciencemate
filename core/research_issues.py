"""Scientific questions persist independently of which worker last ran.

The Analysis-owned research_state is the sole writer. A branch may be abandoned
and revisited, but a change of plan is never evidence for resolving a question.
"""

from __future__ import annotations

import hashlib
import json

from core import research_state_reader as reader
from core.artifact_provenance import true_producer
from core.naming import canonical_node_type
from core.study_history import working_study_scope


def enabled(state):
    from core.continuous_research import enabled as continuous

    hooks = getattr(state, "hook_state", None)
    return bool(hooks and (continuous(state) or hooks.get("continuous_research_context") is True))


_ID = {"type": "string", "maxLength": 80}
_TEXT = {"type": "string", "maxLength": 800}
_ISSUE = {
    "id": _ID,
    "question_id": _ID,
    "claim": _TEXT,
    "question": _TEXT,
    "role": {"type": "string", "enum": ["open", "critical"]},
    "why_it_matters": _TEXT,
}
_DIRECTION = {
    "id": _ID,
    "question": _TEXT,
    "reason": _TEXT,
    "next_test": _TEXT,
    "status": {
        "type": "string",
        "enum": [
            "idea",
            "exploring",
            "active",
            "paused",
            "superseded",
            "rejected",
        ],
    },
}
_SCOPE = ("working_study_scope", "protocol_version")
_IDENTITY = ("id", "question", "question_id", "claim")


def _updates(fields, description):
    return {
        "type": "array",
        "description": description,
        "maxItems": 32,
        "items": {
            "type": "object",
            "properties": fields,
            "required": ["id"],
            "additionalProperties": False,
        },
    }


UPDATE_SCHEMA = {
    "issue_updates": _updates(
        _ISSUE,
        "仅持续科研，按需追踪。新问题给稳定 id、question、关联主张 claim，"
        "可关联在册 question_id。影响结论的缺口标 critical，其他默认 open。"
        "只传变化项。更换问题用新 id，解决依据留给科学复核。",
    ),
    "direction_updates": _updates(
        _DIRECTION,
        "仅持续科研，值得保留的灵感给 id、question，默认 idea。"
        "按 id 更新有变化的 status、reason 或 next_test。允许并行探索和重新激活。",
    ),
}


def fingerprint(issue):
    """Notes can evolve without retroactively changing a test's subject."""
    bound = {k: issue.get(k) for k in (*_SCOPE, *_IDENTITY, "role")}
    return hashlib.sha256(
        json.dumps(bound, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def scoped_versions(state, versions=None):
    """Read metadata without reconstructing every historical body from Git."""
    if versions is None:
        if getattr(state, "project_worktree", None):
            from core.ledger import workspace_store

            head = workspace_store(state.project_worktree).head(reader.HEAD_STEM)
        elif hasattr(state, "artifact_head"):
            head = state.artifact_head(reader.HEAD_STEM)
        else:
            head = None
        if head:
            versions = [(reader.version_of(row), row) for row in head.saves]
        elif not hasattr(state, "artifact_head") and hasattr(state, "artifact_versions"):
            versions = reader.versions_for_state(state)
    if not versions:
        return []
    scope = working_study_scope(state)
    return [
        (version, record)
        for version, record in versions
        if reader.metadata_of(record).get("working_study_scope") == scope
    ]


def _clean(row, fields):
    if not isinstance(row, dict) or not row.get("id") or row.keys() - fields.keys():
        raise ValueError("请给稳定 id，只传工具声明的字段。")
    clean = {}
    for key, value in row.items():
        spec = fields[key]
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > spec.get("maxLength", 80)
            or (spec is _ID and not value.isprintable())
            or ("enum" in spec and value.strip() not in spec["enum"])
        ):
            raise ValueError(f"研究记录中 {key} 的内容无效或超过长度限制。")
        clean[key] = value.strip()
    return clean


def current(state, *, versions=None):
    """A legacy or non-continuous save cannot silently cancel earlier issues."""
    result = {"issues": [], "directions": [], "version": None, "protocol_version": None}
    for version, record in reversed(scoped_versions(state, versions)):
        meta = reader.metadata_of(record)
        if "research_issues" not in meta and "research_directions" not in meta:
            continue
        if canonical_node_type(true_producer(record)[0] or "") != "analysis":
            raise ValueError("无法核实研究问题的 Analysis 来源。")
        for key, fields in (("issues", _ISSUE), ("directions", _DIRECTION)):
            rows = meta.get("research_" + key, [])
            if not isinstance(rows, list):
                raise ValueError("无法核实已有研究记录。")
            seen = set()
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or row.get("working_study_scope") != meta["working_study_scope"]
                ):
                    raise ValueError("无法核实研究记录的归属。")
                item = _clean({k: v for k, v in row.items() if k not in _SCOPE}, fields)
                if (
                    item["id"] in seen
                    or not item.get("question")
                    or (fields is _ISSUE and not (item.get("claim") and item.get("role")))
                    or (fields is _DIRECTION and not item.get("status"))
                ):
                    raise ValueError("研究记录缺少必要信息或存在重复 id。")
                seen.add(item["id"])
            result[key] = rows
        result.update(version=version, protocol_version=meta.get("protocol_version"))
        break
    return result


def _merge(existing, updates, fields, scope, question_ids):
    if updates is None:
        return existing
    if not isinstance(updates, list) or len(updates) > 32:
        raise ValueError("每次更新用数组传入至多 32 条变动。")
    merged = {r["id"]: r for r in existing}
    seen = set()
    for patch in updates:
        delta = _clean(patch, fields)
        key = delta["id"]
        if key in seen:
            raise ValueError(f"本次重复更新 {key}。")
        seen.add(key)
        previous = merged.get(key)
        row = {**(previous or scope), **delta}
        if not row.get("question"):
            raise ValueError(f"新记录 {key} 需要 question。")
        if previous and any(previous.get(k) != row.get(k) for k in _IDENTITY):
            raise ValueError(f"{key} 已绑定原问题。新问题或新主张请另用 id。")
        if fields is _ISSUE:
            row.setdefault("role", "open")
            if not row.get("claim"):
                raise ValueError(f"新问题 {key} 需要关联的主张 claim。")
            if not previous and "question_id" in row and row["question_id"] not in question_ids:
                raise ValueError(f"{key} 关联的 question_id 不在本次研究假设中。")
            if previous and previous["role"] == "critical" and row["role"] != "critical":
                raise ValueError(
                    f"{key} 是关键缺口。请在成文复核中说明解决依据或新主张为何不再依赖它。"
                )
        else:
            row.setdefault("status", "idea")
        merged[key] = row
    return list(merged.values())


def updated_records(state, versions, protocol, hypotheses, issue_updates, direction_updates):
    """The workspace mutation lease serializes read/merge/save across Analysis calls."""
    prior = current(state, versions=versions)
    scope = {"working_study_scope": working_study_scope(state), "protocol_version": protocol}
    ids = {str(h["id"]).strip() for h in hypotheses}
    issues = _merge(prior["issues"], issue_updates, _ISSUE, scope, ids)
    directions = _merge(prior["directions"], direction_updates, _DIRECTION, scope, ids)
    if not issues and not directions:
        return {}
    return {"research_issues": issues, "research_directions": directions}
