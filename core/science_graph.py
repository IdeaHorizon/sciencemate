"""Versioned, problem-oriented research objects in the private notebook.

Only host-checked measurements may enter the empirical view. Relations, aliases,
model output and hypotheses are navigation, never additional observations.
A grant is for one node at one revision and never conveys its neighbours.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import unicodedata
from contextlib import contextmanager

from .research_learning import Notebook, digest, encode, required
from .side_effect_contract import promised_read_only

log = logging.getLogger(__name__)
KINDS = ("concept", "claim", "model", "method", "problem")
RELATIONS = ("uses", "requires", "explains", "tests", "competes", "related", "addresses")
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS science_heads (
 owner TEXT NOT NULL, id TEXT PRIMARY KEY, kind TEXT NOT NULL, origin TEXT NOT NULL,
 anchor TEXT NOT NULL, rev INTEGER NOT NULL, hash TEXT NOT NULL, body TEXT NOT NULL,
 retired INTEGER NOT NULL, stamp INTEGER NOT NULL, UNIQUE(owner,origin,anchor))""",
    "CREATE INDEX IF NOT EXISTS science_local ON science_heads(owner,retired,kind,stamp)",
    """CREATE INDEX IF NOT EXISTS science_observation_version ON science_heads(owner,hash)
       WHERE origin='observation' AND retired=0""",
    """CREATE TABLE IF NOT EXISTS science_terms (
 term TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(term,id))""",
    "CREATE INDEX IF NOT EXISTS science_words ON science_terms(id)",
    """CREATE TABLE IF NOT EXISTS science_edges (
 src TEXT NOT NULL,dst TEXT NOT NULL, relation TEXT NOT NULL, PRIMARY KEY(src,dst,relation))""",
    "CREATE INDEX IF NOT EXISTS science_parents ON science_edges(dst,src)",
    """CREATE TABLE IF NOT EXISTS science_grants (
 id TEXT NOT NULL, recipient TEXT NOT NULL, hash TEXT NOT NULL,
 expires REAL, token TEXT NOT NULL, PRIMARY KEY(id,recipient))""",
    "CREATE INDEX IF NOT EXISTS science_recipient ON science_grants(recipient,id)",
)


