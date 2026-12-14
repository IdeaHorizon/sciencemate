"""One bounded read path for tools, context and experience recall.

Records remain authoritative in State. Indexes are replaceable accelerators.
Lexical retrieval works without a model; semantic failures are explicit and
one unavailable scope never suppresses a healthy scope.
"""
from __future__ import annotations

from collections import Counter
import json
import hashlib
import math
import os
import re
import unicodedata

_STOP = frozenset("a an the is are was were be been being do does did how what which whether why can could would should i we you it this that these those of to and or in on at for from with as by about affect evidence shows".split())
_FIELDS = ("id", "canonical_name", "aliases", "description", "claim_text", "statement", "why", "practice",
           "dont_repeat_reason", "trigger", "experiment_text", "text", "scope_dimensions", "applicability", "domain", "source")


def tokens(text):
    text = unicodedata.normalize("NFC", str(text or "")).casefold()
    latin = re.findall(r"[a-z_][a-z_0-9-]*|[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?", text)
    chinese = []
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        chinese.extend([run] if len(run) == 1 else (run[i:i + 2] for i in range(len(run) - 1)))
    return [t for t in latin if t not in _STOP] + chinese


def text_of(record):
    return " ".join(json.dumps(record[k], ensure_ascii=False, sort_keys=True) if isinstance(record.get(k), (dict, list))
                    else str(record.get(k) or "") for k in _FIELDS if record.get(k) is not None)


def lexical_rank(records, query):
    """BM25 ranking with exact-ID and phrase matches; no whole-query requirement."""
    if not query.strip():
        return [(r, 0.0) for r in records]
    wanted = set(tokens(query))
    counters = [Counter(tokens(text_of(r))) for r in records]
    df = Counter(t for c in counters for t in c)
    mean_len = sum(sum(c.values()) for c in counters) / max(1, len(counters)) or 1
    out = []
    for record, counts in zip(records, counters):
        length, score = sum(counts.values()), 0.0
        for term in wanted & counts.keys():
            freq = counts[term]
            idf = math.log(1 + (len(records) - df[term] + .5) / (df[term] + .5))
            score += idf * freq * 2.2 / (freq + 1.2 * (.25 + .75 * length / mean_len))
        if query.strip().casefold() == str(record.get("id", "")).casefold():
            score += 100
        elif query.casefold() in text_of(record).casefold():
            score += 3
        if score > 0:
            out.append((record, score))
    return sorted(out, key=lambda pair: (-pair[1], str(pair[0].get("id", ""))))


def is_current(record):
    # A source revision has its own successor link, independent of claim
    # lifecycle. Direct historical references remain valid.
    if record.get("superseded_by_chunk_id"):
        return False
    # Awaiting scientific review is not an active finding. Keep the record
    # readable by ID / explicit review queries without auto-delivering it.
    if record.get("status") == "needs_review" or record.get("adoption") == "proposed":
        return False
    if record.get("scope") == "org":
        from core.org_corrections import in_force
        return in_force(record)
    if record.get("status") in {"refuted", "superseded", "abandoned", "deprecated", "merged", "merged_into"}:
        return False
    standing = record.get("org_standing") or {}
    return standing.get("verdict") not in {"refuted", "superseded"}


def compare_conditions(stored, requested):
    if not requested:
        return {"status": "not_requested", "missing": [], "conflicts": []}
    missing = [k for k in requested if k not in stored or stored[k] is None or requested[k] is None]
    conflicts = [k for k, v in requested.items() if k not in missing
                 and (stored[k] != v or isinstance(stored[k], bool) != isinstance(v, bool))]
    return {"status": "conflict" if conflicts else "unknown" if missing else "exact",
            "missing": missing, "conflicts": conflicts}


