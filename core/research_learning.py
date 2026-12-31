"""Private research notebook. Only host services may attest, share or retract.

The account database is outside checkouts. A scope is derived from the live
State, never from a model argument. Raw data and model transcripts stay with
their projects. This store holds immutable, bounded receipts and pointers.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from hashlib import sha256

from shared.lib.private_files import mkdir_private

from .paths import user_root
from .review_receipts import scope_key


def encode(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def required(value, limit=256):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("missing or oversized field")
    return value


_SCHEMA = """
CREATE TABLE IF NOT EXISTS observation_origins (
 scope TEXT PRIMARY KEY, locator TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
 scope TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL, stamp REAL NOT NULL,
 PRIMARY KEY(scope,kind,id));
CREATE INDEX IF NOT EXISTS recent_events ON events(scope,kind,stamp);
CREATE TABLE IF NOT EXISTS versions (
 scope TEXT NOT NULL, topic TEXT NOT NULL, lineage TEXT NOT NULL, rev INTEGER NOT NULL,
 digest TEXT NOT NULL, body TEXT NOT NULL, recorded REAL NOT NULL,
 PRIMARY KEY(scope,topic,lineage,rev));
CREATE TABLE IF NOT EXISTS heads (
 scope TEXT NOT NULL, topic TEXT NOT NULL, lineage TEXT NOT NULL, rev INTEGER NOT NULL,
 PRIMARY KEY(scope,topic,lineage));
CREATE TABLE IF NOT EXISTS shares (
 source TEXT NOT NULL, topic TEXT NOT NULL, lineage TEXT NOT NULL, rev INTEGER NOT NULL,
 target TEXT NOT NULL, actor TEXT NOT NULL, receipt TEXT NOT NULL,
 PRIMARY KEY(source,topic,lineage,target));
CREATE INDEX IF NOT EXISTS grants_by_target ON shares(target,topic);
CREATE TABLE IF NOT EXISTS grant_terms (
 source TEXT NOT NULL, topic TEXT NOT NULL, lineage TEXT NOT NULL, target TEXT NOT NULL,
 recipient TEXT NOT NULL, expires REAL, purpose TEXT NOT NULL, grant_id TEXT NOT NULL,
 PRIMARY KEY(source,topic,lineage,target));
CREATE TABLE IF NOT EXISTS jobs (
 scope TEXT NOT NULL, id TEXT NOT NULL, mode TEXT NOT NULL, payload TEXT NOT NULL,
 status TEXT NOT NULL, attempts INTEGER NOT NULL, until REAL NOT NULL, token TEXT,
 result TEXT, reserved INTEGER NOT NULL DEFAULT 0, stamp REAL NOT NULL,
 PRIMARY KEY(scope,id));
CREATE INDEX IF NOT EXISTS work ON jobs(scope,status,until);
CREATE TABLE IF NOT EXISTS method_bindings (
 scope TEXT NOT NULL, actor TEXT NOT NULL, topic TEXT NOT NULL, cohort TEXT NOT NULL,
 protocol TEXT NOT NULL, spec TEXT NOT NULL, enabled INTEGER NOT NULL,
 PRIMARY KEY(scope,actor));
CREATE INDEX IF NOT EXISTS method_group ON method_bindings(actor,cohort,protocol,enabled);
CREATE TABLE IF NOT EXISTS method_checks (
 scope TEXT NOT NULL, actor TEXT NOT NULL, decision TEXT NOT NULL, id TEXT NOT NULL,
 choice TEXT NOT NULL, verdict TEXT NOT NULL, output TEXT NOT NULL, job TEXT,
 retired INTEGER NOT NULL DEFAULT 0, stamp REAL NOT NULL, PRIMARY KEY(scope,actor,decision),
 UNIQUE(scope,id));
CREATE INDEX IF NOT EXISTS checked_recipes ON method_checks(scope,actor,retired);
CREATE TABLE IF NOT EXISTS budget (
 scope TEXT NOT NULL, period TEXT NOT NULL, spent INTEGER NOT NULL,
 PRIMARY KEY(scope,period));
