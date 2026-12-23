"""Relate a proposed article to questions actually adjudicated by Analysis.

A successful task or a refuted prediction alone says nothing about the value
of a paper. An exclusion, mechanism or other new claim deserves its own test.
"""

from __future__ import annotations

from core import research_issues
from core import research_state_reader as reader
from core.artifact_provenance import true_producer
from core.research_learning import digest
from core.scientific_questions import substance
from shared.lib.artifact_policy import is_empirical_result, research_evidence_role

PROPERTIES = {
    "supported_question_ids": {
        "type": "array",
        "items": {"type": "string"},
        "uniqueItems": True,
        "description": (
            "In continuous research with registered questions, identify the "
            "supported results this article relies on. Cite their original "
            "sources in evidence_paths or artifact_ids."
        ),
    },
    "unresolved_impact": {
        "type": "string",
        "description": (
            "When other questions failed, are unresolved or were withdrawn, "
            "explain what changes and why the proposed contribution still stands."
        ),
    },
}
NO_SUPPORT = (
    "当前登记的问题还没有一项得到支持。先暂停整稿，回到原始记录。无定论可能源于没有实际检验、"
    "精度不足或设计无法区分解释。原预测落空也可能暴露一个更有价值的现象。"
    "自由选择追查异常、修正方法、重新调研或另立问题，直接开展有信息量的研究。"
    "若可靠反证排除了重要解释，明确排除的范围和价值，保留原判决，"
    "以有原件支持的独立命题记录新认识。不能把未检出当作不存在，也不能靠改标签、缩小措辞或列为局限成文。"
)
_UNAVAILABLE = "无法核实本研究的问题记录。先恢复或核对记录，同时继续不依赖这些材料的研究。"


def questions(versions):
    """Read the latest judgments from one already scoped Analysis history."""
    if not versions:
        return {}
    version, record = versions[-1]
    meta = reader.metadata_of(record)
    if not meta.get("hypotheses"):
        return {}
    if true_producer(record)[0] != "analysis":
        raise ValueError("Unattributed research state")
    results = {}
    for row in meta["hypotheses"]:
        key = row["id"].strip()
        if not key or key in results:
            raise ValueError("Ambiguous research question")
        pins = reader.question_pins(meta, row)
        results[key] = reader.judgment_from_row(
            version,
            meta.get("protocol_version"),
            row,
            file_pins=pins.get("file_evidence_pins"),
            artifact_pins=pins.get("artifact_evidence_pins"),
        )
    return results


def _usable(state, row, evidence):
    """The reviewer and the question must have inspected the same original bytes."""
    from core.kb_file_evidence import file_is_current, pinned_artifact_record

    # Reviewing just one exhibit cannot conceal that a companion source changed.
    if not all(file_is_current(state, p) for p in row.get("file_pins", ())) or not all(
        pinned_artifact_record(state, p) for p in row.get("artifact_pins", ())
    ):
        return False
    for observed in evidence:
        if observed.get("status") != "available":
            continue
        for pin in row.get("file_pins", ()):
            if (
                pin.get("sha256")
                and pin["sha256"] == observed.get("sha256")
                and pin["project_path"] == observed.get("project_path")
            ):
                return True
        for pin in row.get("artifact_pins", ()):
            if (
                pin.get("sha256")
                and pin["sha256"] == observed.get("content_hash")
                and pin["artifact_id"] == observed.get("artifact_id")
                and pin["version"] == observed.get("version")
            ):
                kind = (state.read_artifact(pin["artifact_id"]) or {}).get("type")
                if research_evidence_role(kind) == "result" or is_empirical_result(kind):
                    return True
    return False


def check(state, assessment=None):
    """Return a binding and (when needed) the next research advice.

    The same comparison is performed at review and again at manuscript dispatch.
    Source freshness is verified by manuscript_evidence._current_sources.
    """
    try:
        records = questions(research_issues.scoped_versions(state))
        if not records:
            return None, ""
        binding = digest({k: substance(row) for k, row in records.items()})
        supported = {k for k, row in records.items() if row["status"] == "supported"}
        summary = (
            "原问题判断（仅供查证） "
            + "，".join(f"{k[:60]} {row['status']}" for k, row in list(records.items())[:20])
            + "。"
        )
        if not supported:
            return binding, summary + NO_SUPPORT
        case = (assessment or {}).get("manuscript_case") or {}
        ids = case.get("supported_question_ids")
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(k, str) or k not in supported for k in ids)
        ):
            return binding, summary + (
                "整稿需在 manuscript_case.supported_question_ids 关联真正支持核心贡献的问题，"
                "用 evidence_paths 或 artifact_ids 同时引用其原件。若其他问题未获支持，"
                "在 unresolved_impact 说明如何影响结论。若无法独立成立，优先重新研究。"
            )
        impact = case.get("unresolved_impact")
        if len(supported) < len(records) and not (isinstance(impact, str) and impact.strip()):
            return (
                binding,
                summary
                + "请用 unresolved_impact 解释其余判断对拟写主张的影响。依据不足就继续研究。",
            )
        if not all(
            _usable(state, records[k], assessment.get("evidence_observations") or []) for k in ids
        ):
            return binding, summary + (
                "缺少与所选问题同版的证据。核实原始材料和分析判断，必要时补做检验，"
                "用 update_research_state 登记可核对的原件，再让成文复核引用这些原件。"
            )
        return binding, ""
    except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError):
        return None, _UNAVAILABLE
