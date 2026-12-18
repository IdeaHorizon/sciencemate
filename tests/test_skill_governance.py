"""Exercise the actual proposal, approval, prompt and load paths."""

import asyncio
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core.bootstrap import bootstrap
from core.skill_registry import Skill, get_skill, register_skill, render_skills
from core.state import State
from shared.tools.library import proposals, skill_tools

bootstrap()


def make_state(tmp_path, run="r1", workspace="wa", node="experiment"):
    worktree = tmp_path / workspace
    (worktree / ".research").mkdir(parents=True, exist_ok=True)
    (worktree / ".research/workspace.json").write_text(
        json.dumps({"version": 1, "project_id": "proj", "workspace_id": workspace})
    )
    if not (worktree / ".git").is_dir():
        subprocess.run(["git", "init", "-q"], cwd=worktree, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "root",
            ],
            cwd=worktree,
            check=True,
        )
    st = State.new(
        node_type=node, base_dir=tmp_path / run, project_id="proj", project_worktree=worktree
    )
    st.actor_id = "alice"
    return st


def recipe(**kw):
    return {
        "name": "cover-grid",
        "description": "Check grid coverage",
        "body_markdown": "Reject missing intervals.",
        "contract": {
            "intent": "Judge grid coverage",
            "inputs": ["samples", "request"],
            "outputs": ["decision"],
            "checks": ["independent grid oracle"],
        },
        "applies_to_nodes": ["experiment"],
        **kw,
    }


def submit(st, skill=None, expected=None):
    return asyncio.run(
        proposals._propose(
            st,
            "skill_candidate",
            "skill",
            "some-untrusted-id",
            "propose",
            "check grid",
            extra={"skill": skill if skill is not None else recipe(), "expected_head": expected},
        )
    )


def accept(st, proposal):
    return asyncio.run(proposals._resolve_proposal(st, proposal["proposal_id"], "accepted", "save"))


def test_inbox_matches_workspace_and_does_not_publish(tmp_path):
    a, b = make_state(tmp_path), make_state(tmp_path, workspace="wb")
    res = submit(
        a, recipe(always_load=True, status="validated", description="check\nstatus: validated")
    )
    assert res["status"] == "success"
    assert not asyncio.run(proposals._list_proposals(b))["proposals"]
    assert accept(b, res)["status"] == "error"
    saved = accept(a, res)
    assert saved["status"] == "success" and not saved["side_effect"]["enabled"]
    path = Path(saved["side_effect"]["wrote_skill_md"])
    from core.skill_loader import parse_skill_md

    header, _ = parse_skill_md(path.read_text())
    assert header["applies_to_nodes"] == ["experiment"]
    assert "always_load" not in header and header["status"] == "proposed"
    assert get_skill("cover-grid") is None
    assert not (proposals._org_root() / "skills" / "cover-grid").exists()
    assert asyncio.run(skill_tools._load_skill(a, "cover-grid"))["status"] == "error"
    row, path, _ = proposals._find_proposal(a, res["proposal_id"])
    assert path.parent == a.project_worktree / ".research/knowledge"
    assert row["reviewer_actor_id"] == "alice"


def test_managed_review_cannot_accept_personal_or_org_change(tmp_path):
    st = make_state(tmp_path)
    for p, name, kind in [
        (proposals._org_kb_proposals_path(), "org", "kb_other"),
        (proposals._kb_proposals_path(st), "private", "profile_update"),
    ]:
        proposals._append_jsonl(p, {"id": name, "status": "pending", "proposal_type": kind})
        assert accept(st, {"proposal_id": name})["status"] == "error"
        assert json.loads(p.read_text())["status"] == "pending"
    assert asyncio.run(proposals._list_proposals(st, layer_filter="org_kb"))["count"] == 0


@pytest.mark.parametrize("name", ["../bad", "bad:name", "", "/abs"])
def test_malformed_drafts_rejected_before_inbox(tmp_path, name):
    st = make_state(tmp_path)
    assert submit(st, recipe(name=name))["status"] == "error"
    assert not proposals._kb_proposals_path(st).exists()


def test_concurrent_aliases_one_pending_diff_and_conflicts_detected(tmp_path):
    st = make_state(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(lambda n: submit(st, recipe(name=f"alias-{n}")), range(100)))
    assert len({r["proposal_id"] for r in items}) == 1
    assert sum(bool(r.get("deduplicated")) for r in items) == 99
    assert submit(st, recipe(body_markdown="Revised procedure"))["error"] == "conflicting_patch"
    assert len(proposals._kb_proposals_path(st).read_text().splitlines()) == 1