"""


class Notebook:
    def __init__(self, state, *, read_only=False):
        self.read_only = read_only
        self.project = required(state.project_id)
        self.run = required(state.run_id)
        self.task = getattr(state, "task_instance_uuid", None)
        self.state = state
        self.scope = scope_key(state)
        self.tenant = getattr(state, "tenant_id", None)
        self.actor = getattr(state, "actor_id", None)
        self.owner = os.getenv("HARNESS_FRAMEWORK_USER_ID", "")
        namespace = digest([self.tenant, self.owner])
        self.root = user_root() / "learning" / namespace
        self.path = self.root / "v1.sqlite"
        if self.root.resolve() != self.root.absolute() or self.path.is_symlink():
            raise PermissionError("redirected learning store")
        if read_only:
            return
        mkdir_private(self.root)
        with self.transaction() as db:
            db.executescript(_SCHEMA)

    def check_scope(self):
        if (
            self.scope != scope_key(self.state)
            or self.actor != getattr(self.state, "actor_id", None)
            or self.path.is_symlink()
            or self.root.resolve() != self.root.absolute()
            or self.owner != os.getenv("HARNESS_FRAMEWORK_USER_ID", "")
            or self.root.parent != user_root() / "learning"
        ):
            raise PermissionError("learning scope changed")

    @contextmanager
    def transaction(self, *, write=False):
        self.check_scope()
        if self.read_only and write:
            raise PermissionError("read-only research notebook")
        location = self.path.as_uri() + "?mode=ro" if self.read_only else self.path
        db = sqlite3.connect(location, uri=self.read_only, timeout=3, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            self.check_scope()
            if write:
                db.commit()
        finally:
            db.close()

    def _append(self, db, kind, key, body):
        raw = encode(body)
        if len(raw.encode()) > 32_768:
            raise ValueError("event too large")
        prev = db.execute(
            "SELECT body FROM events WHERE scope=? AND kind=? AND id=?",
            (self.scope, kind, key),
        ).fetchone()
        if prev:
            if prev[0] != raw:
                raise ValueError("immutable receipt conflict")
            return False
        db.execute(
            "INSERT INTO events VALUES (?,?,?,?,?)",
            (self.scope, kind, key, raw, time.time()),
        )
        return True

    def event(self, kind, key, body):
        if required(kind).startswith("science_"):
            raise PermissionError("reserved research graph receipt")
        with self.transaction(write=True) as db:
            return self._append(db, required(kind), required(key), body)

    def recent(self, kind, limit=10):
        if required(kind).startswith("science_"):
            raise PermissionError("use the actor-scoped graph history")
        with self.transaction() as db:
            return [
                dict(id=row["id"], body=json.loads(row["body"]), at=row["stamp"])
                for row in db.execute(
                    "SELECT * FROM events WHERE scope=? AND kind=? ORDER BY stamp DESC LIMIT ?",
                    (self.scope, kind, min(100, max(0, limit))),
                )
            ]

    def unresolved(self, limit=3):
        """Select after excluding settled decisions, without creating a book on first read."""
        from .method_comparisons import effective_outcomes

        if not self.path.is_file():
            return []
        with self.transaction() as db:
            rows = db.execute(
                f"""WITH effective AS ({effective_outcomes(db)})
                   SELECT d.id, d.body, d.stamp
                   FROM events AS d
                   WHERE d.scope=:scope AND d.kind='decision' AND d.id NOT IN (
                       SELECT id FROM effective)
                   ORDER BY d.stamp DESC, d.id DESC LIMIT :limit""",
                {"scope": self.scope, "limit": min(100, max(0, limit))},
            )
            return [
                {"id": row["id"], "body": json.loads(row["body"]), "at": row["stamp"]}
                for row in rows
            ]

    def decide(
        self,
        key,
        *,
        question,
        choice,
        alternative,
        falsifier,
        probability=None,
        refs=(),
    ):
        if probability is not None and (
            type(probability) not in (int, float) or not 0 <= probability <= 1
        ):
            raise ValueError("invalid probability")
        if not isinstance(refs, (tuple, list)) or len(refs) > 12:
            raise ValueError("invalid references")
        body = dict(
            run=self.run,
            task=self.task,
            question=required(question, 1500),
            choice=required(choice, 1500),
            alternative=required(alternative, 1500),
            falsifier=required(falsifier, 1500),
            probability=probability,
            refs=[required(v) for v in refs],
        )
        self.event("decision", key, body)
        return digest(body)

    def use(self, key, *, family, revision, stage, action=None, output=None):
        if stage not in ("opportunity", "exposed", "loaded", "applied", "rejected"):
            raise ValueError("verification is a separate operation")
        if stage in ("applied", "rejected"):
            required(action)
            required(output)
        body = dict(
            decision=required(key),
            family=required(family),
            revision=required(revision),
            stage=stage,
            action=action,
            output=output,
        )
        with self.transaction(write=True) as db:
            decision = self._decision(db, key)
            if family.startswith("checked::") and stage == "applied":
                from .autonomous_learning import validate_application

                validate_application(db, self, decision, family, revision)
            return self._append(db, "use", digest(body), body)

    def _decision(self, db, key):
        row = db.execute(
            "SELECT body FROM events WHERE scope=? AND kind='decision' AND id=?",
            (self.scope, key),
        ).fetchone()
        if not row:
            raise KeyError("unknown decision")
        return json.loads(row[0])

    def settle(self, key, *, checker, output, passed, measured=None, observed=None):
        """Called by an external checker. Prediction event and task success may differ."""
        if not all(x is None or type(x) is bool for x in (passed, observed)):
            raise ValueError("expected true, false or unknown")
        for unit, value in (measured or {}).items():
            if unit not in (
                "cpu_s",
                "gpu_s",
                "wall_s",
                "tokens",
                "bytes",
                "usd",
                "human_s",
            ):
                raise ValueError("unknown cost unit")
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("invalid measured cost")
        with self.transaction(write=True) as db:
            decision = self._decision(db, key)
            probability = decision["probability"]
            loss = (
                (probability - observed) ** 2
                if observed is not None and probability is not None
                else None
            )
            result = dict(
                checker=required(checker),
                output=required(output),
                passed=passed,
                observed=observed,
                brier=loss,
                measured=measured or None,
            )
            self._append(db, "outcome", key, result)
            return result

    def revise(
        self,
        topic,
        lineage,
        *,
        expected,
        finding,
        conditions,
        direction,
        source,
        kind="finding",
    ):
        """One current contribution per question and independent source family."""
        if direction not in ("supports", "refutes", "unknown", "withdrawn"):
            raise ValueError("invalid evidence direction")
        if kind not in ("finding", "method", "open_question", "asset"):
            raise ValueError("invalid kind")
        if not isinstance(conditions, dict) or not conditions:
            raise ValueError("explicit scope required")
        for key, value in conditions.items():
            required(key)
            required(value)
        body = dict(
            finding=required(finding, 3000),
            conditions=conditions,
            kind=kind,
            direction=direction,
            source=required(source),
        )

        # Preserve the original lane for existing owner commands. Different
        # conditions create a sibling lane instead of overwriting the first.
        required(topic)
        required(lineage)
        if lineage.startswith("observation:"):
            raise PermissionError("reserved observation namespace")
        with self.transaction(write=True) as db:
            prev = self._head(db, topic, lineage)
            if prev and json.loads(prev["body"])["conditions"] != conditions:
                sibling = "slice:" + digest([lineage, conditions])
                if expected == prev["rev"] and not self._head(db, topic, sibling):
                    expected = 0
                lineage = sibling
            if type(expected) is not int:
                raise ValueError("expected revision required")
            return self._store(db, topic, lineage, body, expected=expected)

    def _head(self, db, topic, lineage):
        return db.execute(
            """SELECT rev,digest,body FROM versions JOIN heads USING(scope,topic,lineage,rev)
               WHERE scope=? AND topic=? AND lineage=?""",
            (self.scope, topic, lineage),
        ).fetchone()

    def _store(self, db, topic, lineage, body, *, expected):
        raw = encode(body)
        if len(raw.encode()) > 8192:
            raise ValueError("oversize finding")
        identity = (self.scope, required(topic), required(lineage))
        head = self._head(db, topic, lineage)
        previous = head["rev"] if head else 0
        fingerprint = digest(body)
        if head and head["digest"] == fingerprint:
            return dict(revision=previous, digest=fingerprint, changed=False, lineage=lineage)
        if expected is not None and expected != previous:
            raise ValueError("stale head")
        revision = previous + 1
        db.execute(
            "INSERT INTO versions VALUES (?,?,?,?,?,?,?)",
            (*identity, revision, fingerprint, raw, time.time()),
        )
        db.execute("INSERT OR REPLACE INTO heads VALUES (?,?,?,?)", (*identity, revision))
        return dict(revision=revision, digest=fingerprint, changed=True, lineage=lineage)

    def share(
        self,
        target,
        topic,
        lineage,
        *,
        actor,
        expected_digest,
        authorize,
        revoke=False,
        expires=None,
        purpose="research",
    ):
        """Only an authenticated host calls this with two independently resolved scopes.

        No grant chains. Changes to the source revision invalidate the grant on read.
        Only share records already redacted and checked for this destination.
        """
        required(actor)
        if purpose not in ("research", "review"):
            raise ValueError("invalid purpose")
        if expires is not None and (
            type(expires) not in (float, int)
            or not math.isfinite(expires)
            or expires <= time.time()
        ):
            raise ValueError("future expiry required")
        target.check_scope()
        if (
            self.scope == target.scope
            or self.path != target.path
            or self.tenant != target.tenant
            or authorize(actor, self.scope, target.scope) is not True
        ):
            raise PermissionError("permission denied")
        identity = (self.scope, topic, lineage)
        with self.transaction(write=True) as db:
            grant_id = digest([*identity, target.scope, expected_digest, time.time_ns()])
            db.execute(
                "DELETE FROM grant_terms WHERE source=? AND topic=? AND lineage=? AND target=?",
                (*identity, target.scope),
            )
            if revoke:
                old = db.execute(
                    """DELETE FROM shares WHERE source=? AND topic=? AND lineage=?
                                  AND target=? AND receipt=?""",
                    (*identity, target.scope, expected_digest),
                )
                if old.rowcount != 1:
                    raise ValueError("unknown or changed approval")
            else:
                row = db.execute(
                    """SELECT * FROM versions JOIN heads USING(scope,topic,lineage,rev)
                                    WHERE scope=? AND topic=? AND lineage=?""",
                    identity,
                ).fetchone()
                if not row or row["digest"] != expected_digest:
                    raise ValueError("missing or changed source")
                from .daily_learning import live

                item = json.loads(row["body"])
                if "proof" in item and not live(self, db, self.scope, item, {}):
                    raise ValueError("source no longer verified")
                if item["direction"] == "withdrawn":
                    raise ValueError("source withdrawn")
                db.execute(
                    "INSERT OR REPLACE INTO shares VALUES (?,?,?,?,?,?,?)",
                    (*identity, row["rev"], target.scope, actor, expected_digest),
                )
                db.execute(
                    "INSERT INTO grant_terms VALUES (?,?,?,?,?,?,?,?)",
                    (*identity, target.scope, digest(target.actor), expires, purpose, grant_id),
                )
            target.check_scope()
            audit = dict(
                receipt=grant_id,
                expires=expires,
                purpose=purpose,
                topic=topic,
                lineage=lineage,
                digest=expected_digest,
                actor=actor,
                target=target.scope,
                revoke=revoke,
                at=time.time_ns(),
            )
            self._append(db, "share", digest(audit), audit)

    def _visible(self, db, topic=None, conditions=None):
        from .daily_learning import live
        from .scientific_questions import unknown

        # The receipt AND revision must match. Sharing a revision never grants
        # its successors. Old databases need no write on their read-only path.
        where = ""
        args = []
        if topic is not None:
            where += " AND h.topic=? AND json_extract(v.body,'$.conditions')=?"
            args += [required(topic), encode(conditions)]
        guarded = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='grant_terms'"
        ).fetchone()
        # Legacy grants remain discoverable as review material only. No index
        # rebuild silently extends their authority.
        join = (
            " LEFT JOIN grant_terms t ON t.source=g.source AND t.target=g.target"
            " AND t.topic=g.topic AND t.lineage=g.lineage "
            if guarded
            else ""
        )
        terms = (
            "t.purpose, t.recipient, t.expires, t.grant_id" if guarded else "NULL,NULL,NULL,NULL"
        )
        rows = db.execute(
            f"""WITH visible AS (
                SELECT h.*,v.digest,v.body,'research' purpose,NULL recipient,
                       NULL expires,NULL grant_id
                  FROM heads h JOIN versions v
                  USING(scope,topic,lineage,rev) WHERE h.scope=? {where}
                UNION ALL
                SELECT h.*,v.digest,v.body,{terms} FROM shares g JOIN heads h ON
                  g.source=h.scope AND g.topic=h.topic AND g.lineage=h.lineage AND g.rev=h.rev
                JOIN versions v ON v.scope=h.scope AND v.topic=h.topic AND v.lineage=h.lineage
                  AND v.rev=h.rev AND g.receipt=v.digest {join} WHERE g.target=? {where})
                SELECT * FROM visible WHERE json_extract(body,'$.direction')!='withdrawn'
                ORDER BY topic,lineage""",
            (self.scope, *args, self.scope, *args),
        )
        origins = {}
        for row in rows:
            if row["recipient"] and digest(self.actor) != row["recipient"]:
                continue
            if row["expires"] is not None and time.time() >= row["expires"]:
                continue
            item = json.loads(row["body"])
            if row["digest"] != digest(item):
                raise ValueError("invalid record digest")
            if unknown(item["conditions"]):
                continue
            if "proof" in item and not live(self, db, row["scope"], item, origins):
                continue
            if row["purpose"] != "research":
                item.pop("proof", None)
            yield row, item

    @staticmethod
    def source_groups(rows):
        """Group observations by workspace and any shared input."""
        from .scientific_judgment import _clusters

        entries = {}
        for i, (row, item) in enumerate(rows):
            inputs = item.get("proof", {}).get("inputs")
            if inputs:
                for source in inputs:
                    entries[(row["scope"], source, i)] = i
            else:
                # Preserve legacy source collapsing. These records have no experimental standing.
                key = "note:" + digest(item["source"])
                entries[(key, key, i)] = i
        return _clusters(entries)

    def retrieve(self, topic, conditions, *, limit=3):
        """Resolve all authority and contradictions before limiting the display."""
        from .autonomous_learning import current, read_snapshot

        if not isinstance(conditions, dict):
            raise ValueError("conditions must be an object")
        with read_snapshot(self) as db:
            rows = list(self._visible(db, topic, conditions))
            methods = current(self.state, db=db, book=self)
        groups = self.source_groups(rows)
        lanes, directions, representatives = set(), {}, {}
        for row, item in rows:
            proof = item.pop("proof", {})
            if row["grant_id"]:
                item["grant"] = row["grant_id"]
            group = digest(item["source"])
            if proof:
                from .daily_learning import proposition_key

                body = json.loads(item["finding"])
                target = proposition_key(body["proposition"], body["checks"])
            else:
                target = "unverified:" + item["kind"]
            direction = item["direction"]
            lanes.add(row["lineage"])
            directions.setdefault(target, set()).add(direction)
            key = (target, group, direction)
            # The private claim locator and donor paths never leave this API.
            record = dict(
                item,
                revision=row["rev"],
                digest=row["digest"],
                group=group,
                verification=proof.get("verifier", "unverified"),
                eligible=False,
            )
            if key not in representatives or row["digest"] < representatives[key]["digest"]:
                representatives[key] = record

        conflict = False
        records = []
        for (target, _, direction), item in representatives.items():
            votes = directions[target]
            disputed = {"supports", "refutes"} <= votes
            conflict |= disputed
            eligible = item["verification"] != "unverified" and votes == {"supports"}
            use = (
                "conflict"
                if disputed
                else "conditional"
                if eligible
                else "counterevidence"
                if direction == "refutes"
                else "review_only"
            )
            records.append(dict(item, eligible=eligible, use=use))
        records.sort(
            key=lambda r: (
                r["use"] != "conflict",
                r["direction"] != "refutes",
                not r["eligible"],
                r["digest"],
            )
        )
        match = methods.get("topic") == topic and methods.get("conditions") == conditions
        result = dict(independent=len(groups), contributions=len(lanes))
        if match:
            if methods.get("comparisons"):
                result["comparisons"] = methods["comparisons"]
            if methods["records"]:
                # A measurement and a procedure have different targets.
                conflict |= bool(methods["conflict"])
                result.update(independent=methods["independent"], finding_lineages=len(groups))
                records = methods["records"] + records
                records.sort(key=lambda r: r["direction"] == "supports")
        return dict(
            result,
            status="conflict" if conflict else "ok",
            records=records[: max(0, min(3, limit))],
        )

    def require_current(self, topic, conditions, receipt, *, grant=None):
        """Host must call again at point of use, never trust an earlier tool result."""
        view = self.retrieve(topic, conditions)
        for row in view["records"]:
            if (
                row.get("eligible")
                and row.get("digest") == receipt
                and (grant is None or row.get("grant") == grant)
                and row.get("use") == "conditional"
            ):
                return row
        raise PermissionError("evidence unavailable, disputed or changed")

    def inventory(self, limit=50):
        """Owner review only. Do not re-export granted records or expose private locators."""
        if not self.path.exists():
            return []
        with self.transaction() as db:
            return [
                dict(row)
                for row in db.execute(
                    """SELECT v.topic, v.lineage, v.rev AS revision, v.digest,
                          json_extract(v.body,'$.direction') AS direction,
                          json_extract(v.body,'$.conditions') AS conditions
                     FROM heads h JOIN versions v USING(scope,topic,lineage,rev)
                    WHERE h.scope=? ORDER BY recorded DESC LIMIT ?""",
                    (self.scope, max(1, min(limit, 500))),
                )
            ]

    def stats(self):
        """Outcomes are evaluated once per frozen decision, never per loading event."""
        from .method_comparisons import effective_outcomes

        with self.transaction() as db:
            counts = dict(
                db.execute(
                    "SELECT kind,count(*) FROM events WHERE scope=? GROUP BY kind",
                    (self.scope,),
                )
            )
            results = db.execute(
                f"""WITH effective AS ({effective_outcomes(db)})
                SELECT count(*),sum(passed=1),sum(passed=0),count(brier),avg(brier)
                FROM effective""",
                {"scope": self.scope},
            ).fetchone()
            observed = dict(
                db.execute(
                    """SELECT json_extract(body,'$.stage'),count(*) FROM events
                WHERE scope=? AND kind='use' GROUP BY 1""",
                    (self.scope,),
                )
            )
            queued = dict(
                db.execute(
                    """SELECT status,count(*) FROM jobs WHERE scope=? AND status!='projecting'
                GROUP BY status""",
                    (self.scope,),
                )
            )
        n, passed, failed, calibrated, brier = results
        return dict(
            decisions=counts.get("decision", 0),
            outcomes=n,
            passed=passed or 0,
            failed=failed or 0,
            unknown=counts.get("decision", 0) - (passed or 0) - (failed or 0),
            settled_forecasts=calibrated,
            brier=brier,
            method_events=observed,
            reviews=queued,
        )

    def topics(self, limit=10):
        """Short index of project-local and explicitly granted topics only."""
        with self.transaction() as db:
            items = []
            for row, item in self._visible(db):
                top = dict(topic=row["topic"], conditions=item["conditions"])
                if top not in items:
                    items.append(top)
                if len(items) >= limit:
                    break
        from .autonomous_learning import current

        methods = current(self.state)
        if methods["records"] or methods.get("comparisons"):
            top = dict(topic=methods["topic"], conditions=methods["conditions"])
            if top not in items:
                items.insert(0, top)
        return items[: max(0, min(limit, 10))]


def link_method(state, book, *, decision_id, family, revision, artifact_id, version):
    """Require a method read and an explicit citation in a frozen output, never infer success."""
    from .research_assets import ledger_reader

    if state.hook_state.get("_loaded_method_revisions", {}).get(required(family)) != required(
        revision
    ):
        raise ValueError("load the method revision in this run first")
    store = state._worktree_store()
    head = store.head(required(artifact_id), include_saves=False) if store else None
    output = f"{artifact_id}@{version}"
    raw = ledger_reader(state, artifact_id, version)(output)
    if not head or head.version != version or sha256(raw).hexdigest() != head.sha256:
        raise ValueError("output has changed")
    with book.transaction() as db:
        original = book._decision(db, required(decision_id))
    citation = dict(decision=digest(original), family=family, revision=revision)
    refs = head.metadata.get("method_citations")
    if not isinstance(refs, list) or citation not in refs:
        raise ValueError("frozen method citation required")
    book.use(decision_id, family=family, revision=revision, stage="loaded")
    added = book.use(
        decision_id,
        family=family,
        revision=revision,
        stage="applied",
        action="frozen_citation",
        output=output + "#" + head.sha256,
    )
    return {
        "status": "success",
        "recorded": added,
        "verification": "pending_independent_check",
    }
