"""One bounded read path for tools, context and experience recall.

Records remain authoritative in State. Indexes are replaceable accelerators.
Lexical retrieval works without a model; semantic failures are explicit and
one unavailable scope never suppresses a healthy scope.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
import json
import hashlib
import math
import os
import re
import unicodedata
from threading import Lock

_STOP = frozenset("a an the is are was were be been being do does did how what which whether why can could would should i we you it this that these those of to and or in on at for from with as by about affect evidence shows".split())
_FIELDS = ("id", "canonical_name", "aliases", "description", "claim_text", "statement", "why", "practice",
           "dont_repeat_reason", "trigger", "experiment_text", "text", "scope_dimensions", "applicability", "domain", "source")


class KnowledgeRead:
    """Memoize already-authorized rows only inside one synchronous read.

    Never attach this to State or reuse it across turns. Citation hydration,
    counts and dependency traversal should not reopen a JSONL file per source.
    """

    def __init__(self, state):
        self.state = state
        self._rows = {}
        self._by_id = {}
        self._effective = {}
        self._source_checks = {}

    def source_restriction(self, row):
        # A single query can reach the same evidence through a claim, a
        # concept and a direct material search. Never memoize across queries.
        if id(row) not in self._source_checks:
            self._source_checks[id(row)] = (row, _invalid_source(self, row))
        return self._source_checks[id(row)][1]

    def __getattr__(self, key):
        return getattr(self.state, key)

    def list_kb(self, entity, *, scope_filter=None):
        key = (entity, scope_filter)
        if key not in self._rows:
            rows = (self.state.list_kb(entity, scope_filter=scope_filter)
                    if scope_filter else self.state.list_kb(entity))
            self._rows[key] = rows
        return self._rows[key]

    def get_kb_record(self, entity, kb_id, *, revision=None):
        if revision is not None:
            return self.state.get_kb_record(entity, kb_id, revision=revision)
        if entity not in self._by_id:
            self._by_id[entity] = {r["id"]: r for r in self.list_kb(entity) if r.get("id")}
        return self._by_id[entity].get(kb_id)

    def views(self, entity, scope=None):
        key = (entity, scope)
        if key not in self._effective:
            self._effective[key] = effective_views(
                self, entity, self.list_kb(entity, scope_filter=scope))
        return self._effective[key]


def read_scope(state):
    return state if isinstance(state, KnowledgeRead) else KnowledgeRead(state)


def tokens(text):
    text = unicodedata.normalize("NFC", str(text or "")).casefold()
    latin = re.findall(r"[a-z_][a-z_0-9-]*|[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?", text)
    chinese = []
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        chinese.extend([run] if len(run) == 1 else (run[i:i + 2] for i in range(len(run) - 1)))
    return [t for t in latin if t not in _STOP] + chinese


def text_of(record):
    # An exception or a proposed test can be the only match for a new task.
    # Search today's judgment only. Never let prior revisions rank as current.
    decision = record.get("research_judgment") or {}
    details = [str(decision.get("note") or ""), str(decision.get("next_test") or "")]
    details.extend(str(term) for term in decision.get("search_aliases") or [])
    details.extend(str(x) for x in decision.get("limitations") or [])
    for item in decision.get("observations") or []:
        if isinstance(item, dict):
            details.extend(str(item.get(k, "")) for k in ("metric", "contrast", "count_unit"))
    details.extend(
        json.dumps(record[k], ensure_ascii=False, sort_keys=True)
        if isinstance(record.get(k), (dict, list)) else str(record.get(k) or "")
        for k in _FIELDS if record.get(k) is not None
    )
    return " ".join(details).strip()


_RECORD_ID = re.compile(r"(claim|concept|experiment|chunk)_[a-f0-9]{8,12}", re.I)


def id_entity(query):
    """Do not treat words such as 'experiment_setup' as a record locator."""
    match = _RECORD_ID.fullmatch(query.strip())
    return match[1].lower() + "s" if match else None


def candidates(state, entity, query, scope=None):
    """Resolve a locator within the allowed scope before validating material pins."""
    state = read_scope(state)
    if id_entity(query) == entity:
        key = query.strip().lower()
        rows = [r for r in state.list_kb(entity, scope_filter=scope) if r.get("id") == key]
        return effective_views(state, entity, rows)
    return state.views(entity, scope)


# Cache only de-identified term frequencies of large materials. This process-local
# accelerator cannot enumerate IDs or return text, ranking still iterates freshly
# authorized records and validates the exact text on every explicit search.
_TERM_LIMIT = 100_000
_terms = OrderedDict()
_term_lock = Lock()


def _term_digest(term):
    return hashlib.sha256(term.encode()).digest()


def _frequency(text, wanted, namespace):
    if namespace is None or len(text) < 4096:
        counts = Counter(tokens(text))
        return sum(counts.values()), {k: counts[k] for k in wanted & counts.keys()}

    key = hashlib.sha256(namespace + text.encode()).digest()
    with _term_lock:
        entry = _terms.get(key)
        if entry:
            _terms.move_to_end(key)
    if not entry:
        counts = Counter(tokens(text))
        entry = sum(counts.values()), {_term_digest(k): count for k, count in counts.items()}
        if len(counts) <= _TERM_LIMIT:
            with _term_lock:
                _terms[key] = entry
                total = sum(len(table) for _, table in _terms.values())
                while len(_terms) > 128 or total > _TERM_LIMIT:
                    _, (_, table) = _terms.popitem(last=False)
                    total -= len(table)
    size, table = entry
    return size, {k: n for k in wanted if (n := table.get(_term_digest(k)))}


def lexical_rank(records, query, *, namespace=None, terms_by_id=None):
    """BM25 over authenticated revisions, with exact-ID and phrase matches."""
    if not records or not query.strip():
        return [(r, 0.0) for r in records]
    folded = query.strip().casefold()
    exact = [(r, 100.0) for r in records if str(r.get("id", "")).casefold() == folded]
    if exact:
        return exact
    wanted = set(tokens(query))
    prepared = []
    df = Counter()
    for row in records:
        text = text_of(row)
        length, counts = _frequency(text, wanted, namespace)
        df.update(counts.keys())
        prepared.append((length, counts, folded in text.casefold()))
    mean_len = sum(p[0] for p in prepared) / len(records) or 1
    out = []
    for record, (length, counts, phrase) in zip(records, prepared):
        score = 3.0 if phrase else 0.0
        for term, freq in counts.items():
            idf = math.log(1 + (len(records) - df[term] + .5) / (df[term] + .5))
            score += idf * freq * 2.2 / (freq + 1.2 * (.25 + .75 * length / mean_len))
        if score > 0:
            if terms_by_id is not None:
                distinct = (term for term in counts if len(term) <= 64)
                terms_by_id[record["id"]] = sorted(
                    distinct, key=lambda term: (df[term], counts[term], -len(term), term)
                )[:4]
            out.append((record, score))
    return sorted(out, key=lambda pair: (-pair[1], str(pair[0].get("id", ""))))


def is_current(record):
    # A source revision has its own successor link, independent of claim
    # lifecycle. Direct historical references remain valid.
    if record.get("restriction") or record.get("superseded_by_chunk_id") or record.get("superseded_by_claim_id"):
        return False
    if (record.get("scope") != "org" and
            (record.get("research_judgment") or {}).get("status") in {"refuted", "withdrawn"}):
        return False
    # Awaiting scientific review is not an active finding. Keep the record
    # readable by ID / explicit review queries without auto-delivering it.
    if record.get("status") in {"needs_review", "stale", "withdrawn"} or record.get("adoption") == "proposed":
        return False
    if record.get("scope") == "org":
        from core.org_corrections import in_force
        return in_force(record)
    if record.get("status") in {"refuted", "superseded", "abandoned", "deprecated", "merged", "merged_into"}:
        return False
    standing = record.get("org_standing") or {}
    return standing.get("verdict") not in {"refuted", "superseded"}


def _invalid_source(state, row):
    """Check a local source against its pinned version. Never follow another project."""
    if row.get("origin_file_pin") is not None:
        from core.kb_file_evidence import file_is_current
        if not file_is_current(state, row["origin_file_pin"]):
            return "file_changed_or_unavailable"
    artifact = row.get("origin_artifact_id")
    version = row.get("origin_artifact_version")
    if not artifact or version is None or row.get("scope") == "org":
        return None
    if row.get("origin_content_hash"):
        from core.kb_file_evidence import pinned_artifact_record
        pin = {"artifact_id": artifact, "version": version, "sha256": row["origin_content_hash"]}
        return None if pinned_artifact_record(state, pin) else "artifact_changed_or_unavailable"
    if callable(getattr(state, "artifact_head", None)):
        head = state.artifact_head(artifact)
    elif getattr(state, "project_worktree", None):
        from core.ledger import workspace_store
        head = workspace_store(state.project_worktree).head(artifact)
    else:
        return "artifact_unavailable"
    if head is None or head.version != version:
        return "artifact_changed_or_unavailable"
    return None


def _dependencies(state):
    """Read typed dependency links from this branch only, including in read-only UI views."""
    from pathlib import Path
    from core.kb_edges import _read_edges
    worktree = getattr(state, "project_worktree", None)
    if worktree and (Path(worktree) / ".research/workspace.json").is_file():
        root = Path(worktree) / ".research/knowledge"
    else:
        root = getattr(state, "project_root", None) or getattr(state, "root", None)
        if not root and getattr(state, "project_id", None):
            from core.paths import project_dir
            root = project_dir(state.project_id)
    if not root:
        return []
    return [(edge["from"], edge["to"]) for edge in _read_edges(Path(root) / "kb_edges.jsonl")
            if edge.get("edge_type") in {"depends_on", "emerges_from", "sources"}
            and edge.get("from") and edge.get("to")]


def effective_views(state, entity: str, records: list[dict]) -> list[dict]:
    """Read-only restrictions based on this workspace's current evidence.

    Follow declared dependencies without changing the underlying lifecycle. A
    failed projection, delayed curator or read-only branch must not revive a
    withdrawn premise. Mere topic membership is not a hard dependency.
    """
    from collections import defaultdict, deque
    from core.research_state_reader import current_claim_views

    if not records or entity not in {"claims", "concepts", "chunks"}:
        return records
    if entity == "chunks":
        read = read_scope(state)
        return [{**r, "restriction": reason} if (reason := read.source_restriction(r)) else r
                for r in records]

    # The requested rows can be just one ID, or one scope. Build the graph
    # against all visible providers, never just against the search results.
    claims = state.list_kb("claims")
    if entity == "claims":
        requested = {r.get("id") for r in records}
        claims = [r for r in claims if r.get("id") not in requested] + list(records)
    claims = current_claim_views(state, claims)
    by_id = {r.get("id"): r for r in claims}
    if entity == "concepts":
        by_id.update({r.get("id"): r for r in records})
    reverse = defaultdict(set)
    required = set()
    for consumer, provider in _dependencies(state):
        # A project relationship cannot withdraw an organization record.
        if by_id.get(consumer, {}).get("scope") != "org":
            reverse[provider].add(consumer)
            required.add(provider)
    for r in list(by_id.values()):
        rid = r.get("id")
        for source in r.get("source_claim_ids") or []:
            reverse[source].add(rid)
            required.add(source)
        sources = r.get("sources") or []
        history = r.get("review_history") or []
        if r.get("research_judgment") and history and history[-1].get("research_judgment"):
            # A later scientific decision can replace the original evidence.
            sources = history[-1].get("evidence_ids") or []
            required.update(sources)
        for sid in sources:
            if isinstance(sid, str) and sid.startswith(("claim_", "chunk_")):
                reverse[sid].add(rid)
        for pin in r.get("evidence_links") or []:
            if pin.get("source_fingerprint") and pin.get("source_id") in sources:
                required.add(pin["source_id"])
        if entity == "concepts" and r.get("created_by_node_type") == "_curator" and r.get("created_by_run_id"):
            # Legacy concepts drafted in the very same curation pass as an
            # invalidated statement can repeat its wording. Quarantine this
            # projection only, keeping the historical concept unchanged.
            for cid in r.get("concept_ids") or []:
                if (by_id.get(cid, {}).get("created_by_run_id") == r["created_by_run_id"]
                        and by_id[cid].get("scope") == r.get("scope")):
                    reverse[rid].add(cid)

    for prefix, kind in (("chunk_", "chunks"), ("experiment_", "experiments"), ("concept_", "concepts")):
        wanted = {sid for sid in (reverse.keys() | required)
                  if isinstance(sid, str) and sid.startswith(prefix) and sid not in by_id}
        if wanted:
            rows = [r for r in state.list_kb(kind) if r.get("id") in wanted]
            if kind == "chunks":
                rows = effective_views(state, kind, rows)
            by_id.update({r["id"]: r for r in rows})

    for rid, r in by_id.items():
        for pin in r.get("evidence_links") or []:
            sid = pin.get("source_id")
            if (pin.get("source_fingerprint") and rid in reverse.get(sid, ()) and sid in by_id
                    and pin["source_fingerprint"] != evidence_fingerprint(by_id[sid])):
                by_id[rid] = {**r, "restriction": "source_revision_changed", "restricted_by": [sid]}
                break

    invalid = {rid for rid, r in by_id.items() if not is_current(r)} | (required - by_id.keys())
    queue = deque(sorted(invalid, key=str))
    while queue:
        provider = queue.popleft()
        for consumer in sorted(reverse.get(provider, ())):
            if consumer not in by_id or consumer in invalid:
                continue
            invalid.add(consumer)
            by_id[consumer] = {**by_id[consumer], "restriction": "dependency_unavailable",
                               "restricted_by": [provider]}
            queue.append(consumer)
    return [by_id.get(r.get("id"), r) for r in records]


def judgment_label(record):
    """Short, bounded correction suitable for the external-data frame."""
    judgment = record.get("research_judgment") or {}
    parts = []
    if judgment.get("status"):
        from core.scientific_questions import question_digest
        parts.append(question_digest(record))
    if record.get("restriction"):
        parts.append("restriction=" + str(record["restriction"]))
        if record.get("restricted_by"):
            parts.append(f"source={record['restricted_by'][0]}")
    return " · ".join(parts)


def compare_conditions(stored, requested):
    if not requested:
        return {"status": "not_requested", "missing": [], "conflicts": []}
    from core.scientific_questions import unknown
    # Both sides matter. An agent omitting one of the original conditions
    # cannot silently broaden an observation to a different population.
    if not isinstance(stored, dict) or not isinstance(requested, dict):
        return {"status": "unknown", "missing": [], "conflicts": []}
    missing = [k for k in dict.fromkeys([*requested, *stored])
               if unknown(stored.get(k)) or unknown(requested.get(k))]
    # Python compares True == 1 even inside lists or nested dimensions.
    def same(left, right):
        if isinstance(left, dict) and isinstance(right, dict):
            return left.keys() == right.keys() and all(same(v, right[k]) for k, v in left.items())
        if isinstance(left, list) and isinstance(right, list):
            return len(left) == len(right) and all(same(x, y) for x, y in zip(left, right))
        return left == right and isinstance(left, bool) == isinstance(right, bool)

    conflicts = [k for k, v in requested.items() if k not in missing and not same(stored[k], v)]
    return {"status": "conflict" if conflicts else "unknown" if missing else "exact",
            "missing": missing, "conflicts": conflicts}


def evidence_fingerprint(record):
    # Raw records and their projected views must hash the same conditions.
    # A delayed change in those conditions must invalidate prior citations.
    if record.get("claim_type") == "hypothesis" and (judgment := record.get("research_judgment")):
        from core.scientific_questions import prediction, substance
        statement = judgment.get("proposition") or record.get("claim_text") or ""
        # Changing the comparison, available sample, or supporting bytes can
        # invalidate downstream work even when the headline stays identical.
        record = {**record, "scope_dimensions": judgment.get("scope_dimensions") or {},
                  "claim_text": statement, "predicted_outcome": prediction(judgment, statement),
                  "decision": substance(judgment)}
    fields = ("claim_text", "text", "scope_dimensions", "falsification_criteria_structured",
              "falsification_criteria_text", "predicted_outcome", "origin_content_hash",
              "origin_artifact_version", "status", "superseded_by", "superseded_by_chunk_id")
    if "decision" in record and record.get("research_judgment"):
        fields += ("decision",)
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
    state = read_scope(state)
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
            if source_record.get("origin_file_pin") is not None:
                link["version_known"] = True
                link["file_pin"] = source_record["origin_file_pin"]
            if state.source_restriction(source_record):
                stale.append(source)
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


def _diverse_candidates(ordered, by_id):
    """Delay repetitive unreviewed prose within discovery. Never merge or discard evidence.

    Structured findings, corrections, complete scope requests and evidence-bearing
    claims keep their rank. This is a display hint only, never a deduplication key.
    """
    seen, first, later = set(), [], []
    for rid in ordered:
        row = by_id[rid]
        text = row.get("claim_text") or ""
        if (row.get("status") == "provisional" and not row.get("research_judgment")
                and not row.get("sources") and not row.get("restriction")
                and len(text) >= 60 and len(text) <= 1500):
            skeleton = re.sub(r"\b[0-9]+\b", "#", text.casefold())
            key = (row.get("scope"), row.get("claim_type"), " ".join(skeleton.split()))
            if key in seen:
                later.append(rid)
                continue
            seen.add(key)
        first.append(rid)
    return first + later, len(later)


def retrieve(state, entity, query, *, limit=20, records=None, scope=None, conditions=None,
             include_invalid=False, semantic=True, min_cosine=.70, current_view=False, rebuild=True):
    state = read_scope(state)
    if records is None:
        records = candidates(state, entity, query, scope)
    elif not current_view:
        records = effective_views(state, entity, records)
    corrections = []
    if entity == "claims" and not include_invalid:
        withdrawn = [row for row in records if row.get("scope") != "org" and
                     (row.get("research_judgment") or {}).get("status") in {"refuted", "withdrawn"}]
        corrections = [row for row, _ in lexical_rank(withdrawn, query)[:3]]
    records = [r for r in records if include_invalid or is_current(r)]
    namespace = None
    if entity == "chunks":
        identity = [getattr(state, field, None) for field in (
            "tenant_id", "project_id", "session_id", "project_worktree", "project_root"
        )]
        namespace = hashlib.sha256(json.dumps(identity, default=str).encode()).digest()
    terms_by_id = {} if entity == "chunks" else None
    lexical = lexical_rank(records, query, namespace=namespace, terms_by_id=terms_by_id)
    health = {"mode": "lexical", "semantic": "disabled", "scopes": {}, "record_count": len(records)}
    if not getattr(state, "project_id", None) and any(r.get("scope") == "project" for r in records):
        health["scopes"]["project"] = "lexical_only_without_project_id"
    semantic_hits = []
    exact = id_entity(query) == entity
    if exact:
        health["mode"] = "id"
    if (not exact and query.strip() and semantic and entity in {"claims", "concepts"}
            and os.getenv("HARNESS_DISABLE_SEMANTIC_DEDUP") != "1"):
        try:
            from core.embeddings import get_default_embedding_client
            from core import kb_vector_index as index

            client = get_default_embedding_client()
            query_method = getattr(client, "embed_query", None)
            vector = query_method(query) if callable(query_method) else client.embed([query])[0]
            project = index.project_index(state)
            ready = []
            for selected in (["project"] if getattr(state, "project_id", None) else []) + ["org"]:
                if scope and selected != scope:
                    continue
                project_id = project if selected == "project" else None
                try:
                    rebuilt = rebuild and index.rebuild_if_needed(selected, project_id, client=client)
                    if index.should_rebuild(selected, project_id, client=client):
                        health["scopes"][selected] = "source_changed_during_build" if rebuild else "rebuild_pending"
                    else:
                        # Even a valid manifest is suspect if it covers a different
                        # set of rows from the authorized State (e.g. wrong branch).
                        manifest = index.read_manifest(selected, project_id) or {}
                        indexed = set((manifest.get("record_fingerprints") or {}).get(entity, {}))
                        expected = {r.get("id") for r in records if r.get("scope") == selected}
                        if not expected.issubset(indexed):
                            health["scopes"][selected] = "incomplete_coverage"
                        elif not indexed:
                            health["scopes"][selected] = "empty"
                        else:
                            ready.append(selected)
                            health["scopes"][selected] = "rebuilt" if rebuilt else "ready"
                except Exception as exc:
                    health["scopes"][selected] = type(exc).__name__
            if ready:
                semantic_hits = index.query_across_scopes(entity, vector, max(30, limit * 3),
                    project_id=project, min_cosine=min_cosine, scopes=tuple(ready))
            failed = set(health["scopes"].values()) - {"ready", "rebuilt", "empty"}
            semantic_status = ("partial" if ready else "unavailable") if failed else ("ready" if ready else "empty")
            health.update(mode="hybrid" if ready else "lexical", semantic=semantic_status,
                          model_id=getattr(client, "model_id", "configured"))
        except Exception as exc:
            health.update(semantic="unavailable", reason=type(exc).__name__ + ": " + str(exc).splitlines()[0][:220])
    by_id = {r.get("id"): r for r in records}
    fusion, lex_score, sem_score = {}, {}, {}
    wanted = set(tokens(query)) if semantic_hits else set()
    for rank, (record, score) in enumerate(lexical):
        key = record.get("id")
        coverage = len(wanted & set(tokens(text_of(record)))) / len(wanted) if wanted else 0
        # One generic word must not outweigh a strong cross-language candidate.
        fusion[key] = fusion.get(key, 0) + (.35 * coverage if semantic_hits else 1) / (60 + rank + 1)
        lex_score[key] = score
    for rank, (key, score, selected) in enumerate(semantic_hits):
        if key in by_id and by_id[key].get("scope", selected) == selected:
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
    if entity == "claims" and query.strip() and not conditions and query.strip() not in by_id:
        ordered, deferred = _diverse_candidates(ordered, by_id)
        if deferred:
            health["similar_candidates_deferred"] = deferred
    if health["mode"] == "lexical" and query.strip() and not ordered:
        health["retry_hint"] = "Try alternate_queries with short translated terms or synonyms before creating a duplicate."
    result = []
    for key in ordered[:max(0, min(limit, 200))]:
        record = dict(by_id[key])
        record["retrieval"] = {"lexical_score": round(lex_score.get(key, 0), 6),
                               "semantic_score": round(float(sem_score.get(key, 0)), 6),
                               "candidate_only": True,
                               "condition_match": compare_conditions(record.get("scope_dimensions") or {}, conditions)}
        if terms_by_id and terms_by_id.get(key):
            record["retrieval"]["matched_terms"] = terms_by_id[key]
        if entity == "claims" and callable(getattr(state, "get_kb_record", None)):
            record["evidence"] = evidence_view(state, record)
        if entity == "claims" and record.get("research_judgment"):
            from core.scientific_questions import assess_effective
            record["question"] = assess_effective(state, record, conditions=conditions)
        if entity == "claims":
            # Lifecycle labels on legacy records do not authorize reuse.
            record["retrieval"]["use"] = (record["question"]["use"]
                                          if record.get("research_judgment") else "review_only")
        result.append(record)
    if hasattr(state, "hook_state"):
        state.hook_state.setdefault("_knowledge_retrieval", {})[entity] = health
    return {"records": result, "total_matched": len(ordered), "health": health, "corrections": corrections}