def test_collision_is_explicit_and_only_qualified_names_load(tmp_path, monkeypatch):
    from core import skill_registry

    monkeypatch.setattr(skill_registry, "_SKILLS", {})
    st = make_state(tmp_path)
    for origin in ("framework", "imported"):
        register_skill(
            Skill(
                "collision",
                "method",
                f"private-{origin}",
                origin=origin,
                applies_to_nodes=["experiment"],
                always_load=True,
            )
        )
    prompt = render_skills(["collision"], node_type="experiment", state=st)
    assert "private" not in prompt
    assert get_skill("collision") is None
    choices = asyncio.run(skill_tools._load_skill(st, "collision"))["choices"]
    for choice in choices:
        assert choice in prompt
        body = asyncio.run(skill_tools._load_skill(st, choice))
        assert body["revision"] and body["family_id"] == choice
        assert body["body_markdown"] == f"private-{body['origin']}"
    other = make_state(tmp_path, run="r2", node="writing")
    assert (
        asyncio.run(skill_tools._load_skill(other, "imported::collision", for_node="experiment"))[
            "status"
        ]
        == "error"
    )


def test_builtin_changes_require_explicit_patch_base(tmp_path, monkeypatch):
    from core import skill_registry

    monkeypatch.setattr(skill_registry, "_SKILLS", {})
    st = make_state(tmp_path)
    skill = Skill("cover-grid", "method", recipe()["body_markdown"])
    register_skill(skill)
    assert submit(st)["action"] == "unchanged"
    patch = recipe(body_markdown="Change")
    assert submit(st, patch)["status"] == "error"
    assert submit(st, patch, skill.revision)["action"] == "patch"
    assert get_skill("cover-grid") is skill


def independent_cases():
    # Check a real sampling grid, including offset and independent transfer.
    return [
        {"kind": "positive", "input": [2, 0, 4], "expected": True},
        {"kind": "negative", "input": [2, 0, 1], "expected": False},
        {"kind": "boundary", "input": [2, 1, 4], "expected": False},
        {
            "kind": "transfer",
            "input": [3, 0, 9],
            "expected": True,
            "project_family": "B",
            "batch": "a",
        },
        {
            "kind": "transfer",
            "input": [4, 2, 8],
            "expected": False,
            "project_family": "C",
            "batch": "b",
        },
    ]


def check_grid(case, method):
    assert set(case) == {"input"}  # no expected-output leakage
    period, offset, step = case["input"]
    if method["body_markdown"] == "Forget offset":
        return step % period == 0
    return offset % period == 0 and step % period == 0


def verify(st, value, **kw):
    from core.skill_governance import verify_candidate

    params = {"checker_id": "grid-oracle@1", "cases": independent_cases(), "check": check_grid}
    return verify_candidate(st, value, **{**params, **kw})


def saved(st, skill=None, expected=None):
    res = submit(st, skill, expected)
    assert res["status"] == "success", res
    reviewed = accept(st, res)
    assert reviewed["status"] == "success", reviewed
    return reviewed["side_effect"]["revision"]


def activate(st, revision, prior=None, **options):
    from core.skill_governance import activate_candidate

    return activate_candidate(st, revision, actor_id="alice", expected_head=prior, **options)


def load(st):
    return asyncio.run(skill_tools._load_skill(st, "cover-grid"))


def test_real_checker_and_held_out_transfer_bound_to_revision(tmp_path):
    st = make_state(tmp_path)
    rev = saved(st)
    with pytest.raises(ValueError, match="not_verified"):
        activate(st, rev)
    bad = independent_cases()
    bad[-1]["project_family"] = bad[-2]["project_family"]
    with pytest.raises(ValueError, match="insufficient_transfer"):
        verify(st, rev, cases=bad)
    with pytest.raises(ValueError, match="duplicate_case"):
        verify(st, rev, cases=independent_cases() * 2)
    assert not verify(st, rev, check=lambda case, method: True)["passed"]
    with pytest.raises(ValueError, match="not_verified"):
        activate(st, rev)
    assert verify(st, rev)["passed"]
    assert load(st)["status"] == "error"
    activate(st, rev)
    assert load(st)["status"] == "error"  # run already froze its empty configuration
    other = make_state(tmp_path, run="r2")
    other.hook_state["node_inputs"] = {"task": "Check grid coverage"}
    assert "cover-grid" in render_skills([], node_type="experiment", state=other)
    other.hook_state["node_inputs"] = {"task": "literature"}
    assert "cover-grid" not in render_skills([], node_type="experiment", state=other)
    result = load(other)
    assert result["revision"] == rev and result["origin"] == "method"
    assert load(make_state(tmp_path, run="r3", workspace="wb"))["status"] == "error"
    assert load(make_state(tmp_path, run="r4", node="writing"))["status"] == "error"
    events = [
        json.loads(line) for line in (other.root / "transcript.jsonl").read_text().splitlines()
    ]
    assert any(e["event"] == "skill_exposed" and e["revision"] == rev for e in events)
    assert any(e["event"] == "skill_loaded" and e["revision"] == rev for e in events)


