"""Backend regression tests for #1528: project deliverable_target persistence & AutonomyPolicy."""
from __future__ import annotations

from app.models.project import ProjectConfig
from app.schemas.project import (
    DeliverableTarget,
    ProjectConfigResponse,
    ProjectConfigUpdate,
    ProjectCreate,
)
from app.services.local_execution import AutonomyPolicy


def test_project_schema_and_model_roundtrip_deliverable_target():
    target = DeliverableTarget(
        kind="research_paper",
        source="user",
        target_venue="NeurIPS",
        language="en",
    )
    created = ProjectCreate(name="Demo", deliverable_target=target)
    assert created.deliverable_target is not None
    assert created.deliverable_target.kind == "research_paper"

    update = ProjectConfigUpdate(deliverable_target=target)
    assert update.deliverable_target is not None
    assert update.deliverable_target.target_venue == "NeurIPS"

    cfg = ProjectConfig(
        project_id="p1",
        research_intent={"deliverable_target": target.model_dump()},
    )
    assert cfg.deliverable_target == {
        "kind": "research_paper",
        "source": "user",
        "target_venue": "NeurIPS",
        "language": "en",
    }

    resp = ProjectConfigResponse(
        project_id="p1",
        operation_mode="assisted",
        reporting_level="medium",
        preferred_model=None,
        tool_whitelist=None,
        max_concurrent_branches=3,
        cycle_soft_limit=3,
        cycle_hard_limit=5,
        deliverable_target=cfg.deliverable_target,
    )
    assert resp.deliverable_target is not None
    assert resp.deliverable_target["kind"] == "research_paper"


def test_autonomy_policy_carries_deliverable_target():
    policy = AutonomyPolicy(
        deliverable_target={"kind": "research_paper", "source": "project_config", "target_venue": "ICLR"}
    )
    assert policy.deliverable_target["kind"] == "research_paper"
