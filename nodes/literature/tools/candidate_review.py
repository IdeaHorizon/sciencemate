"""Reconstruct an auditable screening balance from this run's own search pools."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re

from shared.contrib.literature_identity import (ARXIV_DOI, arxiv_reference, metadata_key_for,
                                                normalize_doi, normalize_title, paper_identity)

from .academic_tool import POOL_KEY, SEEN_KEY, _coverage, _load, delivery_key


def snapshots(state):
    """Never scan the shared literature cache or another run's candidates."""
    pools = getattr(state, "hook_state", {}).get(POOL_KEY, {})
    ids = list(pools)
    if root := getattr(state, "root", None):
        ids.extend(p.stem for p in sorted((Path(root) / "literature-candidates").glob("*.json"))
                   if not p.is_symlink())
    for sid in dict.fromkeys(ids):
        pool = _load(state, sid)
        if pool and pool.get("search_id") == sid:
            yield pool


def _spans(offsets):
    """Inclusive, zero-based candidate indexes for read_literature_candidates."""
    spans = []
    for index in offsets:
        if spans and index == spans[-1][1] + 1:
            spans[-1][1] = index
        else:
            spans.append([index, index])
    return spans


def _counts(keys, delivered, pending):
    return dict(candidates=len(keys), delivered=len(keys & delivered),
                screened=len(keys - pending), unscreened=len(pending),
                unseen=len(pending - delivered), awaiting_decision=len(pending & delivered))


def _has_source_gap(diagnostics):
    # An empty successful request and an admission decision are both
    # informative. Keep their diagnostic codes without inventing an outage.
    informational = {"source_no_matches", "low_relevance_candidates_excluded", "remote_search_no_match"}
    return bool(diagnostics.get("unavailable_sources")) or any(
        not isinstance(warning, dict) or warning.get("code") not in informational
        for warning in diagnostics.get("warnings") or ()
    )


def _title(text):
    return re.sub(r" (?:--|[–—]) ", " ", normalize_title(text))


def _title_year(paper):
    return _title(paper.get("title")), str(paper.get("year") or "")


def _abstract_size(paper):
    return len((paper.get("abstract") or "").strip())


class CandidateIdentities:
    """Resolve title-only aliases after inspecting the complete set of explicit IDs."""

    def __init__(self, papers, *, coverage=False):
        self.dois = defaultdict(set)
        self.preprints = defaultdict(set)
        self.coverage = coverage
        self.versions = defaultdict(set)
        self.title_only = set()
        papers = tuple(papers)
        self._metadata_key = metadata_key_for(papers)
        for paper in papers:
            key = self._metadata_key(paper)
            ref = arxiv_reference(paper)
            if ref.error:
                continue
            if key.startswith(ARXIV_DOI):
                self.preprints[_title_year(paper)].add(key)
                if ref.version:
                    self.versions[ref.number].add(key)
            elif key:
                self.dois[_title_year(paper)].add(key)
            else:
                self.title_only.add(_title_year(paper))

    def key(self, paper):
        ref = arxiv_reference(paper)
        if ref.error:
            return None
        key = self._metadata_key(paper)
        title, year = group = _title_year(paper)
        aliases, versions = self.dois[group], self.preprints[group]
        if key:
            # Coverage can recognise a unique alias from another search.
            # Never use that looser match to combine abstracts or file versions.
            if self.coverage and ref.number and not ref.version and key.startswith(ARXIV_DOI):
                if len(self.versions[ref.number]) == 1:
                    return next(iter(self.versions[ref.number]))
                if group in self.title_only and len(aliases) == len(versions) == 1:
                    return next(iter(aliases))
            return key
        if len(aliases | versions) == 1 or (self.coverage and len(aliases) == len(versions) == 1):
            return next(iter(aliases or versions))
        return ("title", title, year) if title else None