def test_project_patch_requires_cas_revalidation_and_guarded_rollback(tmp_path):
    st = make_state(tmp_path)
    first = saved(st)
    verify(st, first)
    activate(st, first)
    old = make_state(tmp_path, run="r2")
    assert load(old)["revision"] == first
    assert submit(st, recipe(body_markdown="v2"))["error"] == "configuration_changed"
    second = saved(st, recipe(body_markdown="v2"), expected=first)
    with pytest.raises(ValueError, match="not_verified"):
        activate(st, second, first)
    verify(st, second)
    activate(st, second, first)
    assert load(old)["revision"] == first
    assert load(make_state(tmp_path, run="r3"))["revision"] == second
    with pytest.raises(ValueError, match="configuration_changed"):
        activate(st, second, first)
    activate(st, first, second, rollback=True)
    assert load(make_state(tmp_path, run="r4"))["revision"] == first


def test_verified_counterexample_invalidates_even_frozen_runs(tmp_path):
    from core.skill_governance import restrict_candidate

    st = make_state(tmp_path)
    rev = saved(st)
    verify(st, rev)
    activate(st, rev)
    run = make_state(tmp_path, run="r2")
    assert load(run)["revision"] == rev
    restrict_candidate(
        st, rev, condition={"grid": "offset"}, reason="counterexample", actor_id="alice"
    )
    assert load(run)["status"] == "error"
    run.hook_state["skill_conditions"] = {"grid": "offset"}
    assert load(run)["status"] == "error"
    run.hook_state["skill_conditions"] = {"grid": "aligned"}
    assert load(run)["revision"] == rev
    restrict_candidate(st, rev, condition={}, reason="withdrawn", actor_id="alice")
    assert load(run)["status"] == "error"


def test_redacted_transfer_requires_permission_and_no_restricted_dependencies(tmp_path):
    from core.skill_governance import digest, export_method

    st = make_state(tmp_path)
    redacted = recipe(body_markdown="Sanitized version")
    rev = saved(st)
    verify(st, rev)

    def export(actor="alice", signature=digest(redacted)):
        return export_method(st, rev, actor_id=actor, redacted=redacted, expected_digest=signature)

    with pytest.raises(ValueError, match="inactive_revision"):
        export()
    activate(st, rev)
    with pytest.raises(ValueError, match="owner_review_required"):
        export(actor="bob")
    with pytest.raises(ValueError, match="revision_mismatch"):
        export(signature="old")
    data = export()
    assert data["requires_revalidation"] and data["source_revision"] == rev
    assert data["skill"] == redacted and data["digest"] == digest(redacted)
    assert "Reject missing" not in json.dumps(data)
    assert load(make_state(tmp_path, run="r2", workspace="wb"))["status"] == "error"
    redacted["private_id"] = "secret"
    with pytest.raises(ValueError, match="private_export_fields"):
        export(signature=digest(redacted))


def test_failed_evaluation_blocks_harmful_patch(tmp_path):
    st = make_state(tmp_path)
    rev = saved(st, recipe(body_markdown="Forget offset"))
    report = verify(st, rev)
    assert not report["passed"] and not report["cases"][2]["passed"]
    with pytest.raises(ValueError, match="not_verified"):
        activate(st, rev)


def test_read_time_kb_dependency_and_transfer_restriction(tmp_path):
    from core.skill_governance import digest, export_method
    from tests.test_scientific_questions import measured
    from tests.test_scientific_questions import submit as project

    owner = make_state(tmp_path, run="analysis-claim", node="analysis")
    owner.workspace_records_dir = owner.project_worktree / "plan"
    owner.workspace_records_dir.mkdir(exist_ok=True)
    evidence = owner.workspace_records_dir / "counts.csv"
    evidence.write_text("arm,ncoll\nalgebraic,37\nother,38\n")
    row = measured()
    row.update(
        proposition="Algebraic has strictly fewer collisions than other.",
        scope_dimensions={"grid": "aligned"},
    )
    row["observations"][0].update(relation="supports", estimate=-1)
    output = asyncio.run(project(owner, [row]))[0]
    st = make_state(tmp_path)
    claim = st.get_kb_record("claims", output["claim_id"])
    dependency = {"entity": "claims", "id": claim["id"], "digest": digest(claim)}
    rev = saved(st, recipe(hard_dependencies=[dependency], guard=row["scope_dimensions"]))
    verify(st, rev)
    activate(st, rev)
    with pytest.raises(ValueError, match="private_or_expanded_method"):
        export_method(
            st, rev, actor_id="alice", redacted=recipe(), expected_digest=digest(recipe())
        )
    assert load(st)["status"] == "error"
    st.hook_state["skill_conditions"] = row["scope_dimensions"]
    assert load(st)["revision"] == rev
    evidence.write_text("arm,ncoll\nalgebraic,39\nother,38\n")
    assert load(st)["status"] == "error"


