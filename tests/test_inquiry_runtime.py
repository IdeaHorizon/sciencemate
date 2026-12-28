"""Real dispatch, persistent discovery and irrevocable confirmation choice."""

from concurrent.futures import ThreadPoolExecutor
from copy import copy

import pytest

from core import inquiry_runtime as runtime
from core.daily_learning import orientation
from core.research_learning import digest, encode
from core.science_actions import execute
from core.side_effect_contract import declare_read_only
from tests.test_inquiry_integration import DOMAIN, PLAN, SPEC, reopen, science
from tests.test_inquiry_integration import lab as lab

pytestmark = pytest.mark.asyncio
BASE = dict(
    key="project-b",
    **DOMAIN,
    source=digest("blind"),
    lineage="one core",
    design=dict(target="blind labels", choices=["A-B", "B-C"]),
    validate=lambda spec: spec in (SPEC, dict(SPEC, pair="B-C")),
    discover=lambda s: dict(replicates=2),
    measure=lambda s: dict(summary="2/3", method="recount", verdict="refute"),
    reference=lambda s: dict(summary="2/3", method="recount", verdict="refute"),
    budget=1,
)


async def test_readonly_recovery_and_independent_check(lab):
    st = lab("basin")
    await science(st, "instrument", denied=True)
    runtime.bind(st, **BASE)
    assert "instrument" in orientation(st)
    assert (await science(st, "instrument"))["actions"] == ["lessons", "discover"]
    with pytest.raises(ValueError):
        runtime.bind(st, **BASE)
    await science(st, "confirm", plan=PLAN, denied=True)
    await science(st, "discover", spec={"path": "../../secrets"}, denied=True)
    await science(st, "discover", spec=SPEC, source="mine", denied=True)
    first = await science(st, "discover", spec=SPEC)
    assert first["remaining"] == 0
    assert first == await science(st, "discover", spec=SPEC)
    await science(st, "discover", spec=dict(SPEC, pair="B-C"), denied=True)
    with pytest.raises(ValueError):
        runtime.bind(reopen(st), **dict(BASE, source=digest("replacement")))
    fresh = reopen(st)
    runtime.bind(fresh, **BASE)
    assert (await science(fresh, "instrument"))["actions"] == ["lessons", "confirm"]
    out = await science(fresh, "confirm", plan=PLAN)
    assert out["assessment"]["status"] == "counterevidence"
    assert "probability" not in out["finding"]
    assert (await science(st, "instrument"))["actions"] == ["reflect"]
    await science(st, "confirm", plan=dict(PLAN, probability=0.05), denied=True)
    await science(st, "discover", spec=SPEC, denied=True)
    again = await science(st, "confirm", plan=PLAN)
    assert again["finding"]["digest"] == out["finding"]["digest"]
    pending = (await science(st, "pending"))["questions"][0]
    await science(
        st,
        "reflect",
        **{
            k: pending[k]
            for k in ("registration", "expected_digest", "finding_digest", "assessment_digest")
        },
        stance="withdraw",
        reason="disagreement",
        boundary="new sample",
        next_test="replicate",
    )
    assert (await science(st, "instrument"))["actions"] == []
    assert (await science(st, "instrument"))["reviewed"]


async def test_check_disagreement_consumes_lock_and_can_resume(lab):
    st = lab("locked")

    def fail(spec):
        raise ValueError("PRIVATE")

    runtime.bind(st, **dict(BASE, reference=fail))
    await science(st, "discover", spec=SPEC)
    err = await science(st, "confirm", plan=PLAN, denied=True)
    assert "PRIVATE" not in encode(err)
    assert (await science(st, "instrument"))["actions"] == ["confirm"]
    await science(st, "confirm", plan=dict(PLAN, probability=0.2), denied=True)
    await science(st, "discover", spec=SPEC, denied=True)
    assert (await science(st, "pending"))["questions"] == []
    fresh = reopen(st)
    runtime.bind(fresh, **BASE)
    assert (await science(fresh, "confirm", plan=PLAN))["finding"]["forecast"] == 0.9


async def test_race_rejected_wrong_owner_and_read_only(lab):
    st = lab("paired")
    runtime.bind(st, **BASE)
    other = lab("foreign")
    other._inquiry_run = st._inquiry_run
    await science(other, "instrument", denied=True)
    readonly = copy(st)
    declare_read_only(readonly, said_by="user", quote="Read only")
    await science(readonly, "discover", spec=SPEC, denied=True)
    # Both handles point to the same run. A persisted read-only promise
    # also applies to a handle that was opened before the declaration.
    assert (await science(st, "discover", spec=SPEC, denied=True))["reason"] == "read_only"

    st = reopen(st)
    runtime.bind(st, **BASE)
    await science(st, "discover", spec=SPEC)

    def confirm(p):
        return execute(st, "confirm", dict(plan=dict(PLAN, probability=p)))

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(confirm, [0.1, 0.2, 0.3, 0.4]))
    assert sum(r["status"] == "success" for r in outcomes) == 1
    assert len((await science(st, "pending"))["questions"]) == 1


@pytest.mark.parametrize(
    "update",
    [
        {"budget": True},
        {"budget": 0},
        {"budget": 13},
        {"measure": BASE["reference"]},
        {"source": "BAD"},
        {"mode": "inference"},
        {"scope": {}},
        {"discover": None},
    ],
)
async def test_invalid_adapter_rejected(lab, update):
    with pytest.raises(ValueError):
        runtime.bind(lab("invalid"), **dict(BASE, **update))
