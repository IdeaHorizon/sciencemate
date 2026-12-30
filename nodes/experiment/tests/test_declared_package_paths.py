"""Only an unambiguous, declared member can satisfy a legacy package request."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from nodes.experiment.tools.dataset_checks import inspect_dataset_package


def _record(tmp_path, contract, *members):
    package = tmp_path / "bundle"
    package.mkdir()
    for member in members:
        path = package / member
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture\n", encoding="utf-8")
    manifest = package / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    return {"type": "dataset", "metadata": {
        "package_dir": str(package), "manifest_path": str(manifest),
        "lineage": [{"source": "fixture"}], "downstream_contract": contract,
    }}


def _check(record, *names):
    return inspect_dataset_package(record, required_assets=[{"name": n} for n in names])


@pytest.mark.parametrize("contract", [
    {"files": ["foo.csv.bak"]},
    {"files": ["other.csv"], "known_limitations": ["foo.csv"]},
    {"files": [{"path": "other.csv", "purpose": "replaces foo.csv"}]},
    "missing foo.csv, not delivered",
])
def test_text_or_substring_is_not_a_declaration(tmp_path, contract):
    record = _record(tmp_path, contract, "foo.csv")
    check = _check(record, "foo.csv")
    assert not check["passed"]
    assert check["undeclared_requested_assets"] == ["foo.csv"]
    assert check["declared_member_paths"] == {}
    assert _check(record)["passed"]  # Ordinary reuse makes no assertion about requested files.


def test_wrong_directory_cannot_satisfy_a_named_asset_and_retry_can_repair_it(tmp_path):
    record = _record(tmp_path, {"files": ["a/x.csv"]}, "b/x.csv")
    check = _check(record, "a/x.csv")
    assert not check["passed"]
    assert check["missing_requested_assets"] == ["a/x.csv"]
    correct = tmp_path / "bundle" / "a" / "x.csv"
    correct.parent.mkdir()
    correct.write_text("fixed\n", encoding="utf-8")
    assert _check(record, "a/x.csv")["passed"]


def test_declared_stage_and_actual_stage_must_agree(tmp_path):
    record = _record(tmp_path, {"expected_files": ["stages/a/x.csv"]}, "stages/b/x.csv")
    assert not _check(record, "x.csv")["passed"]


@pytest.mark.parametrize("declared", [["x.csv"], ["a/x.csv", "b/x.csv"]])
def test_ambiguous_stages_require_a_specific_request(tmp_path, declared):
    record = _record(tmp_path, {"files": declared}, "a/x.csv", "b/x.csv")
    check = _check(record, "x.csv")
    assert not check["passed"]
    assert check["ambiguous_requested_assets"] == ["x.csv"]
    assert check["declared_member_paths"] == {}
    if len(declared) == 2:
        assert _check(record, "a/x.csv")["passed"]


def test_cross_platform_declarations_support_structured_and_staged_names(tmp_path):
    record = _record(tmp_path, json.dumps({
        "expected_files": [r"stages\one\sub dir\温度.csv"],
        "required_assets": [{"name": "mesh.msh"}],
    }), "stages/one/sub dir/温度.csv", "one/mesh.msh", "unrequested.dat")
    checked = _check(record, "sub dir/温度.csv", "mesh.msh")
    assert checked["passed"], checked
    assert checked["declared_member_paths"] == {
        "sub dir/温度.csv": str(tmp_path.resolve() / "bundle/stages/one/sub dir/温度.csv"),
        "mesh.msh": str(tmp_path.resolve() / "bundle/one/mesh.msh"),
    }
    assert "file_bindings" not in checked
    assert "scientific_applicability_not_evaluated" in checked["limitations"]


def test_fallback_uses_one_tree_walk_for_all_missing_basenames(tmp_path, monkeypatch):
    names = [f"sensor[{i}].csv" for i in range(10)]
    record = _record(tmp_path, {"files": names}, *(f"one/{name}" for name in names))
    walk = os.walk
    calls = []

    def counted(*args, **kwargs):
        calls.append(args[0])
        return walk(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "walk", counted)
        assert _check(record, *names)["passed"]
        assert len(calls) == 1
        ordinary = _check(record)
    assert ordinary["passed"] and "declared_member_paths" not in ordinary
    assert len(calls) == 1


def test_partial_walk_does_not_prove_uniqueness(tmp_path, monkeypatch):
    record = _record(tmp_path, {"files": ["x.csv", "ok.csv"]}, "a/x.csv", "ok.csv")

    def incomplete(path, **kwargs):
        yield str(path / "a"), [], ["x.csv"]
        kwargs["onerror"](PermissionError("other stage inaccessible"))

    with monkeypatch.context() as patch:
        patch.setattr(os, "walk", incomplete)
        check = _check(record, "x.csv", "ok.csv")
    assert not check["passed"]
    assert "requested_file_stage_scan_incomplete" in check["missing_dataset_fields"]
    assert check["declared_member_paths"] == {"ok.csv": str(tmp_path.resolve() / "bundle/ok.csv")}


def test_only_explicit_non_data_owners_get_separate_observations(tmp_path):
    record = _record(tmp_path, {"files": ["data.csv"]}, "data.csv")
    external = [
        {"name": "control.dat", "materialization_owner": "experiment_runtime"},
        {"name": "stations.dat", "materialization_owner": "external_user"},
    ]
    required = [{"name": "data.csv"}, *external]
    checked = inspect_dataset_package(record, required_assets=required)
    assert checked["passed"]
    assert checked["external_owner_assets"] == external
    assert set(checked["declared_member_paths"]) == {"data.csv"}
    assert "scientific_applicability_not_evaluated" in checked["limitations"]
    required.append({"name": "need.csv", "materialization_owner": "unknown"})
    missing = inspect_dataset_package(record, required_assets=required)
    assert not missing["passed"]
    assert missing["missing_requested_assets"] == ["need.csv"]
    assert missing["external_owner_assets"] == external


def test_redirected_member_stays_unavailable_without_host_symlink_privileges(tmp_path, monkeypatch):
    record = _record(tmp_path, {"files": ["sample.csv"]}, "sample.csv")
    outside = tmp_path / "outside.csv"
    outside.write_text("not packaged", encoding="utf-8")
    resolve = Path.resolve

    def redirected(self, *args, **kwargs):
        return outside if self.name == "sample.csv" else resolve(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", redirected)
        check = _check(record, "sample.csv")
    assert not check["passed"]
    assert check["declared_member_paths"] == {}
    assert "requested_file_outside_package:sample.csv" in check["missing_dataset_fields"]


@pytest.mark.parametrize("kind", ["parent", "absolute", "drive-relative", "backslash-parent"])
def test_outside_request_cannot_be_accepted(tmp_path, kind):
    outside = tmp_path / "outside.csv"
    outside.write_text("not packaged\n", encoding="utf-8")
    name = {"parent": "../outside.csv", "absolute": str(outside),
            "drive-relative": "C:outside.csv", "backslash-parent": r"..\outside.csv"}[kind]
    record = _record(tmp_path, {"files": [name]}, "other/outside.csv")
    assert not _check(record, name)["passed"]


def test_symlink_to_outside_package_is_not_a_member(tmp_path):
    outside = tmp_path / "outside.csv"
    outside.write_text("not packaged\n", encoding="utf-8")
    record = _record(tmp_path, {"files": ["sample.csv"]})
    try:
        (tmp_path / "bundle" / "sample.csv").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"cannot create symlink on this host: {exc}")
    assert not _check(record, "sample.csv")["passed"]
