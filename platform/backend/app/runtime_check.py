"""Offline acceptance for a packaged runtime. Run only in a disposable interpreter."""
from __future__ import annotations

import os
from pathlib import Path
import sys


def verify() -> None:
    """Exercise the same dispatch and journal consumers used by a project."""
    from core.custom_loop import list_nodes_with_custom_loop, resolve_custom_loop
    from nodes.literature.tools import journal_metrics
    from app.services.feed.journal_cover_inventory import candidate_index
    from app.services.literature_harvester import _journal_targets

    # Approved loops may precede their implementation. Check all shipped ones
    # plus the required whole-manuscript entry, even if its module is missing.
    for node in sorted({"writing", *list_nodes_with_custom_loop()}):
        if not callable(resolve_custom_loop(node)):
            raise RuntimeError(f"Cannot dispatch {node}: check agent_loop.py and framework_exemptions.yaml")
    if not journal_metrics.diagnostics()["journals"]:
        raise RuntimeError("Empty journal metrics database")
    if not _journal_targets(required=True) or not candidate_index():
        raise RuntimeError("Empty journal mapping or cover index")


def check(harness: Path) -> None:
    """Pin imports and data to this candidate before importing the backend."""
    harness = harness.resolve()
    os.environ["HARNESS_ROOT"] = str(harness)
    for key in ("HARNESS_JOURNAL_DOMAIN_MAP", "HARNESS_CAS_Q1_Q2_JOURNALS", "HARNESS_JOURNAL_METRICS_DB"):
        os.environ.pop(key, None)
    sys.path.insert(0, str(harness))
    from core import bootstrap

    bootstrap.bootstrap(force=True)
    failures = bootstrap.node_import_failures()
    if failures:
        raise RuntimeError(f"Node import failed: {failures}")
    verify()


if __name__ == "__main__":
    check(Path(__file__).parent / "harness")
