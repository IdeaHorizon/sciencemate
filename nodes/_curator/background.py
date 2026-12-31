"""Optional project evidence integration. No model slot, Git checkout or human gate.

The coordinator selects the evidence while it has the scientific context. Curator
indexes the exact source and disagreement leads. Interpretation, changing a
claim, memory maintenance and org promotion stay with explicit full runs.
"""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor

from core.curator_audit import integration_scope
from core.ledger import sha256_text
from core.side_effect_contract import promised_read_only
from core.state import State
from core.workspace_runtime import artifact_write_lock
from shared.lib.artifact_policy import is_integration_target, is_run_local
from shared.lib.artifact_text import artifact_text
from shared.tools.library.disagreement_scan import _scan_text_for_disagreements
from shared.tools.library.kb import register_artifact_record

# Serialize only these small local jobs, outside the session's child join set.
# The project KB writer also serializes against other processes.
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="curator")
_log = logging.getLogger(__name__)


def available(state) -> bool:
    return bool(getattr(state, "background_curation", False) is True
                and state.node_type == "_orchestrator" and state.project_id
                and state.project_worktree and promised_read_only(state) is None)


class _SourceChanged(Exception):
    pass


class _ProjectIndex(State):
    """Never follow a matching source into an organization-level chunk."""

    def _publish_kb(self, path, data):
        from core.kb_history import atomic_write
        atomic_write(path, data, publish_guard=self._kb_publish_guard)

    @contextmanager
    def _kb_publish_guard(self):
        # Never hold a producer lock while waiting for a KB writer, scanning,
        # serializing history or flushing bytes. The source must still match
        # when the prepared head replaces the old one.
        store, identity, stamp = self.source
        with artifact_write_lock(self):
            head = store.head(identity, include_saves=False)
            if _stamp(head) != stamp or sha256_text(artifact_text(store.record(identity))) != stamp[1]:
                raise _SourceChanged
            yield

    def _kb_read_paths(self, entity):
        return [self._kb_path(entity, "project")]

    def _kb_path(self, entity, scope):
        if (entity, scope) != ("chunks", "project"):
            raise PermissionError("Background integration is project evidence only")
        path = super()._kb_path(entity, scope)
        if path.resolve() != path.absolute():
            raise PermissionError("Redirected project index")
        return path


def _stamp(head):
    if head and not head.retired:
        return head.version, head.sha256, head.frozen


def enqueue(parent, ids):
    if not available(parent):
        return {"status": "skipped", "reason": "background_curation_unavailable"}
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
        return {"status": "skipped", "reason": "registered_artifact_ids_required"}
    try:
        store = parent._worktree_store()
        heads = store.heads() if store else {}
        # Only exact ledger identities and their registered project paths.
        # Neither file contents nor the task text can request KB writes.
        paths = {head.path: key for key, head in heads.items()}
        selected, ignored = {}, []
        for ref in dict.fromkeys(ids):
            key = ref if ref in heads else paths.get(ref)
            head = heads.get(key)
            if (_stamp(head) and is_integration_target(key)
                    and not is_run_local(head.artifact_type)):
                selected[key] = _stamp(head)
            else:
                ignored.append(ref)
        if not selected:
            return {"status": "skipped", "reason": "no_project_evidence"}
        child = _ProjectIndex.new("_curator", parent.root.parent, parent.project_id,
                                  session_id=parent.session_id, tenant_id=parent.tenant_id)
        # Scope only the KB destination. No binding of the MEMORY.md owner or
        # shared Git lane, no live reference to the mutable parent session.
        child.project_worktree = parent.project_worktree
        child.project_root = parent.project_root
        child.integration_scope = integration_scope(parent)
        child.append_transcript("run_start", node_type="_curator", mode="integration",
                                parent_run_id=parent.run_id, background=True, sources=selected)
        _worker.submit(contextvars.copy_context().run, _integrate, child, store, selected)
        parent.append_transcript("curation_queued", child_run_id=child.run_id, sources=selected)
        return {"status": "queued", "child_node_type": "_curator", "child_run_id": child.run_id,
                "artifact_ids": list(selected), "ignored": ignored}
    except Exception:
        _log.exception("Could not enqueue optional project integration")
        return {"status": "skipped", "reason": "curation_unavailable"}


def _index(child, store, identity, stamp):
    rec = store.record(identity)
    text = artifact_text(rec)
    if not text or sha256_text(text) != stamp[1]:
        return {"status": "skipped", "reason": "source_changed"}
    findings = _scan_text_for_disagreements(text)
    child.source = (store, identity, stamp)
    # Freezing a source may already have registered it. Replaying the same
    # assignment must not increment its revision or displace the original owner.
    for chunk in child.list_kb("chunks"):
        if (chunk.get("origin_artifact_id") == identity and not chunk.get("superseded_by_chunk_id")
                and chunk.get("origin_artifact_version") == stamp[0]
                and chunk.get("origin_content_hash") == stamp[1]
                and chunk.get("origin_artifact_frozen") == stamp[2]):
            result = {"status": "success", "chunk_id": chunk["id"], "created": False,
                      "origin_artifact_version": stamp[0]}
            if chunk.get("disagreement_leads") == findings:
                return {**result, "disagreements": len(findings)}
            break
    else:
        result = register_artifact_record(child, identity, rec)
    if findings and result.get("chunk_id"):
        child.patch_derived("chunks", result["chunk_id"], {"disagreement_leads": findings},
                            curator_run_id=child.run_id)
    return {**result, "disagreements": len(findings)}


def _integrate(child, store, selected):
    results = {}
    for identity, stamp in selected.items():
        try:
            results[identity] = _index(child, store, identity, stamp)
        except _SourceChanged:
            results[identity] = {"status": "skipped", "reason": "source_changed"}
        except Exception as exc:
            _log.exception("Background integration failed for %s", identity)
            results[identity] = {"status": "error", "error": type(exc).__name__}
    status = "failed" if any(r["status"] == "error" for r in results.values()) else "completed"
    try:
        child.append_transcript("curator_integration_receipt", results=results, background=True)
        child.write_summary({"run_id": child.run_id, "node_type": child.node_type,
                             "project_id": child.project_id, "mode": "integration",
                             "status": status, "background": True, "results": results,
                             "integration_scope": child.integration_scope})
        child.append_transcript("run_end", status=status)
    except OSError:
        _log.exception("Could not record curator receipt %s", child.run_id)
