"""Real finish and frozen artifacts, without rerunning a research payload."""
import asyncio
import io
import json

import pytest

from core.materials import place
from core.project_workspace import _git
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tests.test_finish_claim_integration import _bound_state, _methods, _produce_result
from nodes.experiment.tests.test_sealed_finish_findings import _reply
from nodes.experiment.tools import content_verification, contract_audit, delivery_transaction, finish, ledger


def _save(state, text, filename="报告 终稿.md"):
    return _produce(state, ledger.open_ledger(state, write=True), "build/" + filename, text)


def _seal(state, files, **kwargs):
    receipt = asyncio.run(finish._finish_for_model(
        state, outcome=kwargs.pop("outcome", "partial"), summary="已核主比较，另有缺口。",
        deliverables=files, **kwargs,
    ))
    assert receipt["status"] == "success", receipt
    ids = receipt["artifact_ids"]
    log = state.read_artifact(ids["experiment_log"])["content"]
    clean = json.loads(state.read_artifact(ids["clean_results"])["content"])
    return receipt, log, clean["evaluation"]


def test_long_report_in_the_same_delivery_as_measurement_and_caveat(tmp_path):
    state = _bound_state(tmp_path)
    data = _produce_result(state)
    text = "# 两组温度\n\n" + ("配对资料\n" * 4500) + "## Q2\n\n分层后方向反转。\n"
    path = _save(state, text.replace("\n", "\r\n").encode("utf-8-sig"))
    files = [{"path": str(data), "note": "Q1 原表 /sample_count"},
             {"path": str(path), "note": "Q1 和 Q2", "include_in_log": True}]
    kwargs = dict(verification=_methods(data), limitations=["缺独立验证集"], next_step="先核原始站点表")
    receipt, log, evaluation = _seal(state, files, **kwargs)
    info = evaluation["report_copy"]
    assert info == receipt["report_copy"] and info["status"] == "included"
    check = evaluation["checks"][info["check_index"]]
    assert check["evidence"]["path"] == str(path) and check["passed"]
    assert log[info["start"]:info["end"]] == text
    assert log.count("分层后方向反转") == 1
    front = log[:info["start"]]
    assert "缺独立验证集" in front and "先核原始站点表" in front
    assert "Q1 原表 /sample_count" in front and "报告 终稿.md" in front
    assert check["evidence"]["identity_now"]["sha256"][:12] in front
    # Terminal handoff follows the frozen record even if a compacted tool
    # reply no longer contains the optional presentation fields.
    reply = _reply(state, {k: v for k, v in receipt.items() if k != "report_copy"})
    assert f"offset={info['start']}" in reply and "分层后方向反转" not in reply
    for identity in receipt["artifact_identities"].values():
        assert f"{identity['id']}  v{identity['version']}" in reply
    assert "/sample_count` = 42" in log
    assert contract_audit.audit_experiment_delivery(state)["passed"]
    assert _seal(state, files, **kwargs)[0]["reused_manifest"] is True
    assert path.read_bytes() == text.replace("\n", "\r\n").encode("utf-8-sig")


def test_ordinary_handoff_maps_declarations_without_copying_files_or_trusting_notes(tmp_path):
    state = _bound_state(tmp_path)
    path = _save(state, b"# MUST_NOT_COPY")
    other = path.with_name("missing.md")
    files = [{"path": str(other), "note": "未取得的附件"},
             {"path": str(path), "note": "Q1 原表\n`\n## 错误的标题"},
             {"path": str(path), "note": "Q2 复用同一文件"}]
    receipt, log, evaluation = _seal(state, files)
    assert "report_copy" not in receipt and "report_copy" not in evaluation
    assert "MUST_NOT_COPY" not in log and "\n## 错误的标题" not in log
    assert "Q1 原表" in log and "Q2 复用同一文件" in log
    assert "未取得的附件" in log and "未核实" in log
    assert [c["declaration_indices"] for c in evaluation["checks"] if c.get("model_declared")] == [[0], [1, 2]]


def test_missing_branch_and_authored_limit_both_visible_before_report(tmp_path):
    state = _bound_state(tmp_path)
    data = _produce_result(state)
    path = _save(state, b"# Report\n\nInitial results.")
    method = {
        "requirement": "Q2 second analysis below 200",
        "when": {"path": str(data), "json_value": "/sample_count", "below": 200},
        "checks": [
            {"kind": "file", "path": str(data.with_name("missing.json")), "json_value": "/estimate"},
        ],
    }
    receipt, log, evaluation = _seal(
        state, [{"path": str(path), "include_in_log": True}],
        limitations=["缺独立观测"], verification=[method],
    )
    front = log[:receipt["report_copy"]["start"]]
    assert "缺独立观测" in front and "补做证据不足" in front and "Q2 second analysis" in front
    assert evaluation["claim_evidence"]["items"][0]["status"] == "missing_branch_evidence"


def test_revision_is_bound_to_the_new_file_and_preserves_the_previous_text(tmp_path):
    state = _bound_state(tmp_path)
    path = _save(state, b"# First\n\nOld interpretation.")
    files = [{"path": str(path), "include_in_log": True}]
    first, old_log, _ = _seal(state, files, outcome="success")
    _save(state, b"# Revised\n\nCorrected interpretation.")
    second, new_log, _ = _seal(state, files, outcome="success")
    assert second["revision"] == first["revision"] + 1
    assert first["report_copy"]["status"] == second["report_copy"]["status"] == "included"
    assert f"第 {second['artifact_identities']['experiment_log']['version']} 版" in _reply(state, second)
    assert "Corrected interpretation." in new_log and "Old interpretation." not in new_log
    old_id = first["artifact_identities"]["experiment_log"]
    new_id = second["artifact_identities"]["experiment_log"]
    assert new_id["id"] == old_id["id"] and new_id["version"] > old_id["version"]
    original = state.artifact_version(old_id["id"], old_id["version"])
    assert original["content_hash"] == old_id["content_hash"]
    assert original["content"] == old_log
    assert "Old interpretation." in old_log


