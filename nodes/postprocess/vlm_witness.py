"""Optional observation parsing/rubric helpers, without transport or workflow authority.

Actual figure inspection uses the shared visual-source capability. The former
node-owned HTTP/retry/confirmation/adjudication pipeline has been removed.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from .contracts import (
    VisualContractError,
    normalize_region,
    record_check_finding,
)

_RUBRIC_DIR = Path(__file__).resolve().parent / "reviewer" / "rubrics"


def _rubric_checks(rubric_id: str) -> list[str]:
    path = (_RUBRIC_DIR / f"{rubric_id}.yaml").resolve()
    if _RUBRIC_DIR.resolve() not in path.parents or not path.exists():
        raise VisualContractError(f"review rubric {rubric_id!r} is not installed")
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise VisualContractError(f"review rubric {rubric_id!r} is unreadable") from exc
    if not isinstance(value, dict) or value.get("rubric_id") != rubric_id:
        raise VisualContractError(f"review rubric {rubric_id!r} has an invalid identity")
    checks = value.get("checks")
    if (
        not isinstance(checks, list)
        or not checks
        or not all(isinstance(item, str) for item in checks)
    ):
        raise VisualContractError(f"review rubric {rubric_id!r} has no valid checks")
    return checks


def review_checklist(
    visual_kind: str,
    *,
    composition: bool,
    publication: bool = False,
) -> list[str]:
    """Load the versioned rubric files used for the actual VLM call."""

    family = "composite" if composition else visual_kind
    if family not in {
        "quantitative",
        "scientific_image",
        "spatial_3d",
        "molecular_material",
        "particle_trajectory",
        "geospatial_field",
        "electronic_structure",
        "schematic",
        "generative_illustration",
        "composite",
    }:
        family = "base"
    checks = _rubric_checks("base")
    if family != "base":
        checks.extend(_rubric_checks(family))
    if publication:
        checks.extend(_rubric_checks("publication_design"))
    return list(dict.fromkeys(checks))


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            raise VisualContractError("reviewer response contains no JSON object")
        try:
            value = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise VisualContractError("reviewer response JSON is truncated or invalid") from exc
    if not isinstance(value, dict):
        raise VisualContractError("reviewer response must be a JSON object")
    return value


def _validate_observations(
    value: dict[str, Any],
    expected_panel: str,
    allowed_panel_ids: list[str] | None = None,
    *,
    sink: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    # 判决拆除批 2（verdicts_postprocess.md reviewer 节）：检查照跑，判决取消。
    # 越界内容剥离 + 记账，不再拒绝整份响应；findings 落进 `sink`
    # （调用方把它并进该次 review 的 attempt/结果账）。
    sink = sink if sink is not None else {}
    observations = value.get("observations")
    if not isinstance(observations, list):
        raise VisualContractError("reviewer response needs an observations array")
    if len(observations) > 8:
        dropped = len(observations) - 8
        record_check_finding(
            sink,
            collector="OB-CAPACITY",
            message=f"已截断 {dropped} 条：观察超出 8 条容量上限，保留前 8 条",
            truncated=dropped,
            kept=8,
        )
        observations = observations[:8]
    out = []
    for index, raw in enumerate(observations):
        if not isinstance(raw, dict):
            raise VisualContractError("each reviewer observation must be an object")
        forbidden = {
            "confidence",
            "severity",
            "verdict",
            "rule_ref",
            "required_fix",
            "required_action",
        } & set(raw)
        if forbidden:
            # 观察员越权判决字段：剥离（不进最终观察记录）+ 记账，不拒绝
            # （wangd 拍板，verdicts_postprocess.md reviewer:249）。
            record_check_finding(
                sink,
                collector="OB-REVIEWER-ROLE",
                message=(
                    "observation carried judgment fields outside the reviewer's "
                    "observation role; the fields were stripped and never entered "
                    "the recorded observation"
                ),
                stripped_fields=sorted(forbidden),
                observation_index=index,
            )
        panel_id = str(raw.get("panel_id") or expected_panel)
        allowed = set(allowed_panel_ids or [expected_panel])
        if panel_id not in allowed:
            # 观察指向不在本次审查范围内的 panel：剥离该条 + 记账，不作废整份
            # 响应（判决拆除三波，vlm_witness:280 降格，与 forbidden 字段同形）。
            record_check_finding(
                sink,
                collector="OB-REVIEWER-ROLE",
                message=(
                    f"observation addressed panel_id={panel_id!r} outside the reviewed "
                    f"set {sorted(allowed)!r}; the observation was stripped"
                ),
                observation_index=index,
                panel_id=panel_id,
            )
            continue
        observation = str(raw.get("observation") or "").strip()
        if not observation:
            # 空文本的观察什么也没说：跳过 + 记账（计入调用方的丢弃数），
            # 不作废整份响应（vlm_witness:285 降格）。
            record_check_finding(
                sink,
                collector="OB-MALFORMED-OBSERVATION",
                message="observation text is empty; the observation was skipped",
                observation_index=index,
            )
            continue
        absence_claim = re.search(
            r"\b(?:not|isn't|is not|no)\s+(?:visibly\s+|being\s+)?"
            r"(?:clipped|cropped|cut off|overlapping|occluded|illegible)\b|"
            r"\bfully rendered and legible\b|\brather than being (?:clipped|cropped)\b",
            observation,
            re.IGNORECASE,
        )
        if absence_claim:
            # "无缺陷"式观察走既有的静默丢弃路径（与下方 clean_claim 同一条），
            # 不拒绝：正则判词会误伤真实缺陷描述（reviewer:269 删）。
            # 丢弃量由调用方按响应长度差如实记进
            # discarded_nondefect_observation_count。
            continue
        tonal_preference = re.search(
            r"compressed (?:luminance|tonal|dynamic) range|"
            r"(?:luminance|tonal|dynamic) range (?:is|appears) compressed|"
            r"(?:no|without|lacks?) (?:true |deep )?(?:blacks?|whites?)|"
            r"no use of.*(?:black|white).*(?:tonal|dynamic|scale)|"
            r"(?:not|does not) (?:use|span).*(?:full|complete).*(?:tonal|dynamic|0.{0,3}255)",
            observation,
            re.IGNORECASE,
        )
        material_loss = re.search(
            r"lost|erased|obscur|indistinguish|invisible|unread|clipp|saturat|crush",
            observation,
            re.IGNORECASE,
        )
        if tonal_preference and not material_loss:
            # Scientific images are not required to occupy the full 0..255
            # range. Without visible loss of structure this is a display-style
            # preference, not a defect.
            continue
        clean_claim = re.search(
            r"\b(?:is|are)\s+(?:present(?:,|\s+and)?\s*)?"
            r"(?:clearly\s+)?(?:visible|legible|readable)\b|"
            r"\bgood (?:local )?contrast\b|\bas expected\b|"
            r"\bclearly rendered\b",
            observation,
            re.IGNORECASE,
        )
        defect_signal = re.search(
            r"clip|crop|cut off|overlap|occlu|illegib|unread|low contrast|"
            r"barely|indistinguish|saturat|washed|crushed|missing|misalign|"
            r"cross|intersect|crowd|small|domin|unbalanc|inconsisten|"
            r"截断|遮挡|不可读|低对比|过曝|缺失|错位|交叉|拥挤",
            observation,
            re.IGNORECASE,
        )
        if clean_claim and not defect_signal:
            continue
        if re.search(
            r"rather than (?:a )?(?:uniform|random).*(?:scatter|distribution)|"
            r"expected (?:scatter|distribution|data) (?:shape|pattern)",
            observation,
            re.IGNORECASE,
        ):
            # 评判科学数据分布越出观察员职权：剥离该观察 + 记账，不拒绝
            # （reviewer:318，同 249 的剥离形态）。
            record_check_finding(
                sink,
                collector="OB-REVIEWER-ROLE",
                message=(
                    "observation judges the scientific data distribution rather "
                    "than a rendering defect; the observation was stripped"
                ),
                observation_index=index,
            )
            continue
        region = normalize_region(raw.get("region"), sink=sink, observation_index=index)
        visible = raw.get("visible_elements") or []
        if not isinstance(visible, list):
            # 非数组置空 + 记账，不作废整份响应（vlm_witness:357 降格）。
            record_check_finding(
                sink,
                collector="OB-MALFORMED-OBSERVATION",
                message="visible_elements was not an array; recorded as empty",
                observation_index=index,
                supplied=str(visible)[:200],
            )
            visible = []
        out.append(
            {
                "panel_id": panel_id,
                "region": region,
                "observation": observation,
                "visible_elements": [str(item) for item in visible[:12]],
            }
        )
    return out


def _review_prompt(
    *,
    panel_id: str,
    intent: str,
    checklist: list[str],
    composition: bool,
    review_context: dict[str, Any] | None = None,
    allowed_panel_ids: list[str] | None = None,
) -> str:
    scope = "the entire multi-panel composition" if composition else f"panel {panel_id}"
    context = review_context or {}
    pass_instruction = str(context.get("instruction") or "").strip()
    serialized_context = {key: value for key, value in context.items() if key != "instruction"}
    instruction_text = (
        f"Pass-specific instruction: {pass_instruction} " if pass_instruction else ""
    )
    return (
        "You are an independent scientific-figure visual inspector. Inspect "
        f"{scope} at the supplied final rendering. The intended message is: {intent!r}. "
        "Report only visible defects; do not infer statistical correctness, source fidelity, "
        "or hidden causes. Describe the visible phenomenon rather than prescribing a fix. "
        "Do not report clusters, bands, gaps, outliers, trends, or other data-distribution "
        "patterns as defects; those may be genuine observations. "
        "Do not require a scientific image to use the full 0–255 tonal range or contain true "
        "black and white; report contrast only when visible scientific structure or an expected "
        "annotation is materially indistinguishable. "
        "This is direct visual extraction, not an open-ended reasoning task. Do not provide "
        "analysis or chain-of-thought. Return at most eight high-value observations and keep the "
        "JSON under 500 tokens whenever possible. "
        "Do not demand a title, legend, scale bar, colorbar, or annotation unless the supplied "
        "annotation contract marks it as expected. Do not treat intentional whitespace as a "
        "defect; "
        "report it only when the visible balance or reading order is materially impaired. "
        "If nothing is visibly wrong, return an empty observations array. "
        "Before returning an empty array, compare every declared expected annotation with the "
        "visible rendering and perform each relevant checklist item once; publication-design "
        "defects count as visible defects even when no glyph is clipped. "
        "The first supplied image is the authoritative full rendering. If a second image is "
        "present, it is a non-contrast-adjusted inspection board of enlarged TOP, BOTTOM, LEFT, "
        "RIGHT, CENTER, "
        "and LOWER RIGHT crops from the same rendering; use it only to inspect small details and "
        "report normalized coordinates relative to the first image. Do not report the inspection "
        "board labels or crop boundaries as defects. "
        f"{instruction_text}"
        f"Allowed panel_id values: {json.dumps(allowed_panel_ids or [panel_id])}. "
        f"Review context: {json.dumps(serialized_context, ensure_ascii=False)}. "
        f"Checklist: {json.dumps(checklist, ensure_ascii=False)}. "
        'Return ONLY compact JSON: {"observations":[{"panel_id":"'
        f'{panel_id}","region":{{"x":0.0,"y":0.0,"w":0.1,"h":0.1}},'
        '"observation":"visible phenomenon","visible_elements":["element"]}]} . '
        "Coordinates are normalized to the supplied image."
    )


_RULES = [
    (
        re.compile(
            r"overplot|overcrowd|too many points|dense points|"
            r"dense (?:cloud|field|mass) of (?:points|marks)|"
            r"points? (?:merge|merging|form(?:s|ing)? (?:an? )?(?:solid )?blob)|"
            r"点.*(拥挤|重叠)",
            re.I,
        ),
        "base.overplotting",
        "major",
        "reduce display-level point occlusion without changing data meaning",
    ),
    (
        re.compile(
            r"saturat|washed[- ]out|blown[- ]out|whiteout|near[- ]white|"
            r"uniform(?:ly)? (?:bright|white)|crushed.*contrast|crushed highlight|"
            r"high[- ]end.*clipp|luminance clipp|clipped highlight|"
            r"lost (?:visible )?(?:detail|structure).*(?:bright|white)|过曝|高光.*丢失",
            re.I,
        ),
        "scientific_image.saturation",
        "major",
        "restore visible image structure using a declared display window",
    ),
    (
        re.compile(
            r"\boverlap\w*|\bcover(?:s|ed|ing)?\b|\bocclu\w*|遮挡|盖住|重叠",
            re.I,
        ),
        "base.visual_occlusion",
        "major",
        "restore visibility of the obscured scientific content",
    ),
    (
        re.compile(
            r"clip|cut off|cropp|truncat|cut (?:at|by).*(?:edge|bound)|截断|裁掉|切掉",
            re.I,
        ),
        "base.clipping",
        "major",
        "keep all labels and marks inside the final canvas",
    ),
    (
        re.compile(
            r"unreadable|illegible|too small|small font|difficult to read|hard to read|"
            r"reducing legibility|看不清|不可读|太小",
            re.I,
        ),
        "base.legibility",
        "major",
        "make the affected content legible at final size",
    ),
    (
        re.compile(
            r"contrast|indistinguishable|barely distinguishable|pale|nearly invisible|"
            r"color|only by hue|hue alone|颜色|仅.*色相|对比度|分不清",
            re.I,
        ),
        "base.accessibility",
        "major",
        "restore distinguishability without changing data meaning",
    ),
    (
        re.compile(
            r"misalign|alignment|not .*aligned|uneven|unequal panel (?:height|width)|错位|未对齐",
            re.I,
        ),
        "base.alignment",
        "minor",
        "align the affected visual elements",
    ),
    (
        re.compile(
            r"hierarchy|compete.*(attention|title)|dominates?.*(figure|plot)|视觉层级|喧宾夺主",
            re.I,
        ),
        "base.hierarchy",
        "minor",
        "restore a restrained hierarchy that prioritizes scientific content",
    ),
    (
        re.compile(
            r"heavy grid|dense grid|thick grid|gridlines?.*(?:dominant|heavy|thick|dense|"
            r"compete|distract)|(?:decorative|ornamental).*(?:frame|title|element)|"
            r"网格.*(?:过重|密集|抢眼)|装饰.*(?:过多|干扰)",
            re.I,
        ),
        "publication.excessive_ornament",
        "minor",
        "reduce non-data ornament and keep grid lines subordinate to scientific marks",
    ),
    (
        re.compile(
            r"white ?space|empty space|unbalance|breathing room|gutter|spacing|留白|间距",
            re.I,
        ),
        "base.spacing_balance",
        "minor",
        "rebalance spacing without compressing or decorating scientific content",
    ),
    (
        re.compile(
            r"missing.*(label|legend|title)|"
            r"(?:no|without|lacks?|absent|not visible).*(label|legend|title)|"
            r"(?:label|legend|title).*(?:missing|absent|not visible)|"
            r"缺少.*(标签|图例|标题)",
            re.I,
        ),
        "base.annotation_missing",
        "major",
        "add the missing explanatory annotation from the plan",
    ),
    (
        re.compile(
            r"inconsistent typography|typograph(?:y|ic).*(?:inconsisten|mismatch)|"
            r"different typeface|font mismatch|inconsistent naming|"
            r"naming convention.*inconsisten|字体.*(不一致|不同)",
            re.I,
        ),
        "base.typography_consistency",
        "minor",
        "use a consistent type system across the final composition",
    ),
    (
        re.compile(r"break|discontin|断裂|中断", re.I),
        "base.visible_discontinuity",
        "major",
        "inspect the affected region and restore continuous visibility",
    ),
    (
        re.compile(
            r"(?:edge|connector|arrow|line).*(?:cross|intersect)|"
            r"(?:cross|intersect).*(?:edge|connector|arrow|line)|边.*交叉|连线.*交叉",
            re.I,
        ),
        "schematic.edge_crossing",
        "major",
        "reroute unrelated connectors so their correspondence is unambiguous",
    ),
]


def map_observations(observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    findings = []
    for observation in observations:
        text = observation["observation"]
        rule_ref, severity, action = (
            "base.visible_issue",
            "minor",
            "resolve the visible issue without changing scientific meaning",
        )
        for pattern, candidate_rule, candidate_severity, candidate_action in _RULES:
            if pattern.search(text):
                rule_ref, severity, action = candidate_rule, candidate_severity, candidate_action
                break
        finding_id = (
            "finding_"
            + hash_json(
                {
                    "panel_id": observation["panel_id"],
                    "region": observation["region"],
                    "rule_ref": rule_ref,
                }
            ).split(":", 1)[1][:10]
        )
        findings.append(
            {
                "finding_id": finding_id,
                "panel_id": observation["panel_id"],
                "region": observation["region"],
                "observation": text,
                "severity": severity,
                "rule_ref": rule_ref,
                "required_action": action,
                "mapping_source": "deterministic_rubric",
            }
        )
    return findings


# 判决拆除 A 刀：verdict_for（approve/minor_revision/major_revision 词表）已
# 删除 —— VLM 是证人不是盖章岗，观察进 findings，改不改归 agent。
