"""Read-only KB inventory. No legacy record is silently promoted or rewritten.

Example: python -m core.knowledge_health --project-id my_project
Use --rebuild-indexes explicitly to repair derived indexes, leaving KB heads alone.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def inspect_scope(directory: Path, *, cache: Path | None = None) -> dict:
    from core.knowledge_retrieval import is_current
    rows, errors, entities = {}, [], {}
    for entity in ("claims", "concepts", "experiments", "chunks"):
        path = directory / f"kb_{entity}.jsonl"
        data = []
        if path.exists():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict) or not record.get("id"):
                        raise ValueError("not an identified record")
                    data.append(record)
                except (ValueError, TypeError):
                    errors.append({"file": path.name, "line": number})
        rows[entity] = data
        entities[entity] = {"records": len(data), "active": sum(is_current(r) for r in data),
            "duplicate_ids": len(data) - len({r["id"] for r in data}),
            "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None}
    legacy = [r for r in rows["claims"] if r.get("scope") == "org" and not r.get("org_kind") and is_current(r)]
    index_dir = cache or directory / "kb_embeddings"
    index_health = {}
    for entity in ("claims", "concepts"):
        try:
            import numpy as np
            ids = json.loads((index_dir / f"{entity}.ids.json").read_text())
            vectors = np.load(index_dir / f"{entity}.vectors.npy", allow_pickle=False)
            valid = (isinstance(ids, list) and vectors.ndim == 2 and len(ids) == len(vectors)
                     and len(ids) == len(set(ids)) and bool(np.isfinite(vectors).all()))
            expected = {r["id"] for r in rows[entity]}
            index_health[entity] = {"readable": valid, "indexed": len(ids),
                "missing": len(expected - set(ids)), "orphan": len(set(ids) - expected)}
        except (OSError, ValueError, TypeError):
            index_health[entity] = {"readable": False, "indexed": 0, "missing": len(rows[entity])}
    return {"directory": str(directory), "entities": entities, "corrupt_lines": errors,
        "legacy_org_pending_review": len(legacy),
        "claims_with_unknown_conditions": sum(not r.get("scope_dimensions") for r in rows["claims"]),
        "claims_without_pinned_evidence": sum(bool(r.get("sources")) and not r.get("evidence_links") for r in rows["claims"]),
        "indexes": index_health, "policy": "Legacy IDs and trust judgments are preserved; missing conditions stay unknown."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id")
    parser.add_argument("--workspace", type=Path,
                        help="Explicit managed workspace for --project-id. No active-branch fallback.")
    parser.add_argument("--rebuild-indexes", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    from core.paths import org_root, project_dir
    from core.embeddings import get_default_embedding_client
    scopes = [("org", None, org_root())]
    if args.workspace:
        from core.kb_vector_index import ProjectIndex
        descriptor = args.workspace / ".research/workspace.json"
        if not args.project_id or not descriptor.is_file():
            parser.error("--workspace requires --project-id and a managed workspace descriptor")
        if json.loads(descriptor.read_text()).get("project_id") != args.project_id:
            parser.error("Workspace does not match project")
        root = args.workspace / ".research/knowledge"
        scopes.append(("project", ProjectIndex(args.project_id, root), root))
    elif args.project_id:
        scopes.append(("project", args.project_id, project_dir(args.project_id)))
    if args.rebuild_indexes:
        from core.kb_vector_index import rebuild_scope
        for scope, project, _ in scopes:
            rebuild_scope(scope, project, client=get_default_embedding_client())
    result = {}
    for scope, project, directory in scopes:
        cache = None
        if scope == "project" and args.workspace:
            cache = project_dir(args.project_id) / "kb_embeddings/workspaces" / project.cache_key
        result[scope] = inspect_scope(directory, cache=cache)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