def test_no_attachments_still_previews_gaps_without_a_new_file_requirement(tmp_path):
    state = _bound_state(tmp_path)
    methods = _methods(_produce_result(state))
    methods[0]["checks"][0]["json_value"] = "/independent_reference"
    receipt, log, _ = _seal(state, [], verification=methods, limitations=["缺现场参照"], next_step="核查来源")
    intro = log.split("## 工程报告", 1)[0]
    assert "缺现场参照" in intro and "核查来源" in intro and "字段依据不足" in intro
    assert "交接导读" not in intro and "report_copy" not in receipt


def test_correction_does_not_mix_old_span_with_latest_record(tmp_path):
    state = _bound_state(tmp_path)
    path = _save(state, b"# Original")
    files = [{"path": str(path), "include_in_log": True}]
    settled = asyncio.run(finish._finish(state, outcome="partial", summary="First", deliverables=files))
    first = finish._model_finish_receipt(settled, state=state)
    _save(state, b"# A much longer revised report\n")
    second, _, _ = _seal(state, files)
    delayed = finish._model_finish_receipt(settled, state=state)
    assert first["report_copy"] != second["report_copy"]
    assert delayed["report_copy"] == first["report_copy"]
    assert delayed["artifact_identities"] == first["artifact_identities"]


def test_recovery_does_not_reread_report_or_swap_in_a_newer_request(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    path = _save(state, b"# Original\n\nFirst version.")
    files = [{"path": str(path), "include_in_log": True}]

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(delivery_transaction, "_freeze", interrupt)
        with pytest.raises(Interrupted):
            _seal(state, files)
    monkeypatch.setattr(content_verification, "observe", lambda *_: pytest.fail("unexpected file read"))
    receipt, log, _ = _seal(state, [])
    info = receipt["report_copy"]
    assert log[info["start"]:info["end"]] == "# Original\n\nFirst version."


def test_existing_report_can_be_referenced_without_becoming_authored_output(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q")
    _git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
         "commit", "--allow-empty", "-qm", "Fixture")
    old, _ = place(project, "old.md", io.BytesIO(b"# Prior author's report"), uploaded_by="fixture")
    state = _bound_state(tmp_path, project=project, existing_only=True)
    receipt, log, evaluation = _seal(state, [{"path": str(old.absolute_path), "include_in_log": True}])
    assert any(row["passed"] and row["evidence"].get("object_kind") == "existing_input_reference"
               for row in evaluation["checks"])
    assert "已有输入" in log and "Prior author's report" not in log
    assert receipt["report_copy"]["status"] == "not_included"
    assert old.absolute_path.read_bytes() == b"# Prior author's report"


def test_large_valid_report_stays_whole_and_does_not_change_success(tmp_path):
    state = _bound_state(tmp_path)
    text = b"# Long report\n" + b"a" * content_verification.MAX_BYTES + b"\nLast caveat."
    path = _save(state, text)
    receipt, log, _ = _seal(state, [{"path": str(path), "include_in_log": True}], outcome="success")
    assert receipt["outcome"] == "success" and receipt["report_copy"]["status"] == "not_included"
    assert "1 MiB" in log and "Long report" not in log and path.read_bytes() == text


@pytest.mark.parametrize("case", [
    "missing", "unattributed", "ambiguous", "nontext", "binary", "large", "changed", "secret", "bad_utf8",
])
def test_unavailable_copy_never_blocks_honest_delivery_or_injects_stale_content(tmp_path, case, monkeypatch):
    state = _bound_state(tmp_path)
    content = b"# DO_NOT_EXPORT"
    if case == "large":
        content += b"x" * content_verification.MAX_BYTES
    elif case == "binary":
        content += b"\0oops"
    elif case == "bad_utf8":
        content += b"\xff"
    if case in {"missing", "unattributed"}:
        path = state.root / "build" / "note.md"
        if case == "unattributed":
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(content)
    else:
        path = _save(state, content, "note.csv" if case == "nontext" else "note.md")
    files = [{"path": str(path), "include_in_log": True}]
    if case == "ambiguous":
        files *= 2
    if case == "changed":
        observe = content_verification.observe
        def different_version(p):
            p.write_bytes(b"# NEW_NOT_APPROVED")
            return observe(p)
        monkeypatch.setattr(content_verification, "observe", different_version)
    if case == "secret":
        from core import secrets
        monkeypatch.setattr(secrets, "contains_secret", lambda text: ["test"] if "DO_NOT_EXPORT" in text else [])
    receipt, log, evaluation = _seal(state, files)
    assert "DO_NOT_EXPORT" not in log and "NEW_NOT_APPROVED" not in log
    assert receipt["outcome"] == "partial" and "正文未收录" in log
    assert evaluation["report_copy"]["status"] == "not_included"
    assert "正文未收录" in _reply(state, receipt)
    assert "start" not in receipt["report_copy"] and receipt["report_copy"]["reason"]
    assert contract_audit.audit_experiment_delivery(state)["passed"]
