---
name: visual-provenance
description: Track source bindings, display-only derivations, plan and output hashes, panel lineage, and review freshness for reproducible scientific figures.
---

# Visual Provenance

## Lineage to preserve

Record for every figure or panel:

- source artifact IDs, file paths, and content hashes;
- bound fields or image channels;
- display-only derivations and their parameters;
- the visual plan hash and renderer/backend identity;
- exact output file hashes, dimensions, and formats;
- when an inspection is requested, its actual target hash and reviewer configuration.

## Rules

Raw sources are immutable. Derived display data must remain distinguishable from scientific results. A review is current only when its target hash exactly matches the rendered asset. Composition must retain the lineage of each panel. Missing or stale inspection is disclosed without certifying a review or blocking ordinary delivery. A legitimate same-path overwrite may leave historical records stale: preserve their original hashes and captions as history, and authenticate the current bytes against their own actual record. Do not silently rebind an old caption or demand a new render solely to clear history.
