"""A report can point back to the bytes it used, even after a same-path correction."""
import hashlib
import io
import json

import pytest

from core import secrets
from core.materials import place
from core.project_workspace import _git
from nodes.experiment.tests.test_report_handoff import _bound_state, _save, _seal
from nodes.experiment.tools import content_verification, contract_audit, delivery_transaction, run_contract


def _request(path):
    return {"path": str(path), "preserve_source": True}


def _raw(state, receipt):
    return json.loads(state.read_artifact(receipt["artifact_ids"]["raw_results"])["content"])


def _check_copy(raw, evaluation, expected):
    row, = evaluation["support_files"]
    obj = evaluation["checks"][row["check_index"]]
    digest = hashlib.sha256(expected).hexdigest()
    assert obj["passed"] and obj["declaration_indices"] == [row["declaration_index"]]
    assert row["sha256"] == digest == obj["evidence"]["identity_now"]["sha256"]
    assert row["status"] == "embedded" and row["raw_pointer"] == "/support_files/" + digest
    assert raw["support_files"] == {digest: expected.decode("utf-8")}
    assert raw["support_files"][digest].encode("utf-8") == expected


def test_revision_recovers_the_historical_table_including_original_bom_and_line_endings(tmp_path):
    state = _bound_state(tmp_path)
    old = "时段,差值\r\n夜间,-1\r\n".encode("utf-8-sig")
    new = "时段,差值\n夜间,+2\n".encode()
    path = _save(state, old, "measurements.csv")
    report = _save(state, b"# Results\n-1")
    files = [{"path": str(report), "include_in_log": True}, _request(path)]
    first, _, evaluation = _seal(state, files, outcome="success")
    _check_copy(_raw(state, first), evaluation, old)
    assert _seal(state, files, outcome="success")[0]["reused_manifest"]
    _save(state, new, path.name)
    _save(state, b"# Corrected\n+2")
    second, _, updated = _seal(state, files, outcome="success")
    _check_copy(_raw(state, second), updated, new)
    assert first["artifact_ids"] == second["artifact_ids"]
    assert second["revision"] == first["revision"] + 1
    stamp = first["artifact_identities"]["raw_results"]
    archive = state.artifact_version(stamp["id"], stamp["version"])
    assert archive["content_hash"] == stamp["content_hash"]
    _check_copy(json.loads(archive["content"]), evaluation, old)
    assert path.read_bytes() == new and contract_audit.audit_experiment_delivery(state)["passed"]


