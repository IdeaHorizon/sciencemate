---
name: review-response-protocol
description: Use mechanical facts and optional visual observations to decide useful revisions while preserving scientific uncertainty.
---

# Review Response Protocol

1. Observe actual files, hashes, dimensions, source bindings and panel lineage.
2. When a specific visual uncertainty warrants it, call `inspect_figure` for the relevant image. Configuring a visual role does not request an inspection; ordinary rendering does not call that model.
3. Ask about visible regions and phenomena. Do not ask a VLM to grant approval or decide scientific correctness.
4. Preserve observations and their actual target hashes. Decide whether a revision is useful for this task; do not revise merely to clear all findings.
5. After a useful revision, retain the new bytes and execution identity. Repeat visual inspection only when the question requires it. Do not retry a model on byte-identical images without new information.

Unavailable, malformed, timed-out, stale or unrequested inspection remains unobserved or unverified. It does not certify quality and does not veto saving, delivering or finishing. There are no standard/publication/quick review licenses to satisfy. Preserve historical observations beside the current file instead of requiring a re-render or repairing an old hash.