def evidence_fingerprint(record):
    fields = ("claim_text", "text", "scope_dimensions", "falsification_criteria_structured",
              "falsification_criteria_text", "predicted_outcome", "origin_content_hash",
              "origin_artifact_version", "status", "superseded_by", "superseded_by_chunk_id")
    return hashlib.sha256(json.dumps({k: record.get(k) for k in fields}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def capture_evidence(state, record):
    """Pin what was cited, without asserting it proves or independently replicates a claim."""
    links = []
    for source in record.get("sources") or []:
        item = {"source_id": source, "relation": "cited", "binding_basis": "observed_at_write"}
        source_record = None
        for entity, prefix in (("chunks", "chunk_"), ("claims", "claim_")):
            if str(source).startswith(prefix):
                source_record = state.get_kb_record(entity, source)
        if source_record:
            item["source_fingerprint"] = evidence_fingerprint(source_record)
            for field in ("revision", "origin_artifact_id", "origin_artifact_version", "origin_content_hash", "origin_project_id", "origin_run_id"):
                if source_record.get(field) is not None:
                    item[field] = source_record[field]
        elif callable(getattr(state, "artifact_head", None)):
            head = state.artifact_head(str(source))
            if head:
                item["origin_artifact_id"] = source
                item["origin_artifact_version"] = head.version
                item["origin_content_hash"] = getattr(head, "content_hash", None)
        links.append(item)
    return links


def evidence_view(state, record):
    """Annotate source versions without changing scientific verdicts or records."""
    links, stale, unresolved = [], [], []
    pinned = {p.get("source_id"): p for p in record.get("evidence_links") or []}
    for source in record.get("sources") or []:
        source_record = None
        if str(source).startswith("chunk_"):
            source_record = state.get_kb_record("chunks", source)
        elif str(source).startswith("claim_"):
            source_record = state.get_kb_record("claims", source)
        pin = pinned.get(source, {})
        link = {"source_id": source, "relation": "cited", "as_cited": pin or None,
                "version_known": bool(pin.get("revision") is not None or pin.get("origin_artifact_version") is not None)}
        if source_record:
            link.update(source_revision=source_record.get("revision"),
                        artifact_version=source_record.get("origin_artifact_version"),
                        content_hash=source_record.get("origin_content_hash"),
                        source_status=source_record.get("status"))
            if source_record.get("superseded_by") or source_record.get("superseded_by_chunk_id") or not is_current(source_record):
                stale.append(source)
            if pin.get("source_fingerprint") and pin["source_fingerprint"] != evidence_fingerprint(source_record):
                stale.append(source)
        elif str(source).startswith(("claim_", "chunk_")):
            link["unresolved"] = True
            unresolved.append(source)
        artifact_id = pin.get("origin_artifact_id") or (source_record or {}).get("origin_artifact_id")
        version = pin.get("origin_artifact_version", (source_record or {}).get("origin_artifact_version"))
        if artifact_id and version is not None and callable(getattr(state, "artifact_head", None)):
            head = state.artifact_head(artifact_id)
            remote_project = pin.get("origin_project_id") or (source_record or {}).get("origin_project_id")
            if head is None and remote_project and remote_project != getattr(state, "project_id", None):
                link["current_version_check"] = "source_project_not_open"
            elif head is None:
                link["artifact_unresolved"] = True
                unresolved.append(source)
            elif head.version != version:
                stale.append(source)
        links.append(link)
    return {"links": links, "needs_review": bool(stale or unresolved),
            "outdated_sources": list(dict.fromkeys(stale)), "unresolved_sources": list(dict.fromkeys(unresolved))}


def retrieve(state, entity, query, *, limit=20, records=None, scope=None, conditions=None,
             include_invalid=False, semantic=True, min_cosine=.70, current_view=False):
    if records is None:
        records = state.list_kb(entity, scope_filter=scope) if scope else state.list_kb(entity)
    if entity == "claims" and not current_view:
        from core.research_state_reader import current_claim_views
        records = current_claim_views(state, records)
    records = [r for r in records if include_invalid or is_current(r)]
    lexical = lexical_rank(records, query)
    health = {"mode": "lexical", "semantic": "disabled", "scopes": {}, "record_count": len(records)}
    if not getattr(state, "project_id", None) and any(r.get("scope") == "project" for r in records):
        health["scopes"]["project"] = "lexical_only_without_project_id"
    semantic_hits = []
    if (query.strip() and semantic and entity in {"claims", "concepts"}
            and os.getenv("HARNESS_DISABLE_SEMANTIC_DEDUP") != "1"):
        try:
            from core.embeddings import get_default_embedding_client
            from core import kb_vector_index as index

            client = get_default_embedding_client()
            query_method = getattr(client, "embed_query", None)
            vector = query_method(query) if callable(query_method) else client.embed([query])[0]
            ready = []
            for selected in (["project"] if getattr(state, "project_id", None) else []) + ["org"]:
                if scope and selected != scope:
                    continue
                project_id = getattr(state, "project_id", None) if selected == "project" else None
                try:
                    rebuilt = index.rebuild_if_needed(selected, project_id, client=client)
                    if index.should_rebuild(selected, project_id, client=client):
                        health["scopes"][selected] = "source_changed_during_build"
                    else:
                        ready.append(selected)
                        health["scopes"][selected] = "rebuilt" if rebuilt else "ready"
                except Exception as exc:
                    health["scopes"][selected] = type(exc).__name__
            if ready:
                semantic_hits = index.query_across_scopes(entity, vector, max(30, limit * 3),
                    project_id=getattr(state, "project_id", None), min_cosine=min_cosine, scopes=tuple(ready))
            health.update(mode="hybrid" if ready else "lexical", semantic="ready" if ready else "unavailable",
                          model_id=getattr(client, "model_id", "configured"))
        except Exception as exc:
            health.update(semantic="unavailable", reason=type(exc).__name__ + ": " + str(exc).splitlines()[0][:220])
    by_id = {r.get("id"): r for r in records}
    fusion, lex_score, sem_score = {}, {}, {}
    for rank, (record, score) in enumerate(lexical):
        key = record.get("id")
        wanted = set(tokens(query))
        coverage = len(wanted & set(tokens(text_of(record)))) / max(1, len(wanted))
        # One generic word must not outweigh a strong cross-language candidate.
        fusion[key] = fusion.get(key, 0) + (.35 * coverage if semantic_hits else 1) / (60 + rank + 1)
        lex_score[key] = score
    for rank, (key, score, selected) in enumerate(semantic_hits):
        if key in by_id:
            fusion[key] = fusion.get(key, 0) + 1 / (60 + rank + 1)
            sem_score[key] = score
    def condition_order(key):
        match = compare_conditions(by_id[key].get("scope_dimensions") or {}, conditions)
        return {"exact": 0, "not_requested": 0, "unknown": 1, "conflict": 2}[match["status"]]
    def priority(key):
        record = by_id[key]
        score = fusion[key]
        if record.get("scope") == "project" and not scope:
            score *= 1.2  # Active project evidence is the closest prior, not a trust judgment.
        text = str(record.get("claim_text") or "")
        if len(text) > 1500 and len(re.findall(r"(?m)^#{1,4} ", text)) >= 3:
            score *= .5  # Legacy documents remain readable, but are not atomic findings.
        return score
    ordered = sorted(fusion, key=lambda k: (condition_order(k), -priority(k), -lex_score.get(k, 0), str(k)))
    result = []
    for key in ordered[:max(0, min(limit, 200))]:
        record = dict(by_id[key])
        record["retrieval"] = {"lexical_score": round(lex_score.get(key, 0), 6),
                               "semantic_score": round(float(sem_score.get(key, 0)), 6),
                               "candidate_only": True,
                               "condition_match": compare_conditions(record.get("scope_dimensions") or {}, conditions)}
        if entity == "claims" and callable(getattr(state, "get_kb_record", None)):
            record["evidence"] = evidence_view(state, record)
        result.append(record)
    if hasattr(state, "hook_state"):
        state.hook_state.setdefault("_knowledge_retrieval", {})[entity] = health
    return {"records": result, "total_matched": len(ordered), "health": health}
