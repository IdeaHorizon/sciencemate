"""Explicit owner operations for personal CLI workspaces. No model tools or platform ACL bypass."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
from pathlib import Path

from .paths import home, projects_root
from .project_bootstrap import project_worktree_path, session_worktree_path
from .research_learning import Notebook, digest, encode
from .state import State


def workspace(project_id, session=None):
    """Open an existing local workspace. Never synthesize a project, session or binding."""
    if any(
        not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
        for value in (project_id, session)
        if value is not None
    ):
        raise ValueError("invalid project or session")
    if (
        os.getenv("HARNESS_FRAMEWORK_PROJECTS_HOME") is not None
        or (home() / ".platform-tenant-identity.json").exists()
    ):
        raise PermissionError("use the authenticated server for managed workspaces")
    root = (
        session_worktree_path(project_id, session) if session else project_worktree_path(project_id)
    )
    if (
        not root
        or not root.is_dir()
        or root.resolve() != root.absolute()
        or not (root / ".git").exists()
        or (root / ".research/workspace.json").exists()
    ):
        raise PermissionError("existing personal CLI workspace required")
    project = projects_root() / project_id
    return State(
        run_id="owner",
        node_type="_orchestrator",
        root=project,
        project_id=project_id,
        session_id=session,
        project_root=project,
        project_worktree=root,
        workspace_records_dir=root,
    )


def material(book, topic, lineage):
    with book.transaction() as db:
        row = db.execute(
            """SELECT v.rev, v.digest, v.body FROM versions v JOIN heads
                          USING(scope,topic,lineage,rev) WHERE scope=? AND topic=? AND lineage=?""",
            (book.scope, topic, lineage),
        ).fetchone()
        if not row:
            raise KeyError("no such finding in this workspace")
        body = json.loads(row["body"])
        if digest(body) != row["digest"]:
            raise ValueError("damaged version")
        return {"revision": row["rev"], "digest": row["digest"], "body": body}


def decision_snapshot(book, key):
    with book.transaction() as db:
        body = book._decision(db, key)
    return {"id": key, "digest": digest(body), "body": body}


def attest(state, book, args):
    from .research_assets import ledger_reader

    claim = decision_snapshot(book, args.decision)
    if claim["digest"] != args.digest:
        raise ValueError("decision changed")
    read = ledger_reader(state, args.artifact, args.version)
    ref = f"{args.artifact}@{args.version}"
    content = read(ref)
    if hashlib.sha256(content).hexdigest() != args.sha256:
        raise ValueError("unexpected output bytes")
    values = {"yes": True, "no": False, "unknown": None}
    # Manual check, reported separately from an automated scientific oracle.
    return book.settle(
        args.decision,
        checker="manual:" + getpass.getuser(),
        output=ref + "#" + args.sha256,
        passed=values[args.passed],
        observed=values[args.observed],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("--session")
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("overview")
    commands.add_parser("inventory")
    commands.add_parser("explore").add_argument("query", nargs="?", default="")
    commands.add_parser("inspect").add_argument("id")
    for name in ("grant-object", "revoke-object"):
        part = commands.add_parser(name)
        part.add_argument("id")
        part.add_argument("--target", required=True)
        part.add_argument("--target-session")
        part.add_argument("--digest", required=True)
        if name == "grant-object":
            part.add_argument("--expires", type=float, help="UTC Unix timestamp")
    commands.add_parser("bind-method").add_argument("input", type=Path)
    commands.add_parser("method-status").add_argument("--slot")
    revoke = commands.add_parser("revoke-method")
    revoke.add_argument("--receipt")
    revoke.add_argument("--slot")
    commands.add_parser("open")
    part = commands.add_parser("settle")
    part.add_argument("decision")
    for key in ("digest", "artifact", "sha256"):
        part.add_argument("--" + key, required=True)
    part.add_argument("--version", type=int, required=True)
    part.add_argument("--passed", choices=("yes", "no", "unknown"), required=True)
    part.add_argument("--observed", choices=("yes", "no", "unknown"), default="unknown")
    for name in ("save", "preview", "grant", "revoke"):
        part = commands.add_parser(name)
        part.add_argument("topic")
        part.add_argument("lineage")
        if name == "save":
            part.add_argument("input", type=Path, help="reviewed and redacted JSON record")
            part.add_argument("--expected", type=int, required=True)
        elif name in ("grant", "revoke"):
            part.add_argument("--target", required=True)
            part.add_argument("--target-session")
            part.add_argument("--digest", required=True)
            if name == "grant":
                part.add_argument("--expires", type=float, help="UTC Unix timestamp")
                part.add_argument("--purpose", choices=("research", "review"), default="research")
    args = parser.parse_args(argv)
    state = workspace(args.project, args.session)
    if args.operation in ("explore", "inspect", "grant-object", "revoke-object"):
        from .science_graph import Graph
        from .science_inference import brief

        source = Graph(state, read_only=args.operation in ("explore", "inspect"))
        if args.operation == "explore":
            result = [brief(n) for n in source.search(args.query, limit=30)]
        elif args.operation == "inspect":
            result = source.inspect(args.id)
        else:
            target_graph = Graph(workspace(args.target, args.target_session))
            actor = getpass.getuser()
            token = source.grant(
                target_graph,
                args.id,
                actor=actor,
                expected_digest=args.digest,
                authorize=lambda user, src, dst: (
                    (user, src["owner"], src["id"], src["digest"], dst["owner"])
                    == (actor, source.owner, args.id, args.digest, target_graph.owner)
                ),
                expires=getattr(args, "expires", None),
                revoke=args.operation == "revoke-object",
            )
            result = dict(
                operation=args.operation,
                grant=token,
                id=args.id,
                target=args.target,
                digest=args.digest,
            )
        print(encode(result))
        return
    book = Notebook(state, read_only=args.operation in ("overview", "preview", "open", "inventory"))
    if args.operation in ("bind-method", "method-status", "revoke-method"):
        from .autonomous_learning import _bound, revoke, select_slot
        from .checked_experiment import Study

        if args.operation != "bind-method":
            protocol = select_slot(state, args.slot)
        if args.operation == "bind-method":
            spec = json.loads(args.input.read_text(encoding="utf-8"))
            if not isinstance(spec, dict):
                raise ValueError("expected a method protocol")
            result = {"protocol": Study(**spec).enroll(state)}
        elif args.operation == "revoke-method":
            revoke(state, receipt=args.receipt)
            result = {"revoked": args.receipt or "binding", "slot": args.slot, "protocol": protocol}
        else:
            with book.transaction() as db:
                binding, spec = _bound(book, db)
                checks = [
                    dict(row)
                    for row in db.execute(
                        """SELECT c.id AS receipt,c.verdict,c.retired,j.status AS review
                       FROM method_checks c
                       LEFT JOIN jobs j ON c.scope=j.scope AND c.job=j.id
                       WHERE c.scope=? AND c.actor=? ORDER BY c.stamp DESC LIMIT 20""",
                        (book.scope, binding["actor"]),
                    )
                ]
            result = {
                "protocol": binding["protocol"],
                "slot": args.slot,
                "nodes": spec["nodes"],
                "checks": checks,
            }
    elif args.operation == "inventory":
        result = book.inventory()
    elif args.operation == "overview":
        result = book.stats() if book.path.exists() else {"decisions": 0, "outcomes": 0}
    elif args.operation == "open":
        result = [decision_snapshot(book, d["id"]) for d in book.unresolved(100)]
    elif args.operation == "settle":
        result = attest(state, book, args)
    elif args.operation == "save":
        payload = json.loads(args.input.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or set(payload) != {
            "finding",
            "conditions",
            "direction",
            "source",
            "kind",
        }:
            raise ValueError("expected finding, conditions, direction, source and kind")
        result = book.revise(args.topic, args.lineage, expected=args.expected, **payload)
    elif args.operation == "preview":
        result = material(book, args.topic, args.lineage)
    else:
        # This command is executed by the owner of this local data root. No source is
        # selected by a remote request, an LLM message, or a project file.
        actor = getpass.getuser()
        target = Notebook(workspace(args.target, args.target_session))
        book.share(
            target,
            args.topic,
            args.lineage,
            actor=actor,
            expected_digest=args.digest,
            authorize=lambda user, src, dst: (user, src, dst) == (actor, book.scope, target.scope),
            revoke=args.operation == "revoke",
            expires=getattr(args, "expires", None),
            purpose=getattr(args, "purpose", "research"),
        )
        result = {"operation": args.operation, "target": args.target, "digest": args.digest}
    print(encode(result))


if __name__ == "__main__":
    main()