def norm(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def words(value):
    groups = re.findall(r"[\u3400-\u9fff]+|[^\W_]+", norm(value))
    result = set()
    for w in groups:
        if "\u3400" <= w[0] <= "\u9fff":
            result.update(w[i : i + 2] for i in range(max(1, len(w) - 1)))
        elif len(w) > 1 and w not in {
            "the",
            "are",
            "and",
            "for",
            "what",
            "how",
            "to",
            "with",
            "of",
            "an",
            "in",
            "is",
        }:
            result.add(w[:80])
    return result


def _id(value):
    if not re.fullmatch("[0-9a-f]{64}", required(value, 64)):
        raise ValueError("invalid object id")
    return value


def _text(value, n):
    s = required(value, n).strip()
    if any(ord(c) < 32 and c not in "\t\n" for c in s):
        raise ValueError("invalid control character")
    return s


def _array(value, size):
    if not isinstance(value, list) or len(value) > 6:
        raise ValueError("expected at most six strings")
    return list(dict.fromkeys(_text(s, size) for s in value))


def conditions(data):
    if not isinstance(data, dict) or len(data) > 8:
        raise ValueError("bounded conditions required")
    for key, value in data.items():
        if _text(key, 64) != key or (
            not isinstance(value, (str, bool, int, float)) and value is not None
        ):
            raise ValueError("invalid condition")
        if isinstance(value, str):
            _text(value, 160)
    if len(encode(data).encode()) > 1500:
        raise ValueError("conditions too large")
    return data


def _item(item):
    allowed = {
        "kind",
        "title",
        "statement",
        "aliases",
        "assumptions",
        "prediction",
        "falsifier",
        "conditions",
        "test",
        "links",
        "predicate",
        "probes",
        "limitations",
    }
    if not isinstance(item, dict) or item.keys() - allowed or item.get("kind") not in KINDS:
        raise ValueError("unsupported research object or reserved fields")
    kind = item["kind"]
    result = dict(
        kind=kind,
        title=_text(item.get("title"), 160),
        statement=_text(item.get("statement"), 1200),
        aliases=_array(item.get("aliases", []), 120),
        assumptions=_array(item.get("assumptions", []), 300),
        conditions=conditions(item.get("conditions", {})),
        links=[],
    )
    for key in ("prediction", "falsifier", "test", "limitations"):
        if key in item:
            result[key] = _text(item[key], 500)
    if kind in ("model", "claim") and not result.get("falsifier"):
        raise ValueError("a proposed explanation must have a falsifier")
    if "predicate" in item:
        from .science_inference import predicate

        if kind not in ("claim", "model", "problem"):
            raise ValueError("invalid predicate owner")
        result["predicate"] = predicate(item["predicate"])
    if "probes" in item:
        from .science_inference import probes

        if kind != "model":
            raise ValueError("only competing models forecast probe results")
        result["probes"] = probes(item["probes"])
    links = item.get("links", [])
    if not isinstance(links, list) or len(links) > 8:
        raise ValueError("too many relations")
    for edge in links:
        if (
            not isinstance(edge, dict)
            or set(edge) != {"relation", "target"}
            or edge["relation"] not in RELATIONS
        ):
            raise ValueError("invalid relation")
        link = dict(relation=edge["relation"], target=_id(edge["target"]))
        if link not in result["links"]:
            result["links"].append(link)
    return result


def _terms(node):
    labels = [node["title"], *node["aliases"]]
    exact = {"=" + norm(label) for label in labels}
    text = words(" ".join(labels)) | words(node.get("test", ""))
    return exact | set(sorted(text)[:100]) | set(sorted(words(node["statement"]))[:85])


def _opened(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='science_heads'"
    ).fetchone()


class Graph:
    def __init__(self, state, *, read_only=False):
        self.state = state
        if getattr(state, "tenant_id", None) and not getattr(state, "actor_id", None):
            raise PermissionError("actor_required")
        self.book = Notebook(state, read_only=True)
        self.owner = digest([self.book.scope, self.book.actor])
        self.read_only = read_only

    def _writable(self):
        self.book.check_scope()
        if self.read_only or promised_read_only(self.state) is not None:
            raise PermissionError("read-only research graph")
        if self.book.read_only:
            self.book = Notebook(self.state)

    @contextmanager
    def _db(self, write=False):
        self.book.check_scope()
        if write:
            self._writable()
        elif not self.book.path.exists():
            yield None
            return
        with self.book.transaction(write=write) as db:
            if write:
                for sql in _SCHEMA:
                    db.execute(sql)
            else:
                db.execute("BEGIN")
            yield db

    def _identity(self, origin, anchor):
        return digest([self.owner, origin, anchor])

    def _save(self, db, origin, anchor, doc, *, private=None, expected=None, retire=False):
        obj = self._identity(origin, anchor)
        old = db.execute(
            "SELECT * FROM science_heads WHERE owner=? AND id=?", (self.owner, obj)
        ).fetchone()
        rev = old["rev"] if old else 0
        if expected is not None and (type(expected) is not int or expected != rev):
            raise ValueError("stale object revision")
        body = dict(doc, origin=origin, id=obj, _private=private or {})
        raw = encode(body)
        if len(raw.encode()) > 23500:
            raise ValueError("research object too large")
        if old and old["body"] == raw and bool(old["retired"]) == retire:
            return obj, False
        rev += 1
        stamp = time.time_ns()
        checksum = digest([body, rev, retire])
        event = dict(node=body, revision=rev, digest=checksum, retired=retire)
        self.book._append(db, "science_revision", digest([obj, rev]), event)
        db.execute(
            "INSERT OR REPLACE INTO science_heads VALUES (?,?,?,?,?,?,?,?,?,?)",
            (self.owner, obj, doc["kind"], origin, anchor, rev, checksum, raw, int(retire), stamp),
        )
        db.execute("DELETE FROM science_terms WHERE id=?", (obj,))
        db.execute("DELETE FROM science_edges WHERE src=?", (obj,))
        if not retire:
            db.executemany(
                "INSERT INTO science_terms VALUES (?,?)", [(t, obj) for t in _terms(doc)]
            )
            db.executemany(
                "INSERT OR IGNORE INTO science_edges VALUES (?,?,?)",
                [(obj, edge["target"], edge["relation"]) for edge in doc["links"]],
            )
        return obj, True

    def _read(self, db, obj, *, stack=(), cache=None, observe=None):
        if cache is None:
            cache = {}
        if obj in stack or len(stack) > 16:
            raise ValueError("cyclic or over-deep research dependency")
        if obj in cache:
            return cache[obj]
        row = db.execute(
            """SELECT h.*,g.token AS grant_id,g.expires
             FROM science_heads h LEFT JOIN science_grants g ON g.id=h.id
                AND g.recipient=? AND g.hash=h.hash
             WHERE h.id=? AND h.retired=0 AND (h.owner=? OR g.id IS NOT NULL)""",
            (self.owner, obj, self.owner),
        ).fetchone()
        if not row:
            from .science_projection import calculation, imports

            # The observation's version hash doubles as a project-local method
            # handle. No second head, authority, or independent evidence count.
            source = db.execute(
                """SELECT id FROM science_heads WHERE owner=? AND hash=?
                   AND origin='observation' AND retired=0""",
                (self.owner, obj),
            ).fetchone()
            if source:
                evidence = self._read(
                    db, source["id"], stack=(*stack, obj), cache=cache, observe=observe
                )
                cache[obj] = calculation(evidence)
                return cache[obj]

            return next(imports(self, db, key=obj), None)
        if row["expires"] is not None and time.time() >= row["expires"]:
            return None
        body = json.loads(row["body"])
        if (
            digest([body, row["rev"], False]) != row["hash"]
            or body["id"] != obj
            or body["origin"] != row["origin"]
            or body["kind"] != row["kind"]
        ):
            raise ValueError("invalid science receipt")
        private = body.pop("_private")
        shared = row["owner"] != self.owner
        if shared and body["origin"] == "curator":
            from .inquiry import check_review

            if private.get("neighbors") or not check_review(self, db, body, row["grant_id"]):
                return None
        elif shared and (body["links"] or body["origin"] not in ("agent", "host", "finding")):
            return None
        if body["origin"] in ("survey", "reflection"):
            from .inquiry import still_current

            if not still_current(self, db, body):
                return None
        if body["origin"] == "synthesis":
            from .science_inference import synthesis_live

            if not synthesis_live(self, db, body["conditions"], private["pins"], observe=observe):
                return None
        if body["origin"] in ("projection", "observation"):
            from .science_projection import current

            if not current(self, db, body, private):
                return None
        for neighbor, fingerprint in private.get("neighbors", {}).items():
            dependency = self._read(db, neighbor, stack=(*stack, obj), cache=cache, observe=observe)
            if not dependency or dependency["digest"] != fingerprint:
                return None
        exposed = []
        for edge in body["links"]:
            parent = self._read(
                db, edge["target"], stack=(*stack, obj), cache=cache, observe=observe
            )
            if (
                not parent
                or parent["digest"] != edge.get("pinned")
                or edge.get("grant") != parent.get("grant")
            ):
                return None
            exposed.append(edge)
        status = {
            "problem": "open",
            "claim": "hypothesis",
            "model": "hypothesis",
            "concept": "definition",
            "method": "unverified_method",
            "evidence": "measured",
        }[body["kind"]]
        node = dict(
            body,
            revision=row["rev"],
            digest=row["hash"],
            status=status,
            links=exposed,
            local=not shared,
        )
        if node["origin"] == "synthesis":
            node["status"] = "evidence_summary"
        elif node["origin"] in ("inquiry", "survey", "reflection", "finding"):
            from .inquiry import _ORIGINS

            node["status"] = _ORIGINS[node["origin"]]
        if shared:
            node["grant"] = row["grant_id"]
        cache[obj] = node
        return node

    def _pin(self, db, doc):
        for link in doc["links"]:
            target = self._read(db, link["target"])
            if not target:
                raise ValueError("unknown or stale relation")
            link["pinned"] = target["digest"]
            if not target["local"]:
                link["grant"] = target["grant"]

    def _notify(self, node):
        if node["kind"] in ("problem", "concept") or node["origin"] in (
            "projection",
            "observation",
            "curator",
        ):
            return
        try:
            from .science_curator import enqueue

            enqueue(self.state, node)
        except Exception:
            log.debug("Scientific review deferred", exc_info=True)

    def record(self, item, *, node_id=None, expected=0):
        """Create a provisional idea or revise the explicitly selected current head."""
        doc = _item(item)
        with self._db(True) as db:
            if type(expected) is not int or expected < 0:
                raise ValueError("expected a revision")
            if node_id is None:
                if expected:
                    raise ValueError("revision requires object id")
                rows = db.execute(
                    """SELECT DISTINCT h.* FROM science_heads h
                   JOIN science_terms t USING(id) WHERE h.owner=? AND h.origin='agent'
                   AND h.kind=? AND t.term=? AND h.retired=0""",
                    (self.owner, doc["kind"], "=" + norm(doc["title"])),
                )
                for row in rows:
                    old = json.loads(row["body"])
                    if encode(old["conditions"]) == encode(doc["conditions"]):
                        node = self._read(db, row["id"])
                        if not node:
                            raise ValueError("stale dependencies require explicit revision")
                        return dict(
                            node, changed=False, existing=True, update_requires_revision=True
                        )
                anchor = digest([doc["kind"], norm(doc["title"]), doc["conditions"]])
            else:
                row = db.execute(
                    """SELECT * FROM science_heads WHERE owner=? AND id=?
                    AND origin='agent' AND retired=0""",
                    (self.owner, _id(node_id)),
                ).fetchone()
                if not row or not expected or row["kind"] != doc["kind"]:
                    raise ValueError("unknown editable object")
                # A revision can repin an authorized target, never strip a dependency.
                required_edges = {e["target"] for e in json.loads(row["body"])["links"]}
                if required_edges - {e["target"] for e in doc["links"]}:
                    raise ValueError("cannot remove provenance from a revision")
                anchor = row["anchor"]
                if encode(json.loads(row["body"])["conditions"]) != encode(doc["conditions"]):
                    raise ValueError("new conditions require a separate object")
            for label in [doc["title"], *doc["aliases"]]:
                for other in db.execute(
                    """SELECT h.id,h.body FROM science_heads h
                     JOIN science_terms t USING(id) WHERE h.owner=? AND h.origin='agent'
                     AND h.kind=? AND t.term=? AND h.retired=0""",
                    (self.owner, doc["kind"], "=" + norm(label)),
                ):
                    if other["id"] != node_id and encode(
                        json.loads(other["body"])["conditions"]
                    ) == encode(doc["conditions"]):
                        raise ValueError("title or alias already used in this scope")
            self._pin(db, doc)
            key, changed = self._save(db, "agent", anchor, doc, expected=expected)
            if any(e["target"] == key for e in doc["links"]):
                raise ValueError("self-link")
            node = self._read(db, key)
            if not node:
                raise ValueError("invalidated dependency")
        if changed:
            self._notify(node)
        return dict(node, changed=changed)

    def derive(self, source_id, source_digest, items, *, guard=None, neighbors=()):
        if not isinstance(items, list) or len(items) > 4:
            raise ValueError("at most four proposals")
        docs = [_item(i) for i in items]
        with self._db(True) as db:
            if guard is not None and guard(db) is not True:
                raise PermissionError("invalid review lease")
            source = self._read(db, _id(source_id))
            if (
                not source
                or not source["local"]
                or source["digest"] != source_digest
                or source["origin"] == "curator"
            ):
                raise ValueError("review source changed")
            pins = {}
            for key in neighbors:
                dependency = self._read(db, _id(key))
                if not dependency or not dependency["local"] or len(pins) >= 3:
                    raise ValueError("invalid review dependency")
                pins[key] = dependency["digest"]
            seen = set()
            result = []
            for doc in docs:
                if doc["conditions"] and encode(doc["conditions"]) != encode(source["conditions"]):
                    raise ValueError("curator cannot change scope")
                doc["conditions"] = source["conditions"]
                doc["links"] = [link for link in doc["links"] if link["target"] != source_id]
                doc["links"].append(dict(relation="requires", target=source_id))
                self._pin(db, doc)
                name = doc["kind"]
                signature = (name, norm(doc["title"]))
                if signature in seen:
                    continue
                seen.add(signature)
                anchor = f"{source_id}:{name}:{digest(signature)}"
                key, changed = self._save(db, "curator", anchor, doc, private=dict(neighbors=pins))
                node = self._read(db, key)
                if not node:
                    raise ValueError("invalid proposal dependency")
                result.append(dict(node, changed=changed))
            live = {n["id"] for n in result}
            for row in db.execute(
                """SELECT * FROM science_heads WHERE owner=? AND origin='curator'
                AND anchor LIKE ? AND retired=0""",
                (self.owner, source_id + ":%"),
            ).fetchall():
                if row["id"] not in live:
                    self._retire(db, row)
            if not all(self._read(db, n["id"]) for n in result):
                raise ValueError("stale proposal set")
        return result

    def _retire(self, db, row):
        doc = json.loads(row["body"])
        private = doc.pop("_private")
        self._save(
            db, row["origin"], row["anchor"], doc, expected=row["rev"], private=private, retire=True
        )

    def withdraw(self, node_id, *, expected_digest, agent_only=False):
        with self._db(True) as db:
            row = db.execute(
                "SELECT * FROM science_heads WHERE owner=? AND id=? AND retired=0",
                (self.owner, _id(node_id)),
            ).fetchone()
            if (
                not row
                or row["hash"] != expected_digest
                or (agent_only and row["origin"] != "agent")
            ):
                raise ValueError("stale or protected research object")
            self._retire(db, row)

    def get(self, node_id):
        with self._db() as db:
            if db is None:
                return None
            if not _opened(db):
                from .science_projection import imports

                return next(imports(self, db, key=_id(node_id)), None)
            return self._read(db, _id(node_id))

    def decision_version(self, node_id, *, observe=None, expected=None):
        """A handoff depends on current evidence and enabled procedures as well as text."""
        from .science_curator import skills
        from .science_inference import evaluate

        bindings = []
        implications = []
        with self._db() as db:
            if db is None:
                return None
            cache = {}
            if _opened(db):
                node = self._read(db, _id(node_id), cache=cache, observe=observe)
            else:
                from .science_projection import imports

                node = next(imports(self, db, key=_id(node_id)), None)
            if not node or (
                expected is not None
                and (
                    node["digest"] != expected["digest"]
                    or node.get("grant") != expected.get("grant")
                )
            ):
                return None
            for k, dep in sorted(cache.items()):
                if dep.get("predicate"):
                    result = evaluate(self, dep["predicate"], dep["conditions"], db=db)
                    implications.append((k, result["digest"]))
                    if observe is not None:
                        observe(result)
                if dep["origin"] in ("inquiry", "finding", "survey", "reflection"):
                    from .inquiry import _survey

                    view = _survey(self, db, dep["contract"])
                    implications.append((k, view["digest"]))
                    if observe is not None:
                        observe(dict(view, contract=dep["contract"]))
                if dep["kind"] == "method":
                    bindings.append(dep)
        head = [node["digest"], node.get("grant")]
        for method in bindings:
            implications.append((method["id"], digest(skills(self.state, method))))
        return digest(head + [implications] if implications else head)

    def projected(self, claim_id):
        return self.get(self._identity("projection", required(claim_id)))

    def search(self, query="", *, kind=None, limit=10):
        if kind is not None and kind not in (*KINDS, "evidence"):
            raise ValueError("unknown kind")
        if (
            not isinstance(query, str)
            or len(query) > 512
            or type(limit) is not int
            or not 1 <= limit <= 30
        ):
            raise ValueError("invalid search parameters")
        with self._db() as db:
            if db is None:
                return []
            result = self._search(db, query, kind, limit) if _opened(db) else []
            if kind in (None, "evidence") and len(result) < limit:
                from .science_projection import imports

                for entry in imports(self, db, query=query):
                    result.append(entry)
                    if len(result) >= limit:
                        break
            return result

    def _search(self, db, query, kind, limit):
        args = []
        join = ""
        score = "0"
        if query.strip():
            terms = sorted(words(query))[:40] + ["=" + norm(query)]
            join = (
                "JOIN science_terms t ON h.id=t.id AND t.term IN ("
                + ",".join("?" * len(terms))
                + ")"
            )
            args.extend(terms)
            score = "sum(CASE WHEN substr(t.term,1,1)='=' THEN 100 ELSE 1 END)"
        sql = f"""SELECT h.id AS id,{score} AS weight,h.stamp AS stamp FROM science_heads h {join}
           LEFT JOIN science_grants g ON g.id=h.id AND g.recipient=? AND g.hash=h.hash
           WHERE h.retired=0 AND (h.owner=? OR g.id IS NOT NULL)"""
        args.extend((self.owner, self.owner))
        if kind:
            sql += " AND h.kind=?"
            args.append(kind)
        sql += " GROUP BY h.id"
        if kind == "method" or (kind is None and query.strip()):
            from .science_projection import method_weight

            weight = method_weight(query)
            if weight is not None:
                sql += """ UNION ALL SELECT hash,?,stamp FROM science_heads
                           WHERE owner=? AND origin='observation' AND retired=0"""
                args.extend((weight, self.owner))
        sql += " ORDER BY weight DESC,stamp DESC,id"
        results = []
        cache = {}
        for row in db.execute(sql, args):
            obj = self._read(db, row["id"], cache=cache)
            if obj:
                results.append(obj)
            if len(results) >= limit:
                break
        return results

    def grant(
        self,
        target,
        node_id,
        *,
        expected_digest,
        actor,
        authorize,
        expires=None,
        revoke=False,
        parent_grant=None,
    ):
        """Host-only exact-revision approval, never a recursive grant."""
        if (
            not isinstance(target, Graph)
            or target.owner == self.owner
            or target.book.path != self.book.path
        ):
            raise PermissionError("invalid recipient")
        if expires is not None and (
            type(expires) not in (int, float)
            or not math.isfinite(expires)
            or expires <= time.time()
        ):
            raise ValueError("future expiration required")
        self.book.check_scope()
        target.book.check_scope()
        key = _id(node_id)
        source = dict(
            scope=self.book.scope,
            owner=self.owner,
            id=key,
            digest=_id(expected_digest),
            operation="revoke" if revoke else "grant",
            expires=expires,
        )
        if parent_grant is not None:
            source["parent_grant"] = _id(parent_grant)
        recipient = dict(scope=target.book.scope, owner=target.owner)
        if authorize(required(actor), source, recipient) is not True:
            raise PermissionError("grant denied")
        with self._db(True) as db:
            row = db.execute(
                "SELECT * FROM science_heads WHERE id=? AND owner=?", (key, self.owner)
            ).fetchone()
            if not row:
                raise ValueError("unknown source")
            if revoke:
                count = db.execute(
                    "DELETE FROM science_grants WHERE id=? AND recipient=? AND hash=?",
                    (key, target.owner, expected_digest),
                ).rowcount
                if not count:
                    raise ValueError("stale grant")
                token = None
            else:
                obj = self._read(db, key)
                if not obj or obj["digest"] != expected_digest:
                    raise ValueError("current, self-contained source required")
                token = digest([key, target.owner, expected_digest, time.time_ns()])
                if parent_grant is not None:
                    from .inquiry import _ADVICE, authorize_review

                    parent = authorize_review(self, target, db, obj, parent_grant)
                    db.execute(_ADVICE)
                    db.execute(
                        "INSERT OR REPLACE INTO review_grants VALUES (?,?,?,?,?)",
                        (key, target.owner, token, parent, parent_grant),
                    )
                elif obj["links"] or obj["origin"] not in ("host", "agent", "finding"):
                    raise ValueError("current, self-contained source required")
                db.execute(
                    "INSERT OR REPLACE INTO science_grants VALUES (?,?,?,?,?)",
                    (key, target.owner, expected_digest, expires, token),
                )
            event = dict(
                id=key,
                recipient=target.owner,
                hash=expected_digest,
                actor=actor,
                token=token,
                revoke=revoke,
                expires=expires,
                stamp=time.time_ns(),
            )
            self.book._append(db, "science_grant", digest(event), event)
            target.book.check_scope()
            return token

    def history(self, node_id, *, limit=8):
        """Proof of prior revisions, without replaying retracted text."""
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("invalid revision limit")
        with self._db() as db:
            if db is None or not _opened(db):
                return []
            row = db.execute(
                "SELECT * FROM science_heads WHERE id=? AND owner=?", (_id(node_id), self.owner)
            ).fetchone()
            if not row:
                return []
            out = []
            for rev in range(row["rev"], max(0, row["rev"] - limit), -1):
                before = db.execute(
                    """SELECT body,stamp FROM events WHERE scope=?
                    AND kind='science_revision' AND id=?""",
                    (self.book.scope, digest([node_id, rev])),
                ).fetchone()
                state = json.loads(before["body"])
                if state["digest"] != digest([state["node"], rev, state["retired"]]):
                    raise ValueError("inconsistent revision history")
                out.append(
                    dict(
                        revision=rev,
                        digest=state["digest"],
                        stamp=before["stamp"],
                        retired=state["retired"],
                        origin=state["node"]["origin"],
                    )
                )
            return out

    def inspect(self, node_id):
        from .science_inference import inspect

        return inspect(self, _id(node_id))

    def frontier(self, query="", *, limit=5):
        from .science_inference import frontier

        return frontier(self, query, limit)
