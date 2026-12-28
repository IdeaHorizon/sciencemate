"""A read-only, paged publication packet and its editorial handoff contract."""

from __future__ import annotations

import json

from shared.lib.schema_check import schema_errors


def sections(packet):
    # The section name selects supplied JSON, never a path on the host.
    return {
        key: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        for key, value in packet["publication"].items()
    }


def _record(**fields):
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": fields,
        "required": list(fields),
    }


def _text(description):
    return {"type": "string", "minLength": 1, "description": description}


_ACTION = _record(
    owner={"type": "string", "enum": ["writing", "analysis", "postprocess"]},
    location=_text("章节、页码、图表编号或证据位置。"),
    problem=_text("具体缺口及其如何影响理解或推断。"),
    request=_text("建议主笔协调的下一步，注明依据和要核对的结果。"),
)
REVIEW_SCHEMA = _record(
    contribution=_text("本稿回答的问题、贡献和证据允许的最强表述。"),
    argument=_text("指出关键比较、推断边界、反例和具体编排取舍。"),
    displays=_text("图表的必要性、图注和页面可读性，列明依据和未观察部分。"),
    evidence=_text("主张所依赖的材料、方法与可复现性，指出仍缺的证据。"),
    actions={"type": "array", "items": _ACTION, "description": "仅列仍需处理的事项，无则 []。"},
)


def review_errors(value):
    errors = schema_errors(REVIEW_SCHEMA, value, "publication_review")
    # The shared schema subset checks required fields but permits extra ones.
    if not errors and (
        not isinstance(value["actions"], list)
        or value.keys() != REVIEW_SCHEMA["properties"].keys()
        or any(item.keys() != _ACTION["properties"].keys() for item in value["actions"])
    ):
        errors.append("Use only the declared publication_review fields and a list of actions.")
    return errors
