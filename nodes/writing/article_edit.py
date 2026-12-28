"""Give the existing manuscript author a revision-bound reading of their paper.

No new author, quality verdict, write, or required tool call. The first scientific
read still takes place as soon as a real draft exists. The author edits the same
sources while handling that opinion, before handing a version to the next reader.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from os.path import commonprefix
from pathlib import Path

from core.llm import framework_notice, is_framework_notice
from core.secrets import redact
from core.side_effect_contract import promised_read_only
from shared.lib.external_content import render_frame

from .argument_comparisons import argument_comparisons
from .term_context import definition_passages
from .tools.w_argument_context import _parts, argument_revision
from .tools.w_author import manuscript_genre
from .tools.w_brief import load_brief
from .tools.w_claims import _mask_comments
from .tools.w_common import craft, worktree_root
from .tools.w_format import format_context

_SLOT = "writing-article-edit:"
_DRAFT = ("structure_selection", "introduction")
_EDIT = ("scientific_editing", "abstract_title")
# Bound the indexing work even for generated TeX with enormous input tables.
_SCAN = 240_000
_WORD = re.compile(r"[A-Za-z]+|[\u3400-\u9fff]")
_ESTIMATE = re.compile(
    r"(?<![\d.+\-−])[+\-−]?(?:\d{1,10}\.\d{1,8}(?![\da-zA-Z])|\d{1,10}(?=\s*\\?%))"
)
_BREAK = re.compile(
    r"\\(?:title\{|begin\{abstract\}|end\{abstract\}|(?:sub)*section\*?\{[^{}]*\}|caption\{)"
    r"|\n[ \t]*\n"
)
_SECTION = re.compile(r"\\(?:title\{|begin\{abstract\}|end\{abstract\}|section\*?\{[^{}]*\})")
_SUMMARY = re.compile(r"title|abstract|conclusions?|summary|标题|摘要|结论|总结", re.I)


def _shared_span(seed, hits, passages):
    """Extend overlapping word windows into their shared clause, bounded per occurrence."""
    tails = [passages[i][2][offset : offset + 140].casefold() for i, offset in hits]
    span = commonprefix(tails).split("\\", 1)[0]
    if any(re.match("[A-Za-z]", tail[len(span) :]) for tail in tails):
        span = re.sub("[A-Za-z]+$", "", span)
    return span.rstrip() if len(span.rstrip()) > len(seed) else seed


def _parallels(rows):
    """Find shared clauses and recurring estimates, never infer equivalence or error."""
    phrases, values = defaultdict(list), defaultdict(list)
    passages, regions, roles = [], [], []
    for label, clean in rows:
        start = section = 0
        role = _SUMMARY.search(Path(label).stem)
        for end in [m.start() for m in _BREAK.finditer(clean)] + [len(clean)]:
            raw = clean[start:end]
            start = end
            if not raw.strip():
                continue
            pos = end - len(raw.lstrip())
            text = " ".join(raw.split())
            if heading := _SECTION.match(text):
                section = pos
                role = None if text.startswith(r"\end{abstract}") else _SUMMARY.search(heading[0])
            regions.append((label, section))
            roles.append(role[0].casefold() if role else "body")
            index = len(passages)
            passages.append((label, pos, text))
            words = list(_WORD.finditer(text))
            for i, word in enumerate(words):
                n = 16 if ord(word[0][0]) >= 0x3400 else 8
                if i + n > len(words):
                    continue
                last = words[i + n - 1].end()
                if last - word.start() > 140:
                    continue
                phrase = text[word.start() : last].casefold()
                if "\\" in phrase:
                    continue
                hits = phrases[phrase]
                if not hits or hits[-1][0] != index:
                    hits.append((index, word.start()))
            for match in _ESTIMATE.finditer(text):
                hits = values[match[0].lstrip("+-−")]
                if not hits or hits[-1][0] != index:
                    hits.append((index, match.start()))

    def sign(hit):
        i, offset = hit
        first = passages[i][2][offset]
        return "-" if first in "-−" else "+" if first == "+" else ""

    def examples(groups, *, numeric=False):
        # Frequency alone lets one parameter grid or repeated table crowd out
        # comparisons between the abstract, body and conclusion.
        candidates = {}
        for key, hits in groups.items():
            if len(hits) < 2:
                continue
            locations = tuple(i for i, _ in hits)
            sections = len({regions[i] for i in locations})
            kinds = len({roles[i] for i in locations})
            if numeric:
                signs = set(map(sign, hits))
                rank = ({"-", "+"} <= signs, bool(signs - {""}), kinds, len(signs), sections)
            else:
                key = _shared_span(key, hits, passages)
                rank = (kinds, sections, len(key))
            if locations not in candidates or rank > candidates[locations][0]:
                candidates[locations] = rank, key, hits
        result = []
        for _, key, hits in sorted(candidates.values(), key=lambda item: item[0], reverse=True):
            if not numeric and any(key in row["match"] or row["match"] in key for row in result):
                continue
            chosen = []
            if numeric:
                for hit in hits:
                    if sign(hit) not in {sign(h) for h in chosen}:
                        chosen.append(hit)
            for partition in (roles, regions):
                for hit in hits:
                    if len(chosen) >= 4:
                        break
                    if partition[hit[0]] not in {partition[i] for i, _ in chosen}:
                        chosen.append(hit)
            if len(chosen) < 4:
                chosen.extend([hit for hit in hits[:4] if hit not in chosen][: 4 - len(chosen)])
            samples = []
            for i, offset in sorted(chosen):
                path, position, text = passages[i]
                samples.append(
                    {
                        "source": path,
                        "passage_offset": position,
                        "excerpt": text[max(0, offset - 78) : offset + max(109, len(key))],
                    }
                )
            result.append({"match": key[:140], "passages": len(hits), "examples": samples})
            if len(result) >= 4:
                break
        return result

    return {
        "recurring_phrases": examples(phrases),
        "shared_magnitudes": examples(values, numeric=True),
    }


def _source_rows(state, parts):
    """Only literal, authorized includes in the current project. Preserve text offsets."""
    root = worktree_root(state)
    total = 0
    for path, text, _ in parts:
        if total >= _SCAN:
            break
        label = (
            path.relative_to(root).as_posix() if root and path.is_relative_to(root) else path.name
        )
        yield path, label, total, _mask_comments(text[: _SCAN - total])
        total += len(text)


def _limited(state):
    inputs = state.hook_state.get("node_inputs") or {}
    delta = inputs.get("writing_revision_delta") or {}
    return promised_read_only(state) is not None or any(
        (source.get("writing_work") or {}).get("scope") not in (None, "complete_manuscript")
        for source in (inputs, delta)
    )


def current_comparisons(state):
    """Refresh changed sources in the existing named author context, never in layout work."""
    receipt = state.hook_state.get("writing_editorial_context") or {}
    segment = state.hook_state.get("_node_work_segment") or {}
    if not receipt.get("stage") or receipt["stage"] != segment.get("stage") or _limited(state):
        return
    parts, subject = _parts(state, selected=True)
    if not parts:
        return
    revision = argument_revision(parts)
    if revision == receipt.get("revision"):
        return  # The same text is already in the author's starting view.
    scan = [(redact(label), redact(clean)) for _, label, _, clean in _source_rows(state, parts)]
    current = argument_comparisons(scan)
    if any(current.values()):
        return dict(
            revision=revision,
            unresolved_includes=subject["unresolved_includes"],
            indexed_chars=sum(len(clean) for _, clean in scan),
            **current,
        )


def _reading(state, parts, revision, subject, limit):
    excerpts, scan = [], []
    total = sum(len(text) for _, text, _ in parts)
    for path, label, offset, clean in _source_rows(state, parts):
        scan.append((label, redact(clean)))
        if offset < limit and clean and len(excerpts) < 60:
            excerpts.append(
                {"path": label, "global_offset": offset, "source": clean[: limit - offset]}
            )
            state.files_read.add(str(path))
    size = sum(len(item["source"]) for item in excerpts)
    return {
        "revision": revision,
        "total_chars": total,
        "source_chars": size,
        "unresolved_includes": subject["unresolved_includes"],
        "truncated": size < total,
        "next_offset": size if size < total else None,
        "indexed_chars": min(total, _SCAN),
        **argument_comparisons(scan),
        **_parallels(scan),
        "term_context": definition_passages(scan),
        "sources": excerpts,
    }


def offer(state, messages, stage, *, window):
    """Called only for the accepted complete author. Never wait for an editing receipt."""
    view = stage.split(":")[0]
    drafting = view == "author_draft"
    slot = _SLOT + (view if drafting else stage)
    inputs = state.hook_state.get("node_inputs") or {}
    limited = _limited(state)
    messages[:] = [
        m
        for m in messages
        if not (
            is_framework_notice(m)
            and (m.context_slot or "").startswith(_SLOT)
            and (limited or m.context_slot != slot)
        )
    ]
    if limited or view not in {
        "author_draft",
        "author_revision",
        "author_followup",
        "final_repair",
    }:
        return
    if any(is_framework_notice(m) and m.context_slot == slot for m in messages):
        return
    guides = _DRAFT if drafting else _EDIT
    genre = manuscript_genre(load_brief(state) or {}, format_context(state), inputs)
    if (genre.get("structure") or {}).get("document_kind") not in (None, "research_article"):
        return
    text = (
        "Use these writing notes only within the authorized scope, "
        "language, venue and edit permissions. Keep the author's voice. Examples supply no facts.\n"
        + "\n".join([genre["style"], *(craft(g) for g in guides)])
        + "\nRead the paragraph without the project history. Name what changed, compared "
        "with what, and how we know. If an abstract phrase could describe any paper, "
        "replace it with the actual observation or cut it. Give readers a concrete case "
        "before the notation when that explains the question better.\n"
        "For passages paired in shared_results, ask what the reader learns the second "
        "time. Replace a repeated list of findings in the opening with the unresolved "
        "question, and in the conclusion with its implication. Keep an abstract and "
        "captions intelligible on their own.\n"
        "Test inference_checks against original evidence. For a change, locate the baseline. "
        "Similar endpoints alone do not show similar changes. Account for each contribution "
        "to a net difference. Test exceptions in every eligible row at the stated aggregation "
        "level. Separate sign, precision and significance. Use unrounded values. "
        "The paired excerpts may be unrelated. They do not certify a problem."
    )
    receipt = {"stage": stage, "guides": list(guides), "genre": genre.get("id")}
    if not drafting:
        parts, subject = _parts(state, selected=True)
        if not parts:
            return
        revision = argument_revision(parts)
        previous = state.hook_state.get("writing_editorial_context") or {}
        if previous.get("revision") == revision and view != "final_repair":
            return
        reading = _reading(state, parts, revision, subject, min(80_000, max(1000, window // 4)))
        receipt.update(
            {
                k: reading[k]
                for k in (
                    "revision",
                    "total_chars",
                    "source_chars",
                    "truncated",
                    "next_offset",
                    "indexed_chars",
                    "unresolved_includes",
                )
            }
        )
        receipt.update(
            section_pairs=len(reading["shared_results"]),
            inference_questions=len(reading["inference_checks"]),
            recurrences=len(reading["recurring_phrases"]),
            comparisons=len(reading["shared_magnitudes"]),
            terms=len(reading["term_context"]),
        )
        text += (
            "\nRead the actual paper below, with comments masked. Trace unresolved includes "
            "in the live project. If truncated, continue with read_argument_context("
            "offset=next_offset, expected_revision=revision). Labels, operations, direction "
            "and denominators must agree across methods, results, summaries and figures. "
            "Equal numbers can refer to different quantities. Check reviewers' proposed "
            "corrections against the evidence. Apply supported changes to the manuscript, "
            "including downstream claims, then recheck the live source. Keep justified "
            "wording. No separate report or score is needed.\n"
            + render_frame(
                json.dumps(redact(reading), ensure_ascii=False),
                via="resources",
                source="current TeX, prior to this author revision",
            )
        )
    notice = framework_notice(text)
    notice.context_slot = slot
    messages.append(notice)
    state.hook_state["writing_editorial_context"] = receipt
    state.append_transcript("writing_editorial_context", **receipt)
