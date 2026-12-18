"""Optional owner CLI pilot. The normal test install need not include scientific extras."""

import json
import os
from pathlib import Path

import pytest

from core.project_bootstrap import ensure_project_worktree


@pytest.fixture
def cli(monkeypatch, capsys):
    for dependency in ("numpy", "pandas", "netCDF4"):
        pytest.importorskip(dependency)
    from benchmarks.research_transfer import skill_admin

    monkeypatch.delenv("HARNESS_FRAMEWORK_PROJECTS_HOME", raising=False)
    for p in ("source", "target"):
        ensure_project_worktree(p)
    capsys.readouterr()

    def invoke(*args):
        skill_admin.main(list(args))
        return json.loads(capsys.readouterr().out)

    return invoke


def test_owner_cannot_bypass_checks_or_change_template(cli, tmp_path):
    revision = cli("source", "draft")["revision"]
    view = cli("source", "show")
    assert view["status"] == "pending"
    with pytest.raises(ValueError, match="revision mismatch"):
        cli("source", "accept", "other", "--reason", "review")
    with pytest.raises(PermissionError):
        cli("missing", "draft")
    cli("source", "accept", revision, "--reason", "owner reviewed")
    for action in [
        ("activate", revision),
        ("transfer", revision, "--target", "target", "--digest", view["export_digest"]),
    ]:
        with pytest.raises(ValueError, match="independent local verification"):
            cli("source", *action)
    (tmp_path / "keo-hourly.nc").write_bytes(b"not PMEL")
    with pytest.raises(ValueError, match="hash mismatch"):
        cli("source", "verify", revision, "--inputs", str(tmp_path))
    assert cli("source", "show")["status"] == "unverified"
    with pytest.raises(ValueError, match="no pilot"):
        cli("target", "show")

    from benchmarks.research_transfer import skill_admin, skill_study

    altered = skill_admin.methods._normalize(view["template"])
    altered["body_markdown"] = "Extra instructions\n" + altered["body_markdown"]
    with pytest.raises(ValueError, match="complete approved"):
        skill_admin.exact(altered, skill_study)


def test_personal_workspace_only(cli, monkeypatch, tmp_path):
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "shared"))
    with pytest.raises(PermissionError):
        cli("source", "draft")


def test_two_independent_real_suites(cli):
    data = os.getenv("PMEL_SKILL_INPUTS")
    if not data:
        pytest.skip("Set PMEL_SKILL_INPUTS for the real-data pilot")
    assert Path(data).is_dir()
    rev = cli("source", "draft")["revision"]
    suites = set()
    for project in ["source", "target"]:
        preview = cli(project, "show")
        assert preview["status"] == "pending"
        cli(project, "accept", rev, "--reason", "reviewed exact template")
        with pytest.raises(ValueError, match="independent local verification"):
            cli(project, "activate", rev)
        report = cli(project, "verify", rev, "--inputs", data)
        assert report["passed"] and len(report["cases"]) == 5
        suites.add(report["suite_digest"])
        cli(project, "activate", rev)
        assert cli(project, "show")["status"] == "active"
        if project == "source":
            transfer = ["source", "transfer", rev, "--target", "target", "--digest"]
            with pytest.raises(ValueError, match="revision_mismatch"):
                cli(*transfer, "bad")
            receipt = cli(*transfer, preview["export_digest"])
            assert receipt["role"] == "recipient" and receipt["revision"] == rev
        cli(project, "withdraw", rev, "--reason", "end of pilot")
        assert cli(project, "show")["status"] == "restricted"
    assert len(suites) == 2