def test_only_explicit_files_and_one_observation_per_checked_path(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    table = _save(state, b"row,reading\n1,14\n", "table.csv")
    private = _save(state, b"UNRELATED_TEXT", "other.csv")
    ordinary = [{"path": str(private)}]
    first, _, original = _seal(state, ordinary)
    assert "support_files" not in original and "support_files" not in _raw(state, first)
    observe = content_verification.observe
    seen = []

    def counting(path):
        seen.append(path)
        return observe(path)

    monkeypatch.setattr(content_verification, "observe", counting)
    receipt, _, evaluation = _seal(state, ordinary + [_request(table), _request(table)])
    assert seen == [table]
    pair = evaluation["support_files"]
    assert [s["declaration_index"] for s in pair] == [1, 2]
    assert pair[0]["raw_pointer"] == pair[1]["raw_pointer"]
    assert list(_raw(state, receipt)["support_files"].values()) == [table.read_text(encoding="utf-8")]


def test_current_run_versioned_manifest_reuses_the_existing_reference(tmp_path):
    state = _bound_state(tmp_path)
    run_contract.create_run_manifest(state, loop_result={"status": "running"})
    item, = state.list_artifacts("run_manifest", own_only=True)
    path = state.find_artifact_path(item["id"])
    head = state.artifact_head(item["id"])
    receipt, _, evaluation = _seal(state, [_request(path)])
    row, = evaluation["support_files"]
    assert row["status"] == "versioned" and row["artifact_id"] == item["id"]
    assert row["version"] == head.version and row["sha256"] == head.sha256
    assert "support_files" not in _raw(state, receipt)


def test_material_is_referenced_without_exporting_the_users_input(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q")
    _git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
         "commit", "--allow-empty", "-qm", "Fixture")
    old, _ = place(project, "original.csv", io.BytesIO(b"INPUT_ONLY"), uploaded_by="fixture")
    state = _bound_state(tmp_path, project=project, existing_only=True)
    receipt, _, evaluation = _seal(state, [_request(old.absolute_path)])
    row, = evaluation["support_files"]
    assert row["status"] == "unavailable" and row["reason"]
    assert "support_files" not in _raw(state, receipt)


@pytest.mark.parametrize("failure", [
    "missing", "binary", "controls", "secret", "password", "blank",
    "changed", "bad_encoding", "read_error", "over_limit",
])
def test_unsafe_or_unavailable_material_is_not_copied(tmp_path, monkeypatch, failure):
    state = _bound_state(tmp_path)
    data = {"binary": b"\x00", "controls": b"\x01\x02", "bad_encoding": b"\xff",
            "password": b'{"password":"fixture-only"}', "blank": b"\xef\xbb\xbf  \r\n",
            "over_limit": b"T" * (content_verification.MAX_BYTES + 1)}.get(failure, b"example")
    path = _save(state, data, "settings.ini") if failure != "missing" else state.root / "absent"
    if failure == "secret":
        monkeypatch.setattr(secrets, "contains_secret", lambda value: ["fixture"] if value == "example" else [])
    if failure == "changed":
        observe = content_verification.observe

        def changed(p):
            p.write_bytes(b"new contents")
            return observe(p)

        monkeypatch.setattr(content_verification, "observe", changed)
    if failure == "read_error":
        def denied(_):
            raise PermissionError("fixture")

        monkeypatch.setattr(content_verification, "observe", denied)
    receipt, _, evaluation = _seal(state, [_request(path)])
    row, = evaluation["support_files"]
    assert row["status"] == "unavailable" and row["reason"] and "raw_pointer" not in row
    assert receipt["outcome"] == "partial" and "support_files" not in _raw(state, receipt)
    assert contract_audit.audit_experiment_delivery(state)["passed"]


def test_content_shared_by_distinct_files_only_uses_one_copy_of_the_budget(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    monkeypatch.setattr(content_verification, "MAX_BYTES", 8)
    scripts = [_save(state, b"print(1)", name) for name in ("original.py", "copy.py")]
    receipt, _, evaluation = _seal(state, [_request(p) for p in scripts])
    a, b = evaluation["support_files"]
    assert a["check_index"] != b["check_index"]
    assert a["status"] == b["status"] == "embedded"
    assert a["raw_pointer"] == b["raw_pointer"]
    assert list(_raw(state, receipt)["support_files"].values()) == ["print(1)"]


def test_shared_byte_budget_retains_whole_files_and_reports_omissions(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    monkeypatch.setattr(content_verification, "MAX_BYTES", 9)
    first = _save(state, "测量\n".encode(), "table.csv")
    second = _save(state, b"print(1)", "readout.py")
    receipt, _, evaluation = _seal(state, [_request(first), _request(second)], outcome="success")
    kept, missing = evaluation["support_files"]
    assert kept["status"] == "embedded" and missing["status"] == "unavailable" and missing["reason"]
    assert list(_raw(state, receipt)["support_files"].values()) == ["测量\n"]
    assert receipt["outcome"] == "success"


def test_recovery_uses_the_original_support_bytes_without_reopening_paths(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    path = _save(state, b"version-one", "config.toml")

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(delivery_transaction, "_freeze", interrupt)
        with pytest.raises(Interrupted):
            _seal(state, [_request(path)])
    path.write_bytes(b"version-two")
    monkeypatch.setattr(content_verification, "observe", lambda *_: pytest.fail("unexpected read"))
    receipt, _, evaluation = _seal(state, [])
    _check_copy(_raw(state, receipt), evaluation, b"version-one")


@pytest.mark.parametrize("name,content", [
    ("settings.toml", b'[provider]\npassword = "fixture-not-a-secret"\n'),
    ("setup.yaml", b"service:\n  api_token: fixture-not-a-secret\n"),
    ("nested.json", b'{"service":[{"API_TOKEN":"fixture-not-a-secret"}]}'),
    ("client.ini", b"[cloud]\nclient.api-key=fixture-not-a-secret\n"),
    ("report.md", b"# Configuration\n\nAuthorization: Bearer fixture-not-a-secret\n"),
])
def test_credential_assignments_not_embedded_in_optional_text(tmp_path, name, content):
    state = _bound_state(tmp_path)
    path = _save(state, content, name)
    item = _request(path)
    if name.endswith(".md"):
        item["include_in_log"] = True
    receipt, log, evaluation = _seal(state, [item])
    row, = evaluation["support_files"]
    assert row["status"] == "unavailable" and "raw_pointer" not in row
    if item.get("include_in_log"):
        assert evaluation["report_copy"]["status"] == "not_included"
    assert "support_files" not in _raw(state, receipt)
    assert "fixture-not-a-secret" not in log


@pytest.mark.parametrize("name,content", [
    ("metadata.json", b'{"key":"abc", "author":"Jane", "monkey":"wild", "salt":35}'),
    ("methods.md", b"# Instructions\nThe API token is not supplied.\n"),
    ("options.ini", b'[example]\nkey=3\nmonkey=wild\nauthor=Jane\napi_token=""\n'),
    ("settings.yaml", b"api_token: null\nnumber_of_tokens: 100\npublic_key: note\n"),
])
def test_regular_scientific_names_and_empty_options_remain_shareable(tmp_path, name, content):
    state = _bound_state(tmp_path)
    path = _save(state, content, name)
    receipt, _, evaluation = _seal(state, [_request(path)])
    _check_copy(_raw(state, receipt), evaluation, content)