class CandidatePool:
    """A paper can recur across searches and need different decisions by topic."""

    def __init__(self, state, *, terminal_cause=None):
        self.state = state
        self._batch_cache = {}
        self.terminal_cause = terminal_cause
        self.searches = list(snapshots(state))
        self._papers = {s["search_id"]: s["papers"] for s in self.searches}
        self.rows = {}
        self.screening_sources = {}
        self.matches = defaultdict(set)
        self.by_topic = defaultdict(set)
        self.by_delivery = defaultdict(set)
        self.delivered = set()
        identities = CandidateIdentities((p for search in self.searches for p in search["papers"]), coverage=True)
        for search in self.searches:
            topic = (search.get("topic") or search["query"]).strip()
            sid = search["search_id"]
            self.by_topic[topic]
            for i, p in enumerate(search["papers"]):
                title = _title(p.get("title"))
                token = delivery_key(p) or f"{sid}:{i}"
                key = identities.key(p) or ("row", sid, i)
                self.by_topic[topic].add(key)
                self.rows[sid, i] = (topic, key)
                if title:
                    self.matches[title].add(key)
                    # Preserve the original source reference. A later search can
                    # supply the missing conclusion of an already reviewed paper.
                    best = self.screening_sources.get((topic, key))
                    if best is None or _abstract_size(p) > _abstract_size(best[2]):
                        self.screening_sources[topic, key] = (sid, i, p)
                if isinstance(key, str):
                    self.matches[key].add(key)
                self.by_delivery[token].add(key)
                if identity := paper_identity(p):  # Older receipts did not include the year.
                    self.by_delivery[identity].add(key)
        self.delivered = self.seen(getattr(state, "hook_state", {}).get(SEEN_KEY, ()))

    def seen(self, identities):
        # Only the framework's acknowledged rows count here. Ambiguous legacy
        # title keys are not enough to charge multiple distinct publications.
        return {next(iter(self.by_delivery[token])) for token in identities
                if len(self.by_delivery.get(token, ())) == 1}

    def restore_identifier(self, paper):
        """A model may omit a known DOI when handing a search result to archive."""
        title, year = _title_year(paper)
        if not title or not year or any(paper.get(k) for k in ("doi", "url", "pdf_url", "arxiv_id", "arxiv_url")):
            return
        def first_author(row):
            value = row.get("authors") or ""
            if isinstance(value, list):
                value = value[0]
            return normalize_title(str(value).split(",")[0])

        author = first_author(paper)
        if not author:
            return
        matches = {}
        keys = set()
        for search in self.searches:
            sid = search["search_id"]
            for i, original in enumerate(search["papers"]):
                if _title_year(original) != (title, year):
                    continue
                _, key = self.rows[sid, i]
                keys.add(key)
                doi = normalize_doi(original.get("doi"))
                if (key in self.delivered and first_author(original) == author
                        and re.fullmatch(r"10\.\d{4,9}/[^\s?#]+", doi)):
                    matches[doi] = sid, i, original
        if len(keys) != 1 or len(matches) != 1:
            return
        doi, (sid, index, original) = next(iter(matches.items()))
        paper.update(doi=doi, identifier_receipt={"search_id": sid, "candidate_index": index})
        url = original.get("url") or ""
        version = re.fullmatch(r"https?://arxiv\.org/abs/(\d{4}\.\d{4,5})(v\d+)?", str(url), re.I)
        if version and doi == "10.48550/arxiv." + version[1]:
            paper["url"] = "https://arxiv.org/abs/" + version[1] + (version[2] or "")

    def _has_richer_source(self, sid, i):
        best = self.screening_sources.get(self.rows[sid, i])
        return best is not None and _abstract_size(best[2]) > _abstract_size(self._papers[sid][i])

    def next_batch(self, reserved, *, screening=None, planned=()):
        """Select one original ranking so candidate_index stays unambiguous."""
        taken = self.seen(reserved)
        if screening is not None:
            pending = self.pending(screening)
            if not any(pending.values()):
                return None, "all_screened" if self.rows else "empty"
            for topic, keys in pending.items():
                keys.difference_update(k for k in tuple(keys) if repr((topic, k)) in planned)
        options = []
        for search in self.searches:
            sid = search["search_id"]
            topic = (search.get("topic") or search["query"]).strip()
            completed = taken if screening is None else self.by_topic[topic] - pending[topic]
            skip = set()
            local = set()
            for i in range(len(search["papers"])):
                _, key = self.rows[sid, i]
                if screening is not None and self._has_richer_source(sid, i):
                    skip.add(i)
                    continue
                if key in completed or key in local:
                    skip.add(i)
                local.add(key)
            if len(skip) < len(search["papers"]):
                score = (len(self.by_topic[topic] & completed), len(local & completed))
                options.append((score, search, skip))
        if options:
            _, search, skip = min(options, key=lambda row: row[0])
            return search, skip
        if screening is not None or taken - self.delivered:
            return None, "reserved"
        return None, "all_delivered" if taken else "empty"

    def decisions(self, previous, changes):
        """Expand only explicit, acknowledged row numbers. Never infer a whole page."""
        merged = {}

        def store(row):
            ref = self._resolve(row) or (row["topic"], ("note", row["candidate"]))
            merged[ref] = row

        for row in previous:
            store(row)
        for row in changes:
            if not isinstance(row, dict) or not all(
                    isinstance(row.get(k), str) and row[k].strip() for k in ("topic", "decision", "reason")):
                raise ValueError("screening needs topic, decision and reason")
            if not isinstance(row.get("remaining", ""), str):
                raise ValueError("remaining must be text")
            if "search_id" not in row and "candidate_indexes" not in row and "candidate_index" not in row:
                if not isinstance(row.get("candidate"), str) or not row["candidate"].strip():
                    raise ValueError("screening needs a candidate or original candidate indexes")
                ref = self._resolve(row)
                if not ref or ref[1] not in self.delivered:
                    # A group note or an early guess cannot turn into a decision
                    # solely because a later search delivered a matching title.
                    row = dict(row, unmatched_at_review=True)
                store(row)
                continue
            sid = row.get("search_id")
            indexes = row.get("candidate_indexes", [row.get("candidate_index")])
            search = next((s for s in self.searches if s["search_id"] == sid), None)
            if not search or not isinstance(indexes, list) or not indexes:
                raise ValueError("screening needs a known search_id and candidate_indexes")
            for index in indexes:
                if type(index) is not int or (sid, index) not in self.rows:
                    raise ValueError(f"unknown candidate_index {index} for search {sid} "
                                     f"({len(search['papers'])} results, zero-based). "
                                     "Use the candidate_index column or the delivered title.")
                topic, key = self.rows[sid, index]
                if key not in self.delivered:
                    raise ValueError(f"candidate {index} has not been delivered; read it before screening")
                if search.get("topic") and row["topic"] != topic:
                    raise ValueError("candidate belongs to another topic")
                paper = search["papers"][index]
                item = {k: row[k] for k in ("topic", "decision", "reason", "remaining") if k in row}
                store(dict(item, candidate=paper.get("title") or paper_identity(paper),
                           search_id=sid, candidate_index=index, identity=paper_identity(paper)))
        return list(merged.values())

    def _resolve(self, row):
        if "search_id" in row or "candidate_index" in row:
            return self.rows.get((row.get("search_id"), row.get("candidate_index")))
        title = row.get("candidate", "")
        matches = self.matches.get(normalize_doi(title)) or self.matches.get(_title(title))
        if not matches or len(matches) != 1:
            return None
        key = next(iter(matches))
        topic = row["topic"]
        if topic not in self.by_topic:
            # Legacy searches have no topic field. Resolve an exact unambiguous
            # title, never a group label or a fuzzy substring.
            topics = {s["query"].strip() for s in self.searches if not s.get("topic")
                      and key in self.by_topic[s["query"].strip()]}
            if len(topics) != 1:
                return None
            topic = next(iter(topics))
        return (topic, key) if key in self.by_topic[topic] else None

    def current_review(self, row):
        from .survey_screening import confirmed
        if "batch_id" not in row:
            return True
        sid, index = row.get("search_id"), row.get("candidate_index")
        if type(index) is not int or (sid, index) not in self.rows:
            return False
        return (row.get("topic") == self.rows[sid, index][0] and not self._has_richer_source(sid, index)
                and confirmed(self.state, row, self._papers[sid][index], self._batch_cache))

    def refresh_screening(self, manifest):
        """Drop stale judgements before building references to the surviving rows."""
        from .survey_writing import update_guide
        if "screening" in manifest:
            manifest["screening"] = [r for r in manifest["screening"] if self.current_review(r)]
        update_guide(self, manifest)

    def _assessment(self, screening):
        decisions = defaultdict(set)
        batch_keys = set()
        with_abstract = set()
        for row in screening:
            if not row.get("unmatched_at_review") and row.get("decision") in ("include", "exclude") and row.get("reason"):
                if resolved := self._resolve(row):
                    if "batch_id" in row:
                        if not self.current_review(row):
                            continue
                        batch_keys.add(resolved[1])
                        paper = self._papers[row["search_id"]][row["candidate_index"]]
                        if _abstract_size(paper):
                            with_abstract.add(resolved[1])
                    elif resolved[1] not in self.delivered:
                        continue
                    decisions[resolved].add(row["decision"])
        pending = {t: {k for k in keys if len(decisions[t, k]) != 1}
                   for t, keys in self.by_topic.items()}
        return pending, batch_keys, with_abstract

    def pending(self, screening):
        return self._assessment(screening)[0]

    def coverage(self, screening, stop=""):
        if not self.searches:
            return None
        pending, batch_keys, with_abstract = self._assessment(screening)
        delivered = self.delivered | batch_keys
        all_keys = set().union(*self.by_topic.values())
        open_keys = set().union(*pending.values())
        by_topic = {t: dict(topic=t, searches=[], **_counts(keys, delivered, pending[t]))
                    for t, keys in self.by_topic.items()}
        assigned = set()
        hits = 0
        incomplete = False
        for search in self.searches:
            sid = search["search_id"]
            topic = (search.get("topic") or search["query"]).strip()
            diagnostics = search["diagnostics"]
            size = len(search["papers"])
            hits += size
            item = dict(search_id=sid, query=search["query"], hits=size, coverage=_coverage(diagnostics))
            # Keep the upstream filter distinct from the node's own review,
            # including the case of zero admitted papers but useful near misses.
            public = diagnostics.get("screening") or {}
            if public.get("scope") == "public":
                item["public_screening"] = {k: public[k] for k in
                    ("before", "eligible", "returned", "adjacent", "rejected_by") if k in public}
            incomplete |= _has_source_gap(diagnostics)
            todo = {"unseen": [], "awaiting_decision": []}
            for i in range(size):
                pair = self.rows[sid, i]
                key = pair[1]
                if key in pending[topic] and pair not in assigned and not self._has_richer_source(sid, i):
                    assigned.add(pair)
                    todo["awaiting_decision" if key in delivered else "unseen"].append(i)
            item.update({k: _spans(v) for k, v in todo.items()})
            by_topic[topic]["searches"].append(item)
        # A model can declare a screening stop well before the framework
        # stops it. Keep its note without rewriting the actual terminal cause.
        termination = {}
        if batch_keys:
            termination.update(conversation_delivered=len(self.delivered), batch_reviewed=len(batch_keys),
                               batch_with_abstract=len(with_abstract), batch_title_only=len(batch_keys - with_abstract))
        if self.terminal_cause:
            termination["terminal_cause"] = self.terminal_cause
        if stop == "budget_exhausted":
            termination["reported_stop"] = stop
        if open_keys:
            capped = self.terminal_cause == "turn_cap" if self.terminal_cause else stop == "budget_exhausted"
            status = "budget_exhausted" if capped else "partial"
        elif incomplete:
            status = "source_incomplete"
        else:
            status = "screened" if hits else "empty"
        return dict(status=status, hits=hits, topics=list(by_topic.values()),
                    source_incomplete=incomplete, **termination, **_counts(all_keys, delivered, open_keys))


