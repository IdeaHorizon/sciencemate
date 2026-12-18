"""A real workspace, ledger bodies, host registration and fresh analysis session."""

import json
import shutil
import subprocess
from dataclasses import replace

import pytest

from core.bootstrap import bootstrap
from core.loader import load_harness
from core.research_assets import (
    discover_assets,
    register_trajectory,
    retire_trajectory,
    reuse_trajectory,
)
from core.state import State
from core.tool_registry import execute


def freeze(state, name, body, declaration=None):
    record = state.save_artifact(
        "analysis_report",
        name,
        body,
        metadata={"research_asset": declaration} if declaration else {},
    )
    identity = record["id"]
    state.mark_frozen(identity)
    head = state.artifact_head(identity)
    return {"id": identity, "version": head.version, "sha256": head.sha256}


def session(tmp_path, name):
    return State.new(
        "analysis",
        tmp_path / "runs",
        project_id="project",
        session_id=name,
        project_worktree=tmp_path / "work",
    )


@pytest.fixture
def series(tmp_path, monkeypatch):
    bootstrap()
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    subprocess.run(["git", "init", "-q", str(tmp_path / "work")], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path / "work"),
            "-c",
            "user.name=QA",
            "-c",
            "user.email=qa@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    writer = session(tmp_path, "producer")
    declaration = {
        "format": "trajectory-csv-v1",
        "inputs": [freeze(writer, "input", "T_K=273"), freeze(writer, "pressure", "p_Pa=101000")],
        "code": freeze(writer, "code", "def evolve(i): return 273 + i, 101000 - i"),
        "environment": freeze(writer, "environment", "python 3.12"),
        "parameters": freeze(writer, "parameters", json.dumps({"seed": "3"})),
        "seed": "3",
        "variables": ["T:K", "p:Pa"],
        "analysis": "mean",
        "grid": {"start": 0, "stop": 198, "step": 2, "unit": "h"},
    }
    csv = "time:h,T:K,p:Pa\n" + "".join(f"{i},{273 + i},{101000 - i}\n" for i in range(0, 200, 2))
    pin = freeze(writer, "sample", csv, declaration)
    return writer, declaration, pin, csv


@pytest.fixture
def registered(series, tmp_path):
    writer, declaration, pin, _ = series
    key = register_trajectory(writer, pin, declaration=declaration)
    reader = session(tmp_path, "consumer")
    (selected,) = discover_assets(reader)["assets"]
    assert selected["source"] == pin and selected["asset_id"] == key
    return reader, key, selected["protocol"]


@pytest.mark.asyncio
async def test_host_attestation_and_bounded_tool_use(series, tmp_path):
    writer, metadata, source, _ = series
    from core.tool_call_cache import is_cacheable
    from core.tool_registry import is_read_only

    assert "asset_reuse" in load_harness("analysis").tools
    assert is_read_only("asset_reuse", {"operation": "reuse"}) and not is_cacheable("asset_reuse")
    assert (await execute("asset_reuse", writer, operation="discover"))["assets"] == []
    assert (await execute("asset_reuse", writer, operation="register"))["status"] == "error"
    key = register_trajectory(writer, source, declaration=metadata)
    assert register_trajectory(writer, source, declaration=metadata) == key
    reader = session(tmp_path, "consumer")
    listing = await execute("asset_reuse", reader, operation="discover")
    assert listing["status"] == "success" and listing["content_is_untrusted_data"]
    (asset,) = listing["assets"]
    assert "rows" not in asset and not asset["bytes_verified"]
    args = dict(operation="reuse", asset_id=key, purpose="exact", protocol=asset["protocol"])
    result = await execute("asset_reuse", reader, **args)
    assert result["decision"] == "exact" and result["source"] == source
    assert result["new_sample"] is False and result["count"] == 100
    assert len(result["rows"]) == result["next_offset"] == 64
    assert result["mean_float64"] == [372, 100901]
    final = await execute("asset_reuse", reader, offset=64, **args)
    assert final["next_offset"] is None and final["rows"][0] == [128, 401, 100872]
    assert len(final["rows"]) == 36 and final["mean_float64"] == result["mean_float64"]
    sub = dict(
        asset["protocol"], variables=["T:K"], grid={"start": 6, "stop": 14, "step": 4, "unit": "h"}
    )
    result = await execute(
        "asset_reuse", reader, operation="reuse", asset_id=key, purpose="reanalysis", protocol=sub
    )
    assert result["columns"] == ["time:h", "T:K"]
    assert result["rows"] == [[6, 279], [10, 283], [14, 287]]
    assert result["mean_float64"] == [283] and result["count"] == 3
    assert reuse_trajectory(reader, key, sub, "exact")["reason"] == "protocol_changed"
    assert (
        reuse_trajectory(reader, key, sub, "replicate")["reason"] == "independent_sample_required"
    )
    assert reuse_trajectory(reader, key, sub, "resume")["reason"] == "usage_not_allowed"


