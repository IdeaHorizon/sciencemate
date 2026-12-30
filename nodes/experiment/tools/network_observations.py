"""Project observations from Experiment's existing records. Never compute a quota.

A search receipt can reflect multiple backends, redirected requests, retries
or cached results. A turn can end in a pause before the recorder runs. Only
the executor can establish the total across tools, jobs and children.
"""
from __future__ import annotations

from collections import Counter
from typing import Any


def web_receipt(name: str, result: Any) -> dict[str, Any]:
    """Keep only shared tool metadata. Do not copy URLs, queries or page text."""
    if not isinstance(result, dict):
        return {"status": "unknown"}
    receipt = {"status": result.get("status")}
    if name == "web_search":
        receipt["two_backends"] = ("ddg_fallback_reason" in result or
                                   ("ddg_error" in result and "baidu_error" in result))
    # A fallback may have succeeded after a rate-limited primary backend.
    if any(result.get(k) == "HTTP 429" for k in ("error", "ddg_fallback_reason", "ddg_error", "baidu_error")):
        receipt["http_code"] = 429
    return receipt


def network_note(records: list[dict[str, Any]]) -> str:
    """One bounded view for the next turn and the immutable delivery.

    Read transfer metrics only on settled actions. Never add their effect
    index a second time, or infer a missing metric from an old transcript.
    """
    counts: Counter[str] = Counter()
    limited = credentials = False
    for row in records:
        if row.get("kind") == "action_settled":
            facts = row.get("transfer")
            if not isinstance(facts, dict):
                continue
            for key in ("http_attempts", "git_network_invocations"):
                value = facts.get(key)
                if type(value) is int and value > 0:
                    counts[key] += value
            credentials |= facts.get("error_code") == "git_credentials_unavailable"
        elif row.get("kind") == "effect" and row.get("tool") in ("web_search", "web_fetch"):
            facts = row.get("result")
            if not isinstance(facts, dict):
                continue
            counts[row["tool"]] += 1
            if facts.get("two_backends"):
                counts["fallback"] += 1
        else:
            continue
        limited |= facts.get("http_code") == 429
    parts = []
    if limited:
        parts.append("已见 HTTP 429")
    if credentials:
        parts.append("Git 凭据读取失败，不能据此判断仓库是否存在")
    if counts["web_search"]:
        parts.append(f"搜索回执{counts['web_search']}份（双后端{counts['fallback']}份）")
    if counts["web_fetch"]:
        parts.append(f"网页回执{counts['web_fetch']}份")
    if counts["http_attempts"]:
        parts.append(f"文件下载尝试{counts['http_attempts']}次")
    if counts["git_network_invocations"]:
        parts.append(f"Git 联网命令派发{counts['git_network_invocations']}次")
    if not parts:
        return ""
    return "本节点已记录：" + "，".join(parts) + "。总请求数未知，不能按工具调用数证明守限。"
