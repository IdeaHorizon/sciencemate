"""Keep the last model turn from detaching an index-generated review."""
import re

from core.llm import LLMMessage
from core.loop_hooks import HookContext, LoopHook, register_loop_hook


def _review_edits(ctx: HookContext):
    edits = {row["args"].get("name"): row["args"].get("content") for row in ctx.tool_call_records
             if row["name"] == "save_artifact" and row["args"].get("artifact_type") == "survey_report"}
    if not edits:
        return
    from .tools.reading import _manifest, synchronize_review

    state = ctx.state
    updated = False
    indexes = state.list_artifacts("literature_index", own_only=True)
    references = {}
    for report in state.list_artifacts("survey_report", own_only=True):
        text = edits.get(report["name"])
        if not isinstance(text, str) or any(i["name"] == report["name"] for i in indexes):
            continue
        # Only a new model edit explicitly citing one local index. Leave
        # unrelated notes, ambiguous references and manual file edits alone.
        links = [i["id"] for i in indexes if re.search(r"(?<![\w-])" + re.escape(i["id"]) + r"(?![\w-])", text)]
        current = state.read_artifact(report["id"])
        if len(links) == 1 and current and current["content"] == text:
            references.setdefault(links[0], []).append((report["id"], current))
    for index in indexes:
        aliases = references.get(index["id"], [])
        if index["name"] not in edits and not aliases:
            continue
        if not (state.read_artifact(index["id"]) or {}).get("metadata", {}).get("managed_review"):
            continue
        if synchronize_review(state, index["id"], _manifest(state, index["id"]), aliases=aliases):
            updated = True
    if updated:
        return LLMMessage(role="system", content=(
            "Review draft retained in version history. The survey and handoff already exist and follow the "
            "reading index. Do not save a second survey under another name. Use save_literature_reading "
            "for evidence corrections. If only the wording changed, finish without rewriting the artifacts."))


def _finish_text(result, reviews, coverage):
    """Do not re-introduce an unverified conclusion in the last free-form answer."""
    from .tools.citation_review import qualified_text

    if getattr(result, "status", "") != "completed" or not getattr(result, "final_text", ""):
        return
    texts = []
    for index, manifest in reviews:
        progress = manifest.get("screening_coverage") or {}
        pending = any(c["status"] == "unknown" for paper in manifest["papers"]
                      for c in paper.get("claim_checks", ()))
        uncertain = any(row["decision"] == "unknown" for row in manifest.get("key_citations", ()))
        incomplete = progress.get("unscreened") or progress.get("source_incomplete")
        if not (pending or uncertain or incomplete):
            continue
        lines = [manifest.get("synthesis") or "这份综述仍有待核实的问题。"]
        if progress:
            lines.append(f"本次返回的候选去重后共 {progress['candidates']} 条，"
                         f"已筛选 {progress['screened']} 条，未筛选 {progress['unscreened']} 条。")
            if progress.get("source_incomplete"):
                lines.append("部分来源没有完成检索。")
        if uncertain:
            lines.append("部分关键引文尚未与独立原文核对。")
        lines.append(f"可查看阅读索引 {index['id']} 和对应综述。")
        texts.append("\n".join(lines))
    if texts:
        result.final_text = "\n\n".join(texts)
    elif coverage and (coverage["unscreened"] or coverage["source_incomplete"]):
        result.final_text = qualified_text(result.final_text, True)


def _last_results(ctx: HookContext, result):
    """A late retrieval can consume the final turn. Never start another query here."""
    from .tools.candidate_review import CandidatePool
    from .tools.finalize_evidence_package import refresh_bound_packages
    from .tools.reading import _manifest, synchronize_review

    state = ctx.state
    pool = CandidatePool(state, terminal_cause=getattr(result, "terminal_cause", None))
    reviews = []
    for index in state.list_artifacts("literature_index", own_only=True):
        if not (state.read_artifact(index["id"]) or {}).get("metadata", {}).get("managed_review"):
            continue
        manifest = _manifest(state, index["id"])
        synchronize_review(state, index["id"], manifest, pool=pool)
        reviews.append((index, manifest))
    coverage = None
    if pool.searches:
        refreshed = refresh_bound_packages(state, None, None, pool=pool)
        if not reviews:
            coverage = pool.coverage([])
            if not refreshed:
                state.append_transcript("literature_screening_balance", coverage=coverage)
    _finish_text(result, reviews, coverage)


register_loop_hook(LoopHook(name="literature_review", on_turn_end=_review_edits, on_end=_last_results,
                            emits=("literature_screening_balance",),
                            description="Synchronize literature reviews, evidence packages and screening coverage."))