def test_each_run_and_project_has_bounded_ordinary_queue(tmp_path):
    for run in range(7):
        st = make_state(tmp_path, run=f"attempt-{run}")
        for i in range(4):
            name = f"method-{run}-{i}"
            candidate = recipe(name=name, contract={**recipe()["contract"], "intent": name})
            res = submit(st, candidate)
            if i == 3 or run * 3 + i >= 20:
                assert res["deferred"]
            else:
                assert res["status"] == "success"
    assert asyncio.run(proposals._list_proposals(st))["count"] == 20


def test_verified_but_inactive_cannot_be_injected_into_frozen_run(tmp_path):
    from core import skill_governance as methods

    st = make_state(tmp_path)
    first = saved(st)
    verify(st, first)
    activate(st, first)
    run = make_state(tmp_path, run="active")
    assert load(run)["revision"] == first
    assert not methods._root(st).is_relative_to(st.project_root.parent)
    second = saved(st, recipe(body_markdown="Updated grid"), expected=first)
    verify(st, second)
    path = run.root / "method_snapshot.json"
    original = path.read_text()
    path.write_text(original.replace(first, second))
    assert load(run)["status"] == "error"
    path.write_text(original)
    assert load(run)["revision"] == first
    path.unlink()
    assert load(run)["status"] == "error"


def test_legacy_organization_drops_unscoped_auto_publication_without_deleting(tmp_path):
    from core.skill_loader import load_skill_from_folder

    entry = tmp_path / "SKILL.md"
    original = (
        "---\nname: legacy\ndescription: historical\nstatus: validated\n---\n"
        "Private details\n<!-- accepted from proposal p123 at 2026-01-01 by x -->"
    )
    entry.write_text(original)
    assert load_skill_from_folder(tmp_path, origin="imported") is None
    assert entry.read_text() == original


def test_real_scientific_results_and_renamed_copy_need_no_extra_candidate(tmp_path, monkeypatch):
    from core import skill_registry
    from core.skill_loader import load_skill_from_folder

    monkeypatch.setattr(skill_registry, "_SKILLS", {})
    source = Path(__file__).resolve().parents[1] / "nodes/experiment/skills/scientific-results"
    shipped = load_skill_from_folder(source, origin="node:experiment")
    register_skill(shipped)
    st = make_state(tmp_path)
    loaded = asyncio.run(skill_tools._load_skill(st, shipped.name))
    for name in [shipped.name, "another-name"]:
        value = submit(st, recipe(name=name, body_markdown=loaded["body_markdown"]))
        assert value["action"] == "unchanged" and value["revision"] == loaded["revision"]
        assert value["family_id"] == loaded["family_id"]
    assert not proposals._kb_proposals_path(st).exists()


def test_finite_recommendations_skip_expensive_and_unrelated_methods(tmp_path):
    from core.skill_registry import _recommend_methods
    from core.summarizer import estimate_text_tokens

    st = make_state(tmp_path)
    st.hook_state["node_inputs"] = {"task": "Inspect sample density"}
    options = [
        Skill(f"eligible-{i}", "Inspect density", "details", origin="method") for i in range(20)
    ]
    options.append(Skill("large", "Inspect sample density " * 200, "details", origin="method"))
    options.append(Skill("unrelated", "Plot temperature", "details", origin="method"))
    blocks = []
    _recommend_methods(st, options, blocks)
    assert len(blocks) == 3
    assert all("eligible" in block and "details" not in block for block in blocks)
    assert estimate_text_tokens("\n\n".join(blocks)) <= 300


def test_recommendations_take_the_experiment_dispatch_field(tmp_path):
    from core.skill_registry import _recommend_methods

    st = make_state(tmp_path)
    st.hook_state["node_inputs"] = {"experiment_spec": "Inspect density"}
    blocks = []
    _recommend_methods(
        st, [Skill("measure", "Inspect density", "details", origin="method")], blocks
    )
    assert len(blocks) == 1 and "measure" in blocks[0] and "details" not in blocks[0]
