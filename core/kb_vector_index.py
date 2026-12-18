"""KB vector index —— .npy + manifest + ids.json 三件套。

物理布局：
  ~/.harness-framework/{org,projects/<id>}/kb_embeddings/
    ├── manifest.json     # {model_id, template_version, dim, entities: {claims: {count, built_at}}}
    ├── claims.vectors.npy     # (N, dim) float32 L2-normalized
    ├── claims.ids.json        # [id1, id2, ...] 行对齐
    ├── concepts.vectors.npy
    └── concepts.ids.json

不进 jsonl：KB record 零侵入。.npy 是 derived state，rebuild_all 永远 reproducible
（jsonl 是 source of truth）。

启动时调 `should_rebuild(scope_root)` 比 manifest signature vs 当前 code signature；
不匹配 → rebuild_all。

并发：shared.lib.filelock 文件锁（跟 KB jsonl 一致）。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from functools import lru_cache
from typing import Iterable

import numpy as np

from core.embeddings import EmbeddingClient, get_default_embedding_client
from core.kb_embedding_text import template_signature
from core.paths import org_root as _paths_org_root, project_dir as _paths_project_dir
from shared.lib import filelock

log = logging.getLogger("kb_vector_index")


SUPPORTED_ENTITIES = ("claims", "concepts")


# ── 路径 helper ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ProjectIndex:
    """Explicit source identity for managed workspaces. Never use a global active branch."""

    project_id: str
    knowledge_root: Path

    @property
    def cache_key(self) -> str:
        return hashlib.sha256(os.fsencode(self.knowledge_root.resolve())).hexdigest()


def project_index(state) -> ProjectIndex | str | None:
    project_id = getattr(state, "project_id", None)
    if not project_id:
        return None
    worktree = getattr(state, "project_worktree", None)
    if worktree and (Path(worktree) / ".research/workspace.json").is_file():
        return ProjectIndex(project_id, Path(worktree) / ".research/knowledge")
    return project_id


def _source_root(scope: str, project_id: ProjectIndex | str | None) -> Path:
    if scope == "org":
        return _paths_org_root()
    if isinstance(project_id, ProjectIndex):
        return project_id.knowledge_root
    base = _paths_project_dir(project_id)
    if base is None:
        raise ValueError(f"project_id={project_id!r} invalid")
    return base


def _scope_embeddings_dir(scope: str, project_id: ProjectIndex | str | None = None) -> Path:
    """`<scope_root>/kb_embeddings/` —— org 或某 project。"""
    if scope == "org":
        base = _paths_org_root()
    elif scope == "project":
        if not project_id:
            raise ValueError("project scope 要 project_id")
        project = project_id.project_id if isinstance(project_id, ProjectIndex) else project_id
        base = _paths_project_dir(project)
        if base is None:
            raise ValueError(f"project_id={project_id!r} 路径无效")
    else:
        raise ValueError(f"scope must be 'org' or 'project', got {scope!r}")
    d = base / "kb_embeddings"
    if scope == "project" and isinstance(project_id, ProjectIndex):
        # Keep replaceable caches out of checkpointed .research/knowledge.
        d = d / "workspaces" / project_id.cache_key
    d.mkdir(parents=True, exist_ok=True)
    return d


def _manifest_path(scope: str, project_id: ProjectIndex | str | None = None) -> Path:
    return _scope_embeddings_dir(scope, project_id) / "manifest.json"


def _vectors_path(entity: str, scope: str, project_id: ProjectIndex | str | None = None) -> Path:
    return _scope_embeddings_dir(scope, project_id) / f"{entity}.vectors.npy"


def _ids_path(entity: str, scope: str, project_id: ProjectIndex | str | None = None) -> Path:
    return _scope_embeddings_dir(scope, project_id) / f"{entity}.ids.json"


# ── File lock（跟 state.py 一致）──────────────────────────────────────────

@contextlib.contextmanager
def _file_lock(path: Path):
    # Both entities and their manifest form one index generation.
    with filelock.exclusive(path.parent / ".index.lock"):
        yield


# ── Manifest read / write ──────────────────────────────────────────────────

def read_manifest(scope: str, project_id: ProjectIndex | str | None = None) -> dict | None:
    p = _manifest_path(scope, project_id)
    if not p.exists():
        return None
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (json.JSONDecodeError, OSError) as e:
        log.warning("manifest %s read failed: %s", p, e)
        return None


def write_manifest(manifest: dict, scope: str,
                    project_id: ProjectIndex | str | None = None) -> None:
    p = _manifest_path(scope, project_id)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    tmp.replace(p)


def expected_signature(client: EmbeddingClient | None = None) -> str:
    """当前 code 的 signature。manifest 不匹配 → rebuild_all。

    格式：<model_id>+<template_signature>
    """
    c = client or get_default_embedding_client()
    return f"{c.model_id}+{template_signature()}"


def should_rebuild(scope: str, project_id: ProjectIndex | str | None = None,
                    client: EmbeddingClient | None = None, *, check_source: bool = True) -> bool:
    with _file_lock(_vectors_path("claims", scope, project_id)):
        return _should_rebuild_unlocked(scope, project_id, client, check_source=check_source)


def _should_rebuild_unlocked(scope, project_id=None, client=None, *, check_source=True):
    """启动时调：manifest 缺失或 signature 不匹配。

    True → 调 rebuild_all_for_scope。
    """
    m = read_manifest(scope, project_id)
    if m is None:
        return True
    sig = m.get("signature")
    if sig != expected_signature(client):
        return True
    if check_source and m.get("source_fingerprints") != _source_fingerprints(scope, project_id):
        return True
    for entity in SUPPORTED_ENTITIES:
        try:
            expected = (m.get("index_integrity") or {}).get(entity)
            if not expected or expected != _index_fingerprint(entity, scope, project_id):
                return True
            vectors, ids = _load_index_unlocked(entity, scope, project_id)
            if len(ids) != m.get("entities", {}).get(entity, {}).get("count"):
                return True
            if check_source and set(ids) != set((m.get("record_fingerprints") or {}).get(entity, {})):
                return True
            if vectors.ndim != 2 or vectors.shape[1] != m.get("dim"):
                return True
        except (OSError, ValueError, TypeError, KeyError):
            return True
    return False


def _source_fingerprints(scope, project_id=None):
    base = _source_root(scope, project_id)
    result = {}
    for entity in SUPPORTED_ENTITIES:
        path = base / f"kb_{entity}.jsonl"
        result[entity] = _embedding_source_digest(str(path), entity, _file_digest(path)) if path.exists() else None
    if scope == "project":
        for entity in SUPPORTED_ENTITIES:
            dependency = _paths_org_root() / f"kb_{entity}.jsonl"
            result[f"org_{entity}"] = (_embedding_source_digest(str(dependency), entity, _file_digest(dependency))
                                       if dependency.exists() else None)
    return result


@lru_cache(maxsize=128)
def _embedding_source_digest(path, entity, generation):
    # Usage counters, provenance annotations and revision timestamps are not
    # embedding inputs. Updating them must not re-embed the entire library.
    fields = ("id", "canonical_name", "concept_type", "aliases", "description") if entity == "concepts" else (
        "id", "claim_type", "claim_text", "concept_ids", "scope_dimensions", "predicted_outcome",
        "falsification_criteria_structured", "falsification_criteria_text", "source_claim_ids", "sources",
        "dont_repeat_reason", "reason")
    records = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    projection = [{k: record[k] for k in fields if k in record} for record in records]
    return hashlib.sha256(json.dumps(projection, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _file_digest(path):
    stat = path.stat()
    return _digest_at_stat(str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@lru_cache(maxsize=256)
def _digest_at_stat(path, device, inode, size, modified, changed):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _index_fingerprint(entity, scope, project_id=None):
    return {"vectors": _file_digest(_vectors_path(entity, scope, project_id)),
            "ids": _file_digest(_ids_path(entity, scope, project_id))}


# ── Vectors + ids 读写 ────────────────────────────────────────────────────

def load_index(entity: str, scope: str,
                project_id: ProjectIndex | str | None = None) -> tuple[np.ndarray, list[str]]:
    with _file_lock(_vectors_path(entity, scope, project_id)):
        return _load_index_unlocked(entity, scope, project_id)


def _load_index_unlocked(entity: str, scope: str,
                         project_id: ProjectIndex | str | None = None) -> tuple[np.ndarray, list[str]]:
    """读 (vectors, ids)。空索引返 ((0, dim) ndarray, [])。

    dim 来自 manifest（若 vectors.npy 也存在则 prefer 它）。
    """
    if entity not in SUPPORTED_ENTITIES:
        raise ValueError(f"entity={entity!r} 不支持 ({SUPPORTED_ENTITIES})")
    v_path = _vectors_path(entity, scope, project_id)
    i_path = _ids_path(entity, scope, project_id)
    if not v_path.exists() or not i_path.exists():
        m = read_manifest(scope, project_id)
        dim = (m or {}).get("dim", 384)
        return np.zeros((0, dim), dtype=np.float32), []
    # 派生的东西坏了就当没有：.npy / ids 读不出或不是合法内容，和「长度不一致」走同一条路 ——
    # 返空，caller 决定 rebuild（RFC_WORKER_START_IS_NOT_A_GATE §3.5：派生索引自己会重建，
    # 不该让一份损坏的缓存把这一轮杀掉）。
    try:
        vectors = np.load(v_path)
        ids = json.loads(i_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("%s 向量索引读不出（%s: %s）—— 当空处理，触发 rebuild", entity, type(exc).__name__, exc)
        m = read_manifest(scope, project_id)
        dim = (m or {}).get("dim", 384)
        return np.zeros((0, dim), dtype=np.float32), []
    if not isinstance(ids, list) or any(not isinstance(k, str) for k in ids):
        log.warning("%s ids 不是列表 —— 当空处理，触发 rebuild", entity)
        m = read_manifest(scope, project_id)
        dim = (m or {}).get("dim", 384)
        return np.zeros((0, dim), dtype=np.float32), []
    if (vectors.ndim != 2 or len(set(ids)) != len(ids)
            or vectors.shape[0] != len(ids) or not np.isfinite(vectors).all()):
        log.warning(
            "%s vectors/ids 长度不一致 (%d vs %d) —— 触发 rebuild",
            entity, vectors.shape[0] if vectors.ndim else 0, len(ids),
        )
        # 返空让 caller 决定 rebuild
        m = read_manifest(scope, project_id)
        dim = (m or {}).get("dim", 384)
        return np.zeros((0, dim), dtype=np.float32), []
    return vectors, ids


def _save_index_unlocked(entity: str, vectors: np.ndarray, ids: list[str],
                           scope: str, project_id: ProjectIndex | str | None = None) -> None:
    """内部：原子写 vectors + ids，**不加锁**（caller 必须已持锁）。"""
    if entity not in SUPPORTED_ENTITIES:
        raise ValueError(f"entity={entity!r} 不支持")
    if vectors.shape[0] != len(ids):
        raise ValueError(
            f"vectors row {vectors.shape[0]} != len(ids) {len(ids)}"
        )
    v_path = _vectors_path(entity, scope, project_id)
    i_path = _ids_path(entity, scope, project_id)
    v_tmp = v_path.with_suffix(v_path.suffix + ".tmp")
    # 用文件 handle 写：避免 np.save 看到 str 路径自动加 .npy 后缀
    with open(v_tmp, "wb") as f:
        np.save(f, vectors.astype(np.float32, copy=False))
    v_tmp.replace(v_path)
    i_tmp = i_path.with_suffix(i_path.suffix + ".tmp")
    i_tmp.write_text(
        json.dumps(ids, ensure_ascii=False),
        encoding="utf-8",
    )
    i_tmp.replace(i_path)


def save_index(entity: str, vectors: np.ndarray, ids: list[str],
                scope: str, project_id: ProjectIndex | str | None = None) -> None:
    """原子写 vectors + ids（含锁）。无并发 caller 调这个。"""
    with _file_lock(_vectors_path(entity, scope, project_id)):
        _save_index_unlocked(entity, vectors, ids, scope, project_id)


def append_one(entity: str, kb_id: str, vector: np.ndarray,
                scope: str, project_id: ProjectIndex | str | None = None, *,
                embedding_text: str | None = None, expected_record: dict | None = None,
                expected_source: dict | None = None) -> None:
    """追加一个 entity 到索引。已存在 id → 替换那行。

    向量假定已 L2-normalized（caller 保证）。
    """
    if vector.ndim != 1:
        raise ValueError(f"vector should be 1D, got shape {vector.shape}")
    with _file_lock(_vectors_path(entity, scope, project_id)):
        if expected_source is not None and expected_source != _source_fingerprints(scope, project_id):
            return  # A newer source committed while this embedding was computed.
        if expected_record is not None:
            base = _source_root(scope, project_id)
            records = _read_source(base / f"kb_{entity}.jsonl")
            current = next((r for r in records if r.get("id") == kb_id), None)
            if current != expected_record:
                return
        vectors, ids = _load_index_unlocked(entity, scope, project_id)
        if kb_id in ids:
            idx = ids.index(kb_id)
            vectors[idx] = vector
        else:
            ids.append(kb_id)
            if vectors.shape[0] == 0:
                vectors = vector.reshape(1, -1).astype(np.float32)
            else:
                vectors = np.vstack([vectors, vector.reshape(1, -1)])
        _save_index_unlocked(entity, vectors, ids, scope, project_id)
        _refresh_manifest(entity, scope, project_id, len(ids), kb_id=kb_id, embedding_text=embedding_text)


def append_many(entity: str, items: list[tuple[str, np.ndarray]],
                 scope: str, project_id: ProjectIndex | str | None = None) -> None:
    """批量 append。比循环 append_one 高效（一次 load + 一次 save）。"""
    if not items:
        return
    with _file_lock(_vectors_path(entity, scope, project_id)):
        vectors, ids = _load_index_unlocked(entity, scope, project_id)
        id_to_idx = {kid: i for i, kid in enumerate(ids)}
        new_vecs: list[np.ndarray] = []
        new_ids: list[str] = []
        for kid, vec in items:
            if vec.ndim != 1:
                raise ValueError(f"vector for {kid} not 1D")
            if kid in id_to_idx:
                vectors[id_to_idx[kid]] = vec.astype(np.float32)
            else:
                new_vecs.append(vec.reshape(1, -1).astype(np.float32))
                new_ids.append(kid)
        if new_vecs:
            new_block = np.vstack(new_vecs)
            if vectors.shape[0] == 0:
                vectors = new_block
            else:
                vectors = np.vstack([vectors, new_block])
            ids = ids + new_ids
        _save_index_unlocked(entity, vectors, ids, scope, project_id)
        _refresh_manifest(entity, scope, project_id, len(ids))


def _read_source(path):
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    if any(not isinstance(r, dict) for r in records):
        raise ValueError(f"Invalid KB object: {path.name}")
    return records


def _expected_record_fingerprints(scope, project_id=None):
    from core.kb_embedding_text import claim_to_embed_text, concept_to_embed_text
    base = _source_root(scope, project_id)
    concepts = _read_source(base / "kb_concepts.jsonl")
    claims = _read_source(base / "kb_claims.jsonl")
    all_concepts = {r["id"]: r for r in _read_source(_paths_org_root() / "kb_concepts.jsonl") + concepts}
    all_claims = {r["id"]: r for r in _read_source(_paths_org_root() / "kb_claims.jsonl") + claims}
    return {"concepts": {r["id"]: hashlib.sha256(concept_to_embed_text(r).encode()).hexdigest() for r in concepts},
            "claims": {r["id"]: hashlib.sha256(claim_to_embed_text(r, concept_lookup=all_concepts.get,
                       claim_lookup=all_claims.get).encode()).hexdigest() for r in claims}}


def _refresh_manifest(entity, scope, project_id, count, *, kb_id=None, embedding_text=None):
    manifest = read_manifest(scope, project_id)
    if not manifest:
        return
    manifest.setdefault("entities", {}).setdefault(entity, {})["count"] = count
    manifest.setdefault("index_integrity", {})[entity] = _index_fingerprint(entity, scope, project_id)
    if kb_id is not None and embedding_text is not None:
        manifest.setdefault("record_fingerprints", {}).setdefault(entity, {})[kb_id] = hashlib.sha256(embedding_text.encode()).hexdigest()
    elif kb_id is not None:
        manifest.setdefault("record_fingerprints", {}).setdefault(entity, {}).pop(kb_id, None)
    else:
        manifest.setdefault("record_fingerprints", {})[entity] = {}
    base = _source_root(scope, project_id)
    before = _source_fingerprints(scope, project_id)
    complete = True
    for ent in SUPPORTED_ENTITIES:
        source = base / f"kb_{ent}.jsonl"
        records = [json.loads(line) for line in source.read_text().splitlines() if line.strip()] if source.exists() else []
        _, indexed = _load_index_unlocked(ent, scope, project_id)
        if {r.get("id") for r in records} != set(indexed):
            complete = False
    after = _source_fingerprints(scope, project_id)
    expected = _expected_record_fingerprints(scope, project_id)
    if complete and before == after and manifest.get("record_fingerprints") == expected:
        manifest["source_fingerprints"] = before
    else:
        manifest.pop("source_fingerprints", None)
    write_manifest(manifest, scope, project_id)


# ── Query ──────────────────────────────────────────────────────────────────

def query(
    entity: str,
    query_vector: np.ndarray,
    top_k: int,
    *,
    scope: str = "org",
    project_id: ProjectIndex | str | None = None,
    exclude_ids: Iterable[str] = (),
    min_cosine: float = 0.0,
) -> list[tuple[str, float]]:
    """查 top-K 相似 entity。返 [(kb_id, cosine), ...] 按 cosine 降。

    query_vector 必须已 L2-normalized。
    exclude_ids 过滤掉（写 dedup 时排自己）。
    min_cosine 阈值（小于不返）。
    """
    vectors, ids = load_index(entity, scope, project_id)
    if vectors.shape[0] == 0:
        return []
    if query_vector.ndim != 1 or query_vector.shape[0] != vectors.shape[1]:
        raise ValueError(
            f"query_vector shape {query_vector.shape} 不匹配 index dim {vectors.shape[1]}"
        )
    sims = vectors @ query_vector   # (N,) cosine (假定 normalized)
    exclude = set(exclude_ids)
    # mask
    out: list[tuple[str, float]] = []
    # 用 argpartition 取 top_k 比全 sort 快
    k = min(top_k * 2, sims.shape[0])     # 多取些以扣除 exclude
    if k <= 0:
        return []
    top_idx = np.argpartition(-sims, k - 1)[:k]
    top_idx = top_idx[np.argsort(-sims[top_idx])]
    for i in top_idx:
        kid = ids[int(i)]
        if kid in exclude:
            continue
        s = float(sims[int(i)])
        if s < min_cosine:
            continue
        out.append((kid, s))
        if len(out) >= top_k:
            break
    return out


def query_across_scopes(
    entity: str,
    query_vector: np.ndarray,
    top_k: int,
    *,
    project_id: ProjectIndex | str | None = None,
    exclude_ids: Iterable[str] = (),
    min_cosine: float = 0.0,
    scopes: tuple[str, ...] = ("project", "org"),
) -> list[tuple[str, float, str]]:
    """跨 org + project 查。返 [(kb_id, cosine, scope), ...]。

    用法：write_kb 时 dedup 想跨 scope 查（因为 jsonl list_kb 也跨 scope 取）。
    """
    out: list[tuple[str, float, str]] = []
    for sc in scopes:
        if sc == "project" and project_id is None:
            continue
        try:
            hits = query(
                entity, query_vector, top_k,
                scope=sc, project_id=project_id,
                exclude_ids=exclude_ids, min_cosine=min_cosine,
            )
        except Exception as e:
            log.warning("query %s scope=%s failed: %s", entity, sc, e)
            continue
        for kid, sim in hits:
            out.append((kid, sim, sc))
    out.sort(key=lambda x: -x[1])
    return out[:top_k]


# ── Rebuild ────────────────────────────────────────────────────────────────

def rebuild_scope(
    scope: str,
    project_id: ProjectIndex | str | None = None,
    *,
    client: EmbeddingClient | None = None,
) -> dict:
    with _file_lock(_vectors_path("claims", scope, project_id)):
        return _rebuild_scope_unlocked(scope, project_id, client=client)


def _rebuild_scope_unlocked(scope, project_id=None, *, client=None):
    """从 jsonl 全量重 embed。manifest 自动刷。

    返：stats dict {entities: {claims: count, concepts: count}}
    """
    from core.kb_embedding_text import (
        claim_to_embed_text, concept_to_embed_text,
    )

    emb_client = client or get_default_embedding_client()
    sig = expected_signature(emb_client)
    log.info("Rebuilding KB embeddings for scope=%s project_id=%s signature=%s",
              scope, project_id, sig)

    base = _source_root(scope, project_id)

    def _read_jsonl_file(path: Path) -> list[dict]:
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Corrupt KB source: {path.name}") from exc
            if not isinstance(out[-1], dict):
                raise ValueError(f"Invalid KB object: {path.name}")
        return out

    source_fingerprints = _source_fingerprints(scope, project_id)
    concepts = _read_jsonl_file(base / "kb_concepts.jsonl")
    claims = _read_jsonl_file(base / "kb_claims.jsonl")

    # concept lookup helper（跨 scope —— 因 concept 默认 org）
    # 重建任一 scope 都需要看 org+project concepts 来解 concept_id → name
    all_concepts: dict[str, dict] = {}
    org_concepts_file = _paths_org_root() / "kb_concepts.jsonl"
    if scope != "org":   # 项目 scope 时也要读 org concepts
        for c_rec in _read_jsonl_file(org_concepts_file):
            all_concepts[c_rec.get("id")] = c_rec
    for c_rec in concepts:
        all_concepts[c_rec.get("id")] = c_rec

    def concept_lookup(cid: str):
        return all_concepts.get(cid)

    claim_by_id = {cl.get("id"): cl for cl in _read_source(_paths_org_root() / "kb_claims.jsonl") + claims}

    def claim_lookup(cid: str):
        return claim_by_id.get(cid)

    stats: dict[str, int] = {}
    record_fingerprints = {"concepts": {}, "claims": {}}

    # Concepts
    if concepts:
        texts = [concept_to_embed_text(rec) for rec in concepts]
        vecs = emb_client.embed(texts)
        ids = [rec["id"] for rec in concepts]
        record_fingerprints["concepts"] = {key: hashlib.sha256(text.encode()).hexdigest() for key, text in zip(ids, texts)}
        _save_index_unlocked("concepts", vecs, ids, scope, project_id)
        stats["concepts"] = len(ids)
    else:
        _save_index_unlocked("concepts", np.zeros((0, emb_client.dim), dtype=np.float32), [],
                    scope, project_id)
        stats["concepts"] = 0

    # Claims
    if claims:
        texts = [
            claim_to_embed_text(
                cl,
                concept_lookup=concept_lookup,
                claim_lookup=claim_lookup,
            )
            for cl in claims
        ]
        vecs = emb_client.embed(texts)
        ids = [cl["id"] for cl in claims]
        record_fingerprints["claims"] = {key: hashlib.sha256(text.encode()).hexdigest() for key, text in zip(ids, texts)}
        _save_index_unlocked("claims", vecs, ids, scope, project_id)
        stats["claims"] = len(ids)
    else:
        _save_index_unlocked("claims", np.zeros((0, emb_client.dim), dtype=np.float32), [],
                    scope, project_id)
        stats["claims"] = 0

    # 写 manifest
    manifest = {
        "model_id": emb_client.model_id,
        "template_signature": template_signature(),
        "signature": sig,
        "dim": emb_client.dim,
        "entities": {
            ent: {"count": stats.get(ent, 0),
                   "built_at": datetime.now(timezone.utc).isoformat()}
            for ent in SUPPORTED_ENTITIES
        },
    }
    if source_fingerprints != _source_fingerprints(scope, project_id):
        raise ValueError("KB source changed during rebuild")
    for entity in SUPPORTED_ENTITIES:
        vectors, loaded = _load_index_unlocked(entity, scope, project_id)
        if (len(loaded) != stats[entity] or set(loaded) != set(record_fingerprints[entity])
                or vectors.shape != (stats[entity], emb_client.dim)):
            raise ValueError(f"KB index coverage mismatch: {entity}")
    manifest["source_fingerprints"] = source_fingerprints
    manifest["record_fingerprints"] = record_fingerprints
    manifest["index_integrity"] = {ent: _index_fingerprint(ent, scope, project_id) for ent in SUPPORTED_ENTITIES}
    write_manifest(manifest, scope, project_id)
    log.info("Rebuild done for scope=%s: %s", scope, stats)
    return stats


def rebuild_if_needed(scope: str, project_id: ProjectIndex | str | None = None,
                       client: EmbeddingClient | None = None) -> bool:
    """主流程入口：检查 signature，不匹配则 rebuild。

    返 True 表示真做了 rebuild。
    """
    if not should_rebuild(scope, project_id, client):
        return False
    rebuild_scope(scope, project_id, client=client)
    return True
