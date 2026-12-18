"""Owner-only PMEL skill pilot for existing personal CLI projects. See SKILL_ADMIN.md."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

from core import skill_governance as methods
from core import skill_management
from core.bootstrap import bootstrap
from core.learning_admin import workspace
from core.skill_library import _read, _write
from shared.lib.filelock import exclusive
from shared.tools.library import proposals

CHECKER = "pmel-pairs-v1"


def owner(project):
    state = workspace(project)
    git = state.project_worktree / ".git"
    inbox = proposals._kb_proposals_path(state)
    if git.is_symlink() or not (git / "HEAD").is_file() or inbox.is_symlink():
        raise PermissionError("existing personal Git workspace and local inbox required")
    state.actor_id = getpass.getuser()
    return state


def exact(skill, study):
    # The interpreter consumes a JSON line. Never attest arbitrary surrounding prose,
    # descriptions, dependencies, metadata or overrides with an unchanged JSON line.
    canonical = methods._normalize(study.recipe())
    if skill != canonical:
        raise ValueError("not the complete approved PMEL template")
    return canonical


def draft(state, study, *, exported=None):
    template = study.recipe()
    candidate = methods._normalize(template)
    revision = methods._revision(candidate)
    role = "recipient" if exported else "source"
    if exported and (
        exported["skill"] != template
        or exported["digest"] != methods.digest(template)
        or exported["source_revision"] != revision
        or not exported["requires_revalidation"]
    ):
        raise ValueError("transfer integrity failure")
    root = methods._root(state)
    path = root / (CHECKER + ".json")
    with exclusive(root / ".pmel.lock"):
        if path.exists():
            raise ValueError("pilot already exists in this project, use show")
        proposal = asyncio.run(
            proposals._propose(
                state,
                "skill_candidate",
                "skill",
                template["name"],
                "draft",
                "Review exact paired PMEL temperature method for independent local checks",
                extra={"skill": template},
            )
        )
        if proposal.get("action") != "draft" or proposal.get("revision") != revision:
            raise ValueError(proposal.get("error", "existing candidate or version"))
        # An owner-generated record fixes the suite. No project-supplied role or cases.
        binding = {"role": role, "revision": revision, "proposal_id": proposal["proposal_id"]}
        _write(path, binding)
    return binding


def checked_copy(folder, destination, study):
    paths = {}
    for station, expected in study.HASHES.items():
        source = folder / f"{station}-hourly.nc"
        if source.is_symlink() or not source.is_file() or source.stat().st_size > 128 * 1024**2:
            raise ValueError(f"invalid input for {station}")
        target = destination / source.name
        with source.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        with target.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != expected:
                raise ValueError(f"input hash mismatch for {station}")
        paths[station] = target
    return paths


def verify(state, study, binding, folder):
    study.check_windows()
    with tempfile.TemporaryDirectory() as temp:
        paths = checked_copy(folder, Path(temp), study)
        cases = [
            {
                "kind": kind,
                "input": spec,
                "project_family": "station-" + spec[0],
                "batch": spec[1],
                "expected": study.oracle(paths, spec),
            }
            for kind, *spec in study.SUITES[binding["role"]]
        ]

        def checker(case, skill):
            exact(skill, study)
            return study.measure(paths, case["input"], skill["body_markdown"])

        report = methods.verify_candidate(
            state,
            binding["revision"],
            cases=cases,
            check=checker,
            checker_id=CHECKER + "/" + binding["role"],
        )
    if not report["passed"]:
        raise ValueError("independent checks failed")
    return {**report, "inputs": study.HASHES}


def run(args):
    from . import skill_study as study

    state = owner(args.project)
    bootstrap()
    op = args.operation
    if op == "draft":
        return draft(state, study)
    path = methods._root(state) / (CHECKER + ".json")
    if path.is_symlink():
        raise PermissionError("redirected pilot record")
    binding = _read(path, None)
    if not binding or binding.get("role") not in ("source", "recipient"):
        raise ValueError("no pilot in this project")
    revision = binding["revision"]
    row, _, _ = proposals._find_proposal(state, binding["proposal_id"])
    if (
        not row
        or row.get("proposal_type") != "skill_candidate"
        or row.get("revision") != revision
        or methods._revision(exact(row["extra"]["skill"], study)) != revision
    ):
        raise ValueError("proposal or revision changed")
    if op == "show":
        info = skill_management._describe(state, row, methods._heads(state))
        return {
            **binding,
            "status": info["status"],
            "proof": info["proof"],
            "export_digest": methods.digest(study.recipe()),
            "template": study.recipe(),
        }
    if args.revision != revision:
        raise ValueError("revision mismatch")
    if op == "accept":
        return skill_management.process(
            state,
            {
                "action": "accept",
                "proposal_id": binding["proposal_id"],
                "revision": revision,
                "reason": args.reason,
            },
        )
    manifest = methods._manifest(state, revision)
    exact(manifest["skill"], study)
    if row["status"] != "accepted" or manifest["proposal_id"] != row["id"]:
        raise ValueError("a saved pilot draft is required")
    if op == "verify":
        return verify(state, study, binding, args.inputs)
    if op == "withdraw":
        return skill_management.process(
            state,
            {
                "action": "withdraw",
                "revision": revision,
                "reason": args.reason,
            },
        )
    info = skill_management._describe(state, row, methods._heads(state))
    if not info["proof"] or info["proof"]["checker"] != CHECKER + "/" + binding["role"]:
        raise ValueError("independent local verification required")
    if op == "activate":
        # This pilot only introduces a new family. Never replace an installed revision.
        return skill_management.process(
            state,
            {
                "action": "activate",
                "revision": revision,
                "expected_head": None,
            },
        )
    target = owner(args.target)
    if binding["role"] != "source" or state.project_root.samefile(target.project_root):
        raise ValueError("transfer requires a distinct recipient and an original source")
    exported = methods.export_method(
        state,
        revision,
        actor_id=state.actor_id,
        redacted=study.recipe(),
        expected_digest=args.digest,
    )
    return draft(target, study, exported=exported)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    commands = parser.add_subparsers(dest="operation", required=True)
    for action in ("draft", "show", "accept", "verify", "activate", "transfer", "withdraw"):
        cmd = commands.add_parser(action)
        if action not in ("draft", "show"):
            cmd.add_argument("revision")
        if action in ("accept", "withdraw"):
            cmd.add_argument("--reason", required=True)
        elif action == "verify":
            cmd.add_argument("--inputs", type=Path, required=True)
        elif action == "transfer":
            cmd.add_argument("--target", required=True)
            cmd.add_argument("--digest", required=True)
    args = parser.parse_args(argv)
    if hasattr(args, "reason") and not args.reason.strip():
        parser.error("a nonempty reason is required")
    print(json.dumps(run(args), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, ImportError) as exc:
        sys.exit(f"PMEL pilot: {exc}")