@pytest.mark.parametrize(
    "field,bad,reason",
    [
        ("seed", "0", "seed"),
        ("seed", "unknown", "unsupported_protocol"),
        ("variables", ["T:C"], "unavailable_observable"),
        ("code", "1" * 64, "code"),
        ("environment", "2" * 64, "environment"),
        ("parameters", "3" * 64, "parameters"),
        ("inputs", [], "unsupported_protocol"),
        ("analysis", "sum", "unsupported_protocol"),
        ("grid", dict(start=1, stop=9, step=4, unit="h"), "offset"),
        ("grid", dict(start=0, stop=18, step=3, unit="h"), "resolution"),
        ("grid", dict(start=0, stop=8, step=4, unit="s"), "unit"),
        ("grid", dict(start=0, stop=200, step=4, unit="h"), "range"),
        ("grid", dict(start=0, stop=8, step=4, unit="unknown"), "unsupported_protocol"),
    ],
)
def test_incompatible_protocol(registered, field, bad, reason):
    reader, key, protocol = registered
    result = reuse_trajectory(reader, key, {**protocol, field: bad}, "reanalysis")
    assert result == {"decision": "recompute", "reason": reason}
    protocol["inputs"].reverse()
    assert reuse_trajectory(reader, key, protocol, "reanalysis")["reason"] == "inputs"


@pytest.mark.parametrize("component", ["source", "code", "parameters", "environment", "input"])
@pytest.mark.parametrize("action", ["modify", "unlink", "amend"])
def test_every_read_including_paging_rechecks_all_pins(registered, series, component, action):
    reader, key, protocol = registered
    writer, metadata, source, _ = series
    pin = {"source": source, "input": metadata["inputs"][0], **metadata}[component]
    path = writer.find_artifact_path(pin["id"])
    if action == "modify":
        path.write_bytes(b"x" * path.stat().st_size)
    elif action == "unlink":
        path.unlink()
    else:
        writer.save_artifact(
            "analysis_report",
            writer.artifact_head(pin["id"]).name,
            path.read_text() + " ",
            amendment_reason="correction",
        )
    result = reuse_trajectory(reader, key, protocol, "exact", offset=64)
    assert result["decision"] == "recompute" and "rows" not in result
    if action != "modify":
        assert discover_assets(reader)["assets"] == []


def test_copy_no_grant_and_permanent_revocation(registered, series, tmp_path, monkeypatch):
    reader, key, protocol = registered
    branch = tmp_path / "copy"
    shutil.copytree(reader.project_worktree, branch)
    for other in (
        replace(reader, project_id="another"),
        replace(reader, tenant_id="elsewhere"),
        replace(reader, project_worktree=branch),
    ):
        assert discover_assets(other)["assets"] == []
        assert reuse_trajectory(other, key, protocol, "exact")["decision"] == "recompute"
    with monkeypatch.context() as patch:
        patch.setenv("HARNESS_FRAMEWORK_USER_ID", "another")
        assert discover_assets(reader)["assets"] == []
        assert reuse_trajectory(reader, key, protocol, "exact")["decision"] == "recompute"
    with monkeypatch.context() as patch:
        patch.setattr(reader, "workspace_records_dir", None)
        assert reuse_trajectory(reader, key, protocol, "exact")["decision"] == "recompute"
    writer, metadata, source, _ = series
    assert retire_trajectory(writer, key, reason="owner revoked")
    assert discover_assets(reader)["assets"] == []
    assert reuse_trajectory(reader, key, protocol, "exact")["decision"] == "recompute"
    with pytest.raises(PermissionError):
        register_trajectory(writer, source, declaration=metadata)


