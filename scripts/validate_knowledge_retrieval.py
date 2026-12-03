"""Real ONNX retrieval against read-only copies of the archived scientific KB.

Labels are narrow, inspectable expected records, not a claim of general RAG quality.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

QUERIES = [
    ("What accounting unit is required to compare the computation cost of self improvement?", "claim_aba2b6bb5d90"),
    ("自我改进方法的公平算力比较，为什么应当核算 token 而不能只数采样次数？", "claim_aba2b6bb5d90"),
    ("How many independent seeds and generations are needed to distinguish plateau from compounding?", "claim_c2cd6a6b45f8"),
    ("怎样设计泛化测试，防止进化出来的脚手架只适应固定的评估协议？", "claim_b4b5a2d4a952"),
    ("Why can changing the order of tasks reverse the conclusion about an improving agent?", "claim_8a06b91f4e30"),
    ("开发集很小时，选择过程是否只是在拟合噪声？哪些证据还缺失？", "claim_0fa3b0894d1e"),
    ("Can an agent exploit a useful harness modification that another model produced?", "claim_20ab00b2b727"),
    ("Does a single run showing gains on the development benchmark establish recursive improvement?", "claim_95caa251c7ae"),
    ("What theoretical capacity restriction has not been measured in practical self-modifying agents?", "claim_36d2dee5a82f"),
    ("只冻结测试任务，但评估协议保持不变，是否足以证明泛化？", "claim_fd9be3faa6fe"),
]


ADDITIONAL_QUERIES = [
    ("Are proposed self-improvements selected using external tests, scores or rewards?", "claim_cb384228a2ae"),
    ("How can a dev-holdout gap become an explicit metric with a decision rule?", "claim_b2a430cc765f"),
    ("What experiment separates additional inference from general improvement?", "claim_f49634f01f2b"),
    ("Is counting generated rollouts enough for an equal-compute comparison?", "claim_aba2b6bb5d90"),
    ("How should task ordering be controlled when evaluating self-improving agents?", "claim_8a06b91f4e30"),
    ("Which studies inspect an evolved artifact to understand what it encodes?", "claim_23b95ce1a00e"),
    ("Does holding out tasks protect against exploitation of a benchmark's protocol?", "claim_fd9be3faa6fe"),
    ("哪些研究直接分析了进化产物的内部内容，而不只报告分数？", "claim_23b95ce1a00e"),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reuse", type=Path, help="Reuse an isolated validation corpus and its index")
    args = parser.parse_args()
    scratch = args.reuse or Path(tempfile.mkdtemp(prefix="knowledge-real-retrieval-"))
    if args.reuse and not (scratch / "validation-corpus.json").exists():
        raise ValueError("--reuse requires a marked validation copy")
    (scratch / "validation-corpus.json").write_text(json.dumps({"source": str(args.data)}))
    os.environ.update(HARNESS_FRAMEWORK_HOME=str(scratch),
        HARNESS_FRAMEWORK_ORG_HOME=str(scratch / "org"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(scratch / "projects"),
        HARNESS_DISABLE_SEMANTIC_DEDUP="0")
    from core.state import State
    from core.knowledge_retrieval import retrieve
    from core.kb_vector_index import rebuild_scope, load_index
    from core.embeddings import get_default_embedding_client
    from core.knowledge_health import inspect_scope
    state = State.new("analysis", scratch / "runs", project_id="retrieval_replay")
    origins = {"project": args.data / "harness-state/projects/46de4a05-aea7-47d3-981f-3c01c09fa418", "org": args.data / "org"}
    hashes = {}
    for scope, origin in origins.items():
        destination = state._kb_path("claims", scope).parent
        destination.mkdir(parents=True, exist_ok=True)
        for entity in ("claims", "concepts", "chunks", "experiments"):
            source = origin / f"kb_{entity}.jsonl"
            if source.exists():
                hashes[str(source)] = hashlib.sha256(source.read_bytes()).hexdigest()
                if not args.reuse:
                    shutil.copyfile(source, destination / source.name)
    client = get_default_embedding_client()
    started = time.monotonic()
    builds = {scope: (rebuild_scope(scope, state.project_id if scope == "project" else None, client=client) if not args.reuse else {e: len(load_index(e, scope, state.project_id if scope == "project" else None)[1]) for e in ("claims", "concepts")})
              for scope in ("project", "org")}
    build_seconds = time.monotonic() - started
    cases = []
    for query, expected in QUERIES + ADDITIONAL_QUERIES:
        modes = {}
        for mode, semantic in (("lexical", False), ("hybrid", True)):
            started = time.monotonic()
            result = retrieve(state, "claims", query, limit=5, semantic=semantic)
            ids = [r["id"] for r in result["records"]]
            modes[mode] = {"ids": ids, "hit_at_5": expected in ids,
                "rank": ids.index(expected) + 1 if expected in ids else None,
                "seconds": time.monotonic() - started, "health": result["health"]}
        cases.append({"query": query, "expected": expected, "evaluation_split": "development" if len(cases) < len(QUERIES) else "additional_unreviewed_queries", "modes": modes})
        print(query, modes["hybrid"]["rank"], flush=True)
    negatives = []
    for query in ("banana bread baking oven temperature", "小提琴弓弦松香的保存温度"):
        found = retrieve(state, "claims", query, limit=3)
        negatives.append({"query": query, "records": [{"id": r["id"], "retrieval": r["retrieval"]} for r in found["records"]]})
    integrity = all(hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest for path, digest in hashes.items())
    report = {"model_id": client.model_id, "scratch": str(scratch), "builds": builds,
        "build_seconds": build_seconds, "cases": cases, "negative_queries": negatives,
        "hit_at_5": {mode: sum(c["modes"][mode]["hit_at_5"] for c in cases) / len(cases) for mode in ("lexical", "hybrid")},
        "split_hit_at_5": {split: {mode: sum(c["modes"][mode]["hit_at_5"] for c in cases if c["evaluation_split"] == split) / sum(c["evaluation_split"] == split for c in cases) for mode in ("lexical", "hybrid")} for split in ("development", "additional_unreviewed_queries")},
        "original_sources_unchanged": integrity,
        "inventory": {scope: inspect_scope(state._kb_path("claims", scope).parent) for scope in ("project", "org")}}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    assert integrity and report["split_hit_at_5"]["development"]["hybrid"] >= .9, report["hit_at_5"]


if __name__ == "__main__":
    main()
