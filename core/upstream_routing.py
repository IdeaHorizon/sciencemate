"""Dependency-based repair suggestions, never dispatch authority.

Artifact declarations can identify useful candidate nodes. They do not prove
where a failure originated, require a redirect, or confer a review permit.
"""
from __future__ import annotations

import logging

log = logging.getLogger("upstream_routing")

# 研究流水线的常规顺序（依赖图推不出时的兜底候选，按"越靠上游越靠前"排）
PIPELINE_ORDER: tuple[str, ...] = (
    "literature", "analysis", "data", "experiment", "observation", "derivation",
    "postprocess", "writing",
)


def _load(node_type: str):
    from core.loader import load_harness
    try:
        return load_harness(node_type)
    except Exception as e:      # 节点缺失/yaml 坏了不该炸掉调度
        log.debug("load_harness(%s) failed: %s", node_type, e)
        return None


def producer_map() -> dict[str, str]:
    """artifact_type → 产出它的 node_type（同类型多产者时取流水线更上游的）。"""
    out: dict[str, str] = {}
    for nt in PIPELINE_ORDER:
        h = _load(nt)
        if h is None:
            continue
        for t in (h.required_output_artifact_types or []):
            out.setdefault(t, nt)      # PIPELINE_ORDER 保证先到者更上游
    return out


def upstream_candidates(node_type: str) -> list[str]:
    """给定节点的上游候选（依赖图优先，其次流水线顺序），已去重去自身。

    依赖图：本节点 required_input_artifact_types 的产出者。
    兜底：流水线里排在它前面的所有现有节点 —— 覆盖"真正症结不在直接
    上游"的情况（如 writing 的引用问题其实要回 literature）。
    """
    from core.loader import node_is_runnable
    from core.naming import canonical_node_type

    node_type = canonical_node_type(node_type)
    h = _load(node_type)
    prod = producer_map()
    ordered: list[str] = []

    def _add(n: str) -> None:
        # Scientific repair can be performed by a service too. A result's
        # role must never decide whether it can repair the current problem.
        if n and n != node_type and n not in ordered and node_is_runnable(n):
            ordered.append(n)

    if h is not None:
        for t in (h.required_input_artifact_types or []):
            _add(prod.get(t) or "")
    if node_type in PIPELINE_ORDER:
        idx = PIPELINE_ORDER.index(node_type)
        for n in PIPELINE_ORDER[:idx]:
            _add(n)
    return ordered


def infer_redirect_target(node_type: str) -> str | None:
    """依赖图能唯一确定的直接上游（用于 reviewer 漏填 target 时的补全）。

    只在**唯一**候选时返回；有歧义就返回 None，交由上层显式选择 ——
    宁可要一次澄清，也不要猜错方向后又白跑一轮。
    """
    cands = upstream_candidates(node_type)
    return cands[0] if len(cands) == 1 else None