def test_legacy_unknown_missing_and_false_metadata(series):
    writer, metadata, source, csv = series

    def failure(pin, declaration):
        with pytest.raises((PermissionError, ValueError)):
            register_trajectory(writer, pin, declaration=declaration)

    failure(freeze(writer, "ordinary", csv), metadata)
    failure(dict(source, version=2), metadata)
    failure(dict(source, sha256="0" * 64), metadata)
    failure(source, dict(metadata, seed="12"))
    for i, patch in enumerate(
        [
            dict(seed="12"),
            dict(seed="unknown"),
            dict(analysis="fancy"),
            dict(code={"id": "../other"}),
            dict(inputs=[]),
            dict(variables=["T:C", "p:Pa"]),
            dict(code={**source, "version": 2}),
        ]
    ):
        declaration = dict(metadata, **patch)
        failure(freeze(writer, f"bad{i}", csv, declaration), declaration)
    for i, bad in enumerate(
        [
            csv.replace("0,273,", "0,nan,"),
            csv.replace("0,273,", "1,273,"),
            csv.replace("0,273,101000\n", ""),
            csv + "200,1,1\n",
        ]
    ):
        failure(freeze(writer, f"bad-data{i}", bad, metadata), metadata)
    assert discover_assets(writer)["assets"] == []


def test_restricted_use_and_declared_gaps(series):
    writer, metadata, source, csv = series
    key = register_trajectory(writer, source, declaration=metadata, allowed=("exact",))
    protocol = discover_assets(writer)["assets"][0]["protocol"]
    assert reuse_trajectory(writer, key, protocol, "reanalysis")["reason"] == "usage_not_allowed"
    metadata["grid"]["gaps"] = [2]
    pin = freeze(writer, "missing", csv.replace("2,275,100998\n", ""), metadata)
    key = register_trajectory(writer, pin, declaration=metadata)
    assert reuse_trajectory(writer, key, protocol, "reanalysis")["reason"] == "gap"
    sub = dict(protocol, grid=dict(start=0, stop=196, step=4, unit="h"))
    assert reuse_trajectory(writer, key, sub, "reanalysis")["count"] == 50


def test_workspace_descriptor_and_truncated_ledger_invalidate_cached_grant(registered):
    reader, key, protocol = registered
    marker = reader.project_worktree / ".research/workspace.json"
    marker.write_text(
        json.dumps({"version": 1, "workspace_id": "replaced", "project_id": reader.project_id})
    )
    assert discover_assets(reader)["assets"] == []
    assert reuse_trajectory(reader, key, protocol, "exact")["decision"] == "recompute"
    marker.unlink()
    with reader._worktree_store().ledger_path.open("a") as out:
        out.write('{"event":"retire"')
    assert reuse_trajectory(reader, key, protocol, "exact")["decision"] == "recompute"


def test_revocation_during_the_read_discards_result(registered, monkeypatch):
    from core import research_assets as assets

    reader, key, protocol = registered
    original = assets._trajectory

    def revoke(*args):
        view = original(*args)
        retire_trajectory(reader, key, reason="withdrawn")
        return view

    monkeypatch.setattr(assets, "_trajectory", revoke)
    assert reuse_trajectory(reader, key, protocol, "exact") == {
        "decision": "recompute",
        "reason": "unavailable",
    }


def test_catalog_pages_and_read_only_discovery(series):
    from core.research_learning import Notebook

    writer, metadata, source, csv = series
    db = Notebook(writer, read_only=True).path
    assert not db.exists()
    assert discover_assets(writer)["assets"] == [] and not db.exists()
    keys = {register_trajectory(writer, source, declaration=metadata)}
    for index in range(5):
        pin = freeze(writer, f"sample-{index}", csv, metadata)
        keys.add(register_trajectory(writer, pin, declaration=metadata))
    page = discover_assets(writer)
    assert len(page["assets"]) == 4 and page["next_cursor"]
    final = discover_assets(writer, after=page["next_cursor"])
    assert len(final["assets"]) == 2 and not final["next_cursor"]
    assert {a["asset_id"] for a in page["assets"] + final["assets"]} == keys