def render_screening_errors(errors):
    """Keep the expected next step distinct for input limits and service failures."""
    if "input_too_long" in errors:
        yield "有记录超出当前模型的上下文容量，仍待筛选。可单独查阅，或换用上下文容量更大的模型继续。"
    if "time_limit" in errors:
        yield "本轮初筛时间已用完。已保存有效判断，可从阅读索引继续筛选。"
    other = [k for k in errors if k not in ("input_too_long", "time_limit")]
    if other:
        yield "初筛模型请求未完成（" + "、".join(other) + "）。已保存有效判断，余下候选可接续处理。"


def render_coverage(coverage):
    if not coverage:
        return []
    status = {"budget_exhausted": "筛选预算已用完", "partial": "候选尚未筛完",
              "source_incomplete": "部分来源未完成", "empty": "本轮未返回候选",
              "screened": "返回的候选均已记录取舍"}[coverage["status"]]
    lines = [f"## {status}", "",
             f"检索返回 {coverage['hits']} 条次，去重后 {coverage['candidates']} 篇，"
             f"已逐篇筛选 {coverage['screened']} 篇。"]
    if coverage.get("batch_reviewed"):
        lines.append(f"主对话收到 {coverage['conversation_delivered']} 篇，分批初筛共 "
                     f"{coverage['batch_reviewed']} 篇。两者可能重叠。")
        if "batch_with_abstract" in coverage:
            lines.append(f"分批初筛按论文去重，其中 {coverage['batch_with_abstract']} 篇附有摘要，"
                         f"{coverage['batch_title_only']} 篇只有题名。")
        lines.append("摘要以检索来源提供的内容为准。涉及实验和结论的判断需查原文。")
    if coverage.get("terminal_cause") == "model_finished" and coverage["unscreened"]:
        lines.append("模型主动结束时仍有候选待筛选。")
    for row in coverage["topics"]:
        lines.append(f"- {row['topic']}，共 {row['candidates']} 篇，已筛 {row['screened']} 篇，"
                     f"已送达但待判断 {row['awaiting_decision']} 篇，未送达 {row['unseen']} 篇。")
        for search in row["searches"]:
            public = search.get("public_screening") or {}
            if public.get("before") is not None and public.get("returned") is not None:
                lines.append(f"  公开来源检索 {search['search_id']} 筛前 {public['before']} 条，"
                             f"返回 {public['returned']} 条。")
                if public.get("adjacent"):
                    lines.append(f"  另有 {public['adjacent']} 条相邻线索可回查，未计入本次返回数。")
            for field, label in (("unseen", "未送达"), ("awaiting_decision", "待判断")):
                if spans := search[field]:
                    ranges = ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in spans)
                    lines.append(f"  {label} {search['search_id']}，候选序号从 0 起，{ranges}。")
            if search["coverage"]:
                lines.append("  " + " ".join(search["coverage"]))
    return [*lines, ""]