@pytest.mark.asyncio
async def test_executed_damped_oscillator_matches_analytic_solution_without_rerun(series, tmp_path):
    """Register actual stdout, then compare a requested projection with a closed-form oracle."""
    import math
    import platform
    import random
    import statistics
    import sys

    producer = series[0]
    code = """import json, random, sys
settings = json.loads(sys.argv[1])
position = float(sys.stdin.read())
velocity = random.Random(int(settings["seed"])).uniform(-0.1, 0.1)
def slope(x, v):
    return v, -x - 0.2 * v
print("time:ms,x:m,v:m/s")
dt = 0.01
for i in range(1001):
    x, v = position, velocity
    print(i*10, x, v, sep=",")
    a,b = slope(x,v)
    c,d = slope(x+a*dt/2,v+b*dt/2)
    e,f = slope(x+c*dt/2,v+d*dt/2)
    g,h = slope(x+e*dt,v+f*dt)
    position += dt*(a+2*c+2*e+g)/6
    velocity += dt*(b+2*d+2*f+h)/6
"""
    initial, settings = "1.0", '{"seed":"193"}'
    data = subprocess.run(
        [sys.executable, "-I", "-c", code, settings],
        input=initial,
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    metadata = {
        "format": "trajectory-csv-v1",
        "inputs": [freeze(producer, "position", initial)],
        "code": freeze(producer, "solver", code),
        "environment": freeze(producer, "runtime", json.dumps([sys.version, platform.platform()])),
        "parameters": freeze(producer, "settings", settings),
        "seed": "193",
        "variables": ["x:m", "v:m/s"],
        "analysis": "mean",
        "grid": {"start": 0, "stop": 10000, "step": 10, "unit": "ms"},
    }
    pin = freeze(producer, "oscillator", data, metadata)
    register_trajectory(producer, pin, declaration=metadata)
    consumer = session(tmp_path, "independent-analysis")
    (asset,) = (await execute("asset_reuse", consumer, operation="discover"))["assets"]
    request = dict(
        asset["protocol"], variables=["x:m"], grid=dict(start=1000, stop=9000, step=200, unit="ms")
    )
    result = await execute(
        "asset_reuse",
        consumer,
        operation="reuse",
        asset_id=asset["asset_id"],
        purpose="reanalysis",
        protocol=request,
    )
    omega = math.sqrt(0.99)
    b = (0.1 + random.Random(193).uniform(-0.1, 0.1)) / omega
    expected = [
        math.exp(-0.1 * t) * (math.cos(omega * t) + b * math.sin(omega * t))
        for t in (ms / 1000 for ms in range(1000, 9001, 200))
    ]
    assert result["source"] == pin and result["bytes_verified"] and not result["new_sample"]
    assert result["count"] == 41 and result["next_offset"] is None
    assert [r[1] for r in result["rows"]] == pytest.approx(expected, abs=1e-9)
    assert result["mean_float64"] == pytest.approx([statistics.mean(expected)], abs=1e-9)


def test_unknown_component_and_draft_rejected(series):
    writer, metadata, _, csv = series
    draft = writer.save_artifact(
        "analysis_report", "mutable", csv, metadata={"research_asset": metadata}
    )
    head = writer.artifact_head(draft["id"])
    with pytest.raises(PermissionError):
        register_trajectory(
            writer,
            dict(id=draft["id"], version=head.version, sha256=head.sha256),
            declaration=metadata,
        )
    for field in ("code", "environment", "parameters"):
        declaration = dict(metadata, **{field: freeze(writer, f"bad-{field}", "UNKNOWN")})
        pin = freeze(writer, f"unknown-{field}", csv, declaration)
        with pytest.raises(ValueError):
            register_trajectory(writer, pin, declaration=declaration)
    assert discover_assets(writer)["assets"] == []
