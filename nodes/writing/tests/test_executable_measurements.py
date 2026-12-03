import asyncio
import json
from pathlib import Path

from core.state import State
from nodes.writing.tools.w_measurements import _run_measurements, measurement_status
from nodes.writing.tools.w_common import manuscript_dir, paper_dir


def test_printed_uncertainty_follows_the_estimator_and_exposes_old_literal_bounds(tmp_path):
    from nodes.writing.tools.w_render import _render_manuscript
    project = tmp_path / "study"
    project.mkdir()
    state = State(run_id="author", node_type="research", root=tmp_path / "runs/author",
                  project_id="study", project_worktree=project)
    source = project / "samples"
    source.write_text("1.004 1.252 1.476")
    script = """import json,sys
from pathlib import Path
lo,mean,hi=map(float,Path(sys.argv[1]).read_text().split())
row=dict(value=mean,unit='s',population='acquired runs',definition='median time',
         digits=2,ci95=[lo,hi])
Path(sys.argv[-1],'results.json').write_text(json.dumps({'time':row}))
"""
    article = r"""\documentclass{article}
\input{measured/acq/values.tex}
\newcommand{\rangeof}[1]{\StudyInterval{acq.#1}}
\begin{document}
\begin{abstract}Time \StudyValue{acq.time} times longer (0.62--0.89).
The current interval is \rangeof{time}. A rounded copy is \StudyValue{acq.time} (1.00--1.48).
\end{abstract}\end{document}"""
    recipe = {"group": "acq", "source": script, "inputs": ["samples"]}
    rendered = asyncio.run(_render_manuscript(state, main_tex_source=article, analysis=recipe))
    assert rendered["status"] == "success", rendered
    differences = rendered["measurement_trace"]["literal_interval_differences"]
    assert len(differences) == 1 and differences[0]["line"] == 5
    assert differences[0]["printed"] == ["0.62", "0.89"] and differences[0]["recorded"] == [1.004, 1.476]
    assert any(d["check"] == "printed_estimate_intervals" and not d["blocking"] for d in rendered["diagnostics"])
    assert "1.00–1.48" in (paper_dir(state) / "pages.txt").read_text()
    source.write_text("1.263 1.8 2.173")
    revision = asyncio.run(_render_manuscript(state, analysis=recipe))
    assert revision["pdf_sha256"] != rendered["pdf_sha256"]
    assert "1.26–2.17" in (paper_dir(state) / "pages.txt").read_text()
    assert len(revision["measurement_trace"]["literal_interval_differences"]) == 2


def test_real_saved_producer_round_trip_and_drift(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    state = State(run_id="owner", node_type="research", root=tmp_path / "runs/owner",
                  project_id="study", project_worktree=project)
    inputs = project / "sources/sample.txt"
    inputs.parent.mkdir()
    inputs.write_text("4 5 6")
    program = paper_dir(state) / "analysis/mean.py"
    program.parent.mkdir(parents=True)
    program.write_text("import sys,json\nfrom pathlib import Path\n"
        "xs=list(map(int,Path(sys.argv[1]).read_text().split()))\n"
        "q={'mean':{'value':sum(xs)/len(xs),'unit':'s','population':'all observations','definition':'arithmetic mean','digits':2}}\n"
        "Path(sys.argv[-1],'results.json').write_text(json.dumps(q))\n")
    def run():
        return asyncio.run(_run_measurements(state, "timing", str(program), [str(inputs)]))
    first = run()
    assert first["status"] == "success", first
    macros = manuscript_dir(state) / first["manuscript_input"]
    assert "endcsname{5.00}" in macros.read_text()
    assert not measurement_status(state)["groups"]["timing"]["changed_or_missing"]
    # A fresh author can recover the real project after an interrupted run without a checkpoint.
    next_author = State(run_id="reopened", node_type="research", root=tmp_path / "runs/reopened",
                        project_id="study", project_worktree=project)
    assert not measurement_status(next_author)["groups"]
    resumed = asyncio.run(_run_measurements(next_author, "timing"))
    assert resumed["status"] == "success" and resumed["quantities"]["mean"]["value"] == 5
    inputs.write_text("10 20")
    rejected = asyncio.run(_run_measurements(next_author, "timing"))
    assert rejected["status"] == "error" and "sources/sample.txt" in rejected["error"]
    assert "endcsname{5.00}" in macros.read_text()

    assert measurement_status(state)["groups"]["timing"]["changed_or_missing"] == ["sources/sample.txt"]
    second = run()
    assert second["receipt"]["build_sha256"] != first["receipt"]["build_sha256"]
    assert "endcsname{15.00}" in macros.read_text()
    manifest = json.loads((project / second["receipt"]["manifest"]).read_text())
    assert manifest["files"]["sources/sample.txt"] == second["receipt"]["files"]["sources/sample.txt"]


def test_inline_measured_producer_is_delivered_as_an_exact_program(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    state = State(run_id="owner", node_type="research", root=tmp_path / "runs/owner",
                  project_id="study", project_worktree=project)
    data = project / "observations"
    data.write_text("13")
    script = ("import json,sys\nfrom pathlib import Path\n"
              "n=int(Path(sys.argv[1]).read_text())\n"
              "Path(sys.argv[-1], 'results.json').write_text(json.dumps({'n':dict(value=n,unit='items',"
              "population='inventory',definition='recorded count')}))\n")
    r = asyncio.run(_run_measurements(state, "counts", inputs=[str(data)], source=script))
    assert r["status"] == "success", r
    assert (project / r["receipt"]["program"]).read_text() == script
    assert r["quantities"]["n"]["value"] == 13


def test_multiline_program_and_record_format_failure_preserve_original(tmp_path):
    project = tmp_path / "study"
    project.mkdir()
    state = State(run_id="author", node_type="research", root=tmp_path / "run",
                  project_id="study", project_worktree=project)
    original = b'{"v":3}\n{"v":4}\nnot-json\n'
    data = project / "observations.jsonl"
    data.write_bytes(original)
    script = "import sys,json\nfrom pathlib import Path\njson.loads(Path(sys.argv[1]).read_bytes())\n"
    result = asyncio.run(_run_measurements(state, "observations", inputs=[str(data)], program=script))
    assert result["status"] == "error" and result["returncode"] != 0
    assert (project / result["producer_path"]).read_text() == script
    assert data.read_bytes() == original
    assert result["original_input_shapes"] == [{
        "input": "observations.jsonl", "complete_scan": True, "valid_single_document": False,
        "independently_parseable_lines": 2, "nonparseable_lines": 1,
        "first_nonparseable_line_numbers": [3]}]
    assert not measurement_status(state)["groups"]


def test_raw_change_reopens_claim_and_rebuttal_and_finds_all_linked_passages(tmp_path):
    from core.research_workspace import remember, read_workspace
    from shared.tools.research import _address_issue
    project = tmp_path / "project"
    project.mkdir()
    state = State(run_id="owner", node_type="research", root=tmp_path / "runs/owner",
                  project_id="study", project_worktree=project)
    data = project / "rows.csv"
    data.write_text("4\n8\n")
    script = ("import json,sys\nfrom pathlib import Path\n"
              "v=len(Path(sys.argv[1]).read_text().splitlines())\n"
              "Path(sys.argv[-1],'results.json').write_text(json.dumps({'n':dict(value=v,unit='rows',"
              "population='all',definition='row count')}))\n")
    built = asyncio.run(_run_measurements(state, "counts", inputs=["rows.csv"], source=script))
    assert built["status"] == "success", built
    mdir = manuscript_dir(state)
    (mdir / "main.tex").write_text(r"""\documentclass{article}
\begin{document}
\begin{abstract}Both observations survive.\label{claim:coverage}\end{abstract}
\section{Results}Both rows have recorded values.\label{claim:coverage}
% \label{claim:fake}
\end{document}""")
    remember(state, key="coverage", kind="claim", text="Both observations survive", measurement_groups=["counts"])
    remember(state, key="drop", kind="issue", text="Consider dropping the second observation")
    response = asyncio.run(_address_issue(state, ["counts"], issue_key="drop", reasoning="Both rows are present",
                                         disposition="rebutted", manuscript_paths=["paper/manuscript/main.tex"]))
    assert response["status"] == "success", response
    disputed = dict(issue_key="drop", reasoning="Check the reported population", disposition="rebutted",
                    quantity_keys=["counts.n"], manuscript_paths=["paper/manuscript/main.tex"])
    first = asyncio.run(_address_issue(state, **disputed))
    assert first["quantities"]["counts.n"]["result"]["value"] == 2
    assert first["missing_manuscript_uses"] == ["counts.n"]
    path = mdir / "main.tex"
    path.write_text(path.read_text().replace("Both rows", r"All \StudyValue{counts.n} rows"))
    final = measurement_status(state, targets=True)["reviewed_quantities"]["response:drop"]
    assert final["counts.n"]["manuscript_uses"][0]["kind"] == "result_or_interpretation"
    def links():
        return [r for p in measurement_status(state, targets=True)["passages"] for r in p["reasoning_claims"]]
    current = links()
    assert len(current) >= 2 and all(r["key"] == "coverage" and not r["needs_reassessment"] for r in current)
    assert all(any(e["path"] == "rows.csv" for e in r["evidence"]) for r in current)
    data.write_text("4\n")
    assert read_workspace(state)["issue_states"]["drop"] == "needs_reassessment"
    assert "observation_error" in measurement_status(state, targets=True)["reviewed_quantities"]["response:drop"]
    assert all(r["needs_reassessment"] for r in links())


def test_single_author_build_has_same_raw_value_in_pdf_table_and_source_trace(tmp_path):
    import zipfile
    from nodes.writing.tools.w_render import _render_manuscript
    from nodes.writing.tools.w_deliver import _source_bundle
    project = tmp_path / "study"
    project.mkdir()
    state = State(run_id="author", node_type="research", root=tmp_path / "runs/author",
                  project_id="study", project_worktree=project)
    (project / "observations.txt").write_text("7\n")
    (project / "extra.txt").write_text("8\n")
    article = r"""\documentclass{article}
\input{measured/counts/values.tex}
\begin{document}
\begin{abstract}The measured sum is \StudyValue{counts.total}.\end{abstract}
\begin{tabular}{lr}Total & \StudyValue{counts.total}\end{tabular}
\end{document}"""
    analysis = {"group": "counts", "inputs": ["observations.txt"],
                "source": "import sys,json\nfrom pathlib import Path\n"
                    "first=Path(sys.argv[1])\n"
                    "v=int(first.read_text()) + int(first.with_name('extra.txt').read_text())\n"
                    "Path(sys.argv[-1],'results.json').write_text(json.dumps({'total':dict(value=v,"
                    "unit='counts',population='all recorded observations',definition='sum')}))\n"}
    undeclared = asyncio.run(_run_measurements(state, **analysis))
    assert undeclared["status"] == "error" and "dependencies" in undeclared["input_help"]
    assert not measurement_status(state)["groups"]
    analysis["dependencies"] = ["extra.txt"]
    render = asyncio.run(_render_manuscript(state, main_tex_source=article, analysis=analysis))
    assert render["status"] == "success", render
    assert (paper_dir(state) / "pages.txt").read_text().count("15") >= 2
    trace = render["measurement_trace"]
    assert trace["pdf_sha256"] == render["pdf_sha256"] and trace["source_revision"] == render["source_revision"]
    assert trace["passage_coverage"]["with_current_declared_binding"] >= 2
    bundle = _source_bundle(state, render["source_manifest"], trace)
    with zipfile.ZipFile(bundle) as archive:
        assert json.loads(archive.read("research/claim-trace.json")) == trace
        import subprocess, sys
        archive.extractall(tmp_path / "exported")
        manifest = json.loads(archive.read("research/manifest.json"))
    assert all("values.tex" not in p["location"]["path"] for p in trace["passages"])
    assert trace["groups"]["counts"]["inputs"] == ["observations.txt"]
    script = tmp_path / "exported" / manifest["replay_program"]
    target = tmp_path / "new-results"
    inputs = project / "observations.txt"
    subprocess.run([sys.executable, script, "counts", inputs, project / "extra.txt", "--output", target], check=True)
    assert json.loads((target / "results.json").read_text())["total"]["value"] == 15
    inputs.write_text("7\n9\n")
    wrong = tmp_path / "changed-results"
    failed = subprocess.run([sys.executable, script, "counts", inputs, project / "extra.txt", "--output", wrong], capture_output=True)
    assert failed.returncode and b"does not match original" in failed.stderr and not wrong.exists()



def test_comparison_is_checked_against_named_inputs_and_printed_in_final_prose(tmp_path):
    from nodes.writing.tools.w_render import _render_manuscript
    project = tmp_path / "study"
    project.mkdir()
    state = State(run_id="author", node_type="research", root=tmp_path / "runs/author",
                  project_id="study", project_worktree=project)
    (project / "times").write_text("8 2")
    script = """import json,sys
from pathlib import Path
before,after = map(float, Path(sys.argv[1]).read_text().split())
def entry(x, label):
    return dict(value=x,unit='s',population=label,definition='observed elapsed time')
rows = {'before':entry(before,'control'), 'after':entry(after,'treated'),
        'change':dict(value=(after/before-1)*100, digits=1, unit='%', population='treated vs control',
                      definition='signed change', comparison=dict(operation='percent_change',observed='after',reference='before'))}
Path(sys.argv[-1], 'results.json').write_text(json.dumps(rows))
"""
    article = r"""\documentclass{article}
\input{measured/times/values.tex}
\newcommand{\change}[1]{\StudyComparison{times.#1}}
\begin{document}
\begin{abstract}Median runtime was \change{change}.\end{abstract}
\end{document}"""
    result = asyncio.run(_render_manuscript(state, main_tex_source=article,
                         analysis={"group": "times", "source": script, "inputs": ["times"]}))
    assert result["status"] == "success", result
    assert "75.0% below the reference" in (paper_dir(state) / "pages.txt").read_text()
    change = result["measurement_trace"]["cited_estimates"]["times.change"]
    assert change["operands"]["reference"]["value"] == 8
    assert any(loc["kind"] == "abstract" for loc in change["manuscript_uses"])
    wrong = script.replace("(after/before-1)*100", "(before/after-1)*100")
    rejected = asyncio.run(_run_measurements(state, "times", source=wrong, inputs=["times"]))
    assert rejected["status"] == "error" and "-75.0" in rejected["error"]
    assert measurement_status(state, targets=True)["cited_estimates"]["times.change"]["result"]["value"] == -75
    invalid = script.replace("Path(sys.argv[-1]", """
rows["change"]["comparison"]["observed"] = after
rows["other"] = dict(rows["change"], comparison=dict(operation="ratio", observed="after", reference="missing"))
Path(sys.argv[-1]""")
    rejected = asyncio.run(_run_measurements(state, "times", source=invalid, inputs=["times"]))
    assert rejected["status"] == "error"
    assert "change: observed=" in rejected["error"] and "other: observed=" in rejected["error"]
    assert "missing" in rejected["error"] and "its own quantity" in rejected["error"]
    assert measurement_status(state, targets=True)["cited_estimates"]["times.change"]["result"]["value"] == -75


def test_nonzero_estimates_survive_typesetting_and_real_revision_compares_definitions(tmp_path):
    import hashlib
    from nodes.writing.tools.w_measurements import manuscript_measurement_trace
    from nodes.writing.tools.w_render import _render_manuscript
    project = tmp_path / "study"
    project.mkdir()
    state = State(run_id="author", node_type="research", root=tmp_path / "run",
                  project_id="study", project_worktree=project)
    (project / "measurement").write_text("0.0000013")
    article = r"""\documentclass{article}
\input{measured/g/values.tex}
\begin{document}\begin{abstract}Estimated fraction \StudyValue{g.x}.\end{abstract}\end{document}"""
    script = ("import json,sys\nfrom pathlib import Path\n"
              "v=float(Path(sys.argv[1]).read_text())\n"
              "Path(sys.argv[-1], 'results.json').write_text(json.dumps({'x':dict(value=v,unit='1',"
              "digits=2,population='pairs',definition='paired rate')}))\n")
    analysis = {"source": script, "group": "g", "inputs": ["measurement"]}
    render = asyncio.run(_render_manuscript(state, main_tex_source=article, analysis=analysis))
    assert render["status"] == "success"
    assert "0.0000013" in (paper_dir(state) / "pages.txt").read_text()
    index = {"estimates": render["measurement_trace"]["cited_estimates"]}
    raw = json.dumps(index,sort_keys=True).encode()
    rel = "review_snapshots/s/estimates-" + hashlib.sha256(raw).hexdigest() + ".json"
    frozen = paper_dir(state) / rel
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(raw)
    state.hook_state["last_reviewed_estimates"] = {"path":rel,"critique":"actual-subject-id","reviewed_pdf":render["pdf_sha256"]}
    assert manuscript_measurement_trace(state,render)["changes_since_review"]["changed"] == {}
    analysis["source"] = script.replace("paired rate","rate among all observations")
    (project / "measurement").write_text("0.0000025")
    changed = asyncio.run(_render_manuscript(state, analysis=analysis))
    delta = changed["measurement_trace"]["changes_since_review"]["changed"]["g.x"]
    assert delta["reviewed"]["result"]["definition"] == "paired rate"
    assert delta["current"]["result"]["value"] == 0.0000025
    assert delta["current"]["manuscript_uses"]
    frozen.write_text("{}")
    trace = manuscript_measurement_trace(state,changed)
    assert trace["cited_estimates"]["g.x"]["result"]["value"] == 0.0000025
    assert trace["changes_since_review"]["observation_error"]


def test_correcting_an_operand_locates_nested_printed_contrasts_and_their_reviewed_inputs(tmp_path):
    from core.agent_loop import _persist_messages_checkpoint
    from core.llm import LLMMessage
    from core.research_workspace import remember
    from nodes.writing.tools.w_claims import read_claim_context
    from nodes.writing.tools.w_measurements import manuscript_measurement_trace
    from nodes.writing.tools.w_render import _render_manuscript
    from shared.tools.research import _address_issue

    project = tmp_path / "study"
    project.mkdir()
    runs = project / ".research/runtime/runs"
    state = State(run_id="author", node_type="research", root=runs / "author",
                  project_id="study", project_worktree=project)
    data = project / "observations"
    data.write_text("2 4")
    recipe = """import sys, json
from pathlib import Path
a, b = map(int, Path(sys.argv[1]).read_text().split())
rows = {name:dict(value=v,unit='1',definition='observed level',population=name)
        for name,v in [('a',a),('b',b),('control',1)]}
for name, num, den in [('inner','a','b'),('outer','inner','control')]:
    rows[name] = dict(value=rows[num]['value']/rows[den]['value'],unit='1',definition='relative level',
                      population=name,comparison=dict(observed=num,reference=den,operation='ratio'))
Path(sys.argv[-1],'results.json').write_text(json.dumps(rows))
"""
    article = r"""\documentclass{article}
\input{measured/g/values.tex}
\begin{document}
\begin{abstract}The normalized level was \StudyComparison{g.outer}.\end{abstract}
\begin{table}\caption{Normalized level \StudyValue{g.outer}.}\end{table}
\end{document}"""
    analysis = {"group": "g", "inputs": ["observations"], "source": recipe}
    rendered = asyncio.run(_render_manuscript(state, main_tex_source=article, analysis=analysis))
    assert rendered["status"] == "success", rendered
    snapshot = rendered["measurement_trace"]["cited_estimates"]
    assert snapshot["g.outer"]["indirect_operands"]["a"]["value"] == 2
    remember(state, key="recalculation:input", kind="issue", text="Check the primary reading",
             quantity_keys=["g.a"], evidence_paths=["observations"])
    _persist_messages_checkpoint(state, [LLMMessage(role="user", content="Examine the measurements")], turn=1)
    analyst = State(run_id="analyst", node_type="analysis", root=runs / "analyst",
                    project_id="study", project_worktree=project)
    reading = read_claim_context(analyst, issue_key="recalculation:input")
    assert not reading["reading_errors"] and "2 4" in reading["evidence"][0]["content"]
    assert len(reading["affected_passages"]) >= 2
    assert reading["targets"][0]["id"] == reading["affected_passages"][0]["target"]
    answer = asyncio.run(_address_issue(state, issue_key="recalculation:input", disposition="rebutted",
                                        reasoning="The measurement agrees", quantity_keys=["g.a"]))
    assert answer["missing_manuscript_uses"] == []
    source = answer["quantities"]["g.a"]
    assert source["manuscript_uses"] == []
    uses = source["dependent_manuscript_uses"]
    assert len(uses) >= 2 and all(use["cited_comparisons"] == ["g.outer"] for use in uses)
    trace = measurement_status(state, targets=True)
    assert trace["recalculations"]["recalculation:input"]["manuscript_and_figure_locations"] == [
        use["location"] for use in uses]

    import hashlib
    raw = json.dumps({"estimates": snapshot}, sort_keys=True).encode()
    relative = Path("review_snapshots") / ("estimates-" + hashlib.sha256(raw).hexdigest() + ".json")
    frozen = paper_dir(state) / relative
    frozen.parent.mkdir(exist_ok=True)
    frozen.write_bytes(raw)
    state.hook_state["last_reviewed_estimates"] = {"path": str(relative), "critique": "test",
                                                   "reviewed_pdf": rendered["pdf_sha256"]}
    data.write_text("3 6")
    revision = asyncio.run(_render_manuscript(state, analysis=analysis))
    changed = manuscript_measurement_trace(state, revision)["changes_since_review"]["changed"]["g.outer"]
    assert changed["reviewed"]["result"] == changed["current"]["result"]
    assert changed["reviewed"]["operands"] == changed["current"]["operands"]
    assert changed["current"]["indirect_operands"]["a"]["value"] == 3


def test_independent_analysis_finds_equal_number_with_wrong_unit_and_reopens_on_revision(tmp_path):
    import zipfile
    from core.research_workspace import read_workspace
    from nodes.writing.tools.w_crosscheck import _crosscheck_measurements
    from nodes.writing.tools.w_render import _render_manuscript
    from nodes.writing.tools.w_deliver import _source_bundle
    project = tmp_path / "project"
    project.mkdir()
    raw = project / "observations.txt"
    raw.write_text("30 90")
    def actor(role):
        return State(run_id=role, node_type=role, root=tmp_path / "runs" / role,
                     project_id="study", project_worktree=project)
    author, analyst = actor("writing"), actor("analysis")
    def program(unit, formula):
        return ("import sys,json\nfrom pathlib import Path\n"
                "xs=list(map(float,Path(sys.argv[1]).read_text().split()))\n"
                f"v={formula}\nrow=dict(value=v,unit={unit!r},population='both observations',definition='mean conductance')\n"
                "Path(sys.argv[-1],'results.json').write_text(json.dumps({'duration':row}))\n")
    bad = program("MS", "sum(xs)/len(xs)")
    original = asyncio.run(_run_measurements(author, "clock", inputs=[str(raw)], source=bad))
    assert original["status"] == "success", original
    actual = program("mS", "(xs[0]+xs[1])/2")
    check = asyncio.run(_crosscheck_measurements(analyst, "clock", actual))
    assert check["status"] == "success", check
    assert check["source"].startswith("plan/analysis/crosschecks/clock/")
    assert check["comparison"]["duration"]["differences"] == ["unit"]
    assert read_workspace(author)["records"][check["issue_key"]]["needs_reassessment"] is False
    source = (r"\documentclass{article}\input{measured/clock/values.tex}\begin{document}"
              r"\begin{abstract}Mean conductance was \StudyValue{clock.duration} "
              r"\StudyUnit{clock.duration}.\end{abstract}\end{document}")
    rendered = asyncio.run(_render_manuscript(author, main_tex_source=source))
    assert rendered["status"] == "success", rendered
    trace = rendered["measurement_trace"]
    assert check["issue_key"] in trace["recalculations"]
    with zipfile.ZipFile(_source_bundle(author, rendered["source_manifest"], trace)) as archive:
        report = json.loads(archive.read("research/" + check["record"]))
        assert archive.read("research/" + report["source"]).decode() == actual
        assert report["inputs"] == ["observations.txt"]
    assert asyncio.run(_crosscheck_measurements(analyst, "clock", bad))["status"] == "error"
    assert original["receipt"]["build_sha256"] == measurement_status(author)["groups"]["clock"]["build_sha256"]
    revision = asyncio.run(_run_measurements(author, "clock", inputs=[str(raw)], program=check["source"]))
    assert revision["status"] == "success", revision
    assert revision["receipt"]["program"] == check["source"]
    assert read_workspace(author)["records"][check["issue_key"]]["needs_reassessment"]
    macros = (manuscript_dir(author) / revision["manuscript_input"]).read_text()
    assert r"studyunit@clock.duration\endcsname{\mbox{mS}}" in macros


def test_dataset_directory_is_one_argument_in_writer_analyst_and_delivered_replay(tmp_path):
    import subprocess
    import sys
    import zipfile
    from nodes.writing.tools.w_crosscheck import _crosscheck_measurements
    from nodes.writing.tools.w_render import _render_manuscript
    from nodes.writing.tools.w_deliver import _source_bundle

    project = tmp_path / "project"
    data = project / "sources/records.zip.extracted"
    (data / "replicate").mkdir(parents=True)
    (data / "first.csv").write_text("2\n")
    (data / "replicate/second.csv").write_text("6\n")
    def actor(role):
        return State(run_id=role, node_type=role, root=tmp_path / "runs" / role,
                     project_id="directory-study", project_worktree=project)
    author, analyst = actor("writing"), actor("analysis")
    source = ("from pathlib import Path\nimport json,sys\n"
              "v=sum(int(p.read_text()) for p in Path(sys.argv[1]).rglob('*.csv'))\n"
              "q={'total':dict(value=v,unit='counts',population='both records',definition='sum')}\n"
              "Path(sys.argv[2],'results.json').write_text(json.dumps(q))\n")
    build = asyncio.run(_run_measurements(author, "totals", inputs=[str(data)], source=source))
    assert build["status"] == "success", build
    assert build["receipt"]["input_trees"]["sources/records.zip.extracted"] == ["first.csv", "replicate/second.csv"]
    separate = source.replace("sum(int(p.read_text()) for p in Path(sys.argv[1]).rglob('*.csv'))",
                              "int((Path(sys.argv[1])/'first.csv').read_text())+int((Path(sys.argv[1])/'replicate/second.csv').read_text())")
    verification = asyncio.run(_crosscheck_measurements(analyst, "totals", separate))
    assert verification["status"] == "success", verification
    assert verification["comparison"]["total"]["differences"] == []
    tex = (r"\documentclass{article}\input{measured/totals/values.tex}\begin{document}"
           r"The total is \StudyValue{totals.total}.\end{document}")
    render = asyncio.run(_render_manuscript(author, main_tex_source=tex))
    assert render["status"] == "success", render
    exported = tmp_path / "exported"
    with zipfile.ZipFile(_source_bundle(author, render["source_manifest"], render["measurement_trace"])) as archive:
        archive.extractall(exported)
    replay = [sys.executable, exported / "research/replay_measurement.py", "totals", data, "--output"]
    products = tmp_path / "replayed"
    subprocess.run([*replay, products], check=True)
    assert json.loads((products / "results.json").read_text())["total"]["value"] == 8
    (data / "later.csv").write_text("1\n")
    assert "sources/records.zip.extracted" in measurement_status(author)["groups"]["totals"]["changed_or_missing"]
    assert asyncio.run(_run_measurements(author, "totals"))["status"] == "error"
    assert asyncio.run(_crosscheck_measurements(analyst, "totals", separate))["status"] == "error"
    refused = subprocess.run([*replay, tmp_path / "changed"], capture_output=True)
    assert refused.returncode and b"members differ" in refused.stderr


def test_calculation_is_visible_to_an_independent_native_role_without_reexecuting(tmp_path):
    from core.agent_loop import _persist_messages_checkpoint
    from core.llm import LLMMessage
    from core.research_workspace import remember
    project = tmp_path / "project"
    runs = project / ".research/runtime/runs"
    def role(run, node, session="session"):
        return State(run_id=run, node_type=node, root=runs/run,
                     tenant_id="tenant", project_id="study", session_id=session,
                     project_worktree=project)
    author = role("one", "research")
    analyst = role("two", "analysis")
    raw = project / "sources/raw.txt"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text("2\n")
    producer = """from pathlib import Path
import sys, json
q = {'value': float(Path(sys.argv[1]).read_text()), 'unit':'s', 'population':'row 1', 'definition':'duration'}
Path(sys.argv[-1], 'results.json').write_text(json.dumps({'duration': q}))
"""
    build = asyncio.run(_run_measurements(author, "period", source=producer, inputs=[str(raw)]))
    assert build["status"] == "success"
    assert measurement_status(analyst)["saved_recipes_without_execution_witness"] == ["period"]
    _persist_messages_checkpoint(author, [LLMMessage(role="user", content="Run this study")], turn=1)
    from shared.tools.research import _research_workspace
    navigation = asyncio.run(_research_workspace(analyst))["project_calculations"]["period"]
    assert navigation["observed_by_run"] == author.run_id and navigation["inputs"] == ["sources/raw.txt"]
    from nodes.writing.tools.w_claims import read_claim_context
    reviewer = role("review", "_reviewer")
    context = read_claim_context(reviewer, targets=[], include_argument=False)
    assert "period" in str(context["project_calculations"])
    observed = measurement_status(analyst)["groups"]["period"]
    assert observed["observed_by_run"] == author.run_id
    assert observed["build_sha256"] == build["receipt"]["build_sha256"]
    assert observed["changed_or_missing"] == []
    claim = remember(analyst, key="duration-definition", kind="claim", text="Duration of the first observation",
                     measurement_groups=["period"])
    assert "sources/raw.txt" in {row["path"] for row in claim["evidence"]}
    outsider = role("three", "analysis", session="different-session")
    assert measurement_status(outsider)["groups"] == {}
    raw.write_text("3\n")
    assert measurement_status(analyst)["groups"]["period"]["changed_or_missing"] == ["sources/raw.txt"]


def test_official_calculation_can_use_its_run_local_python_dependency(tmp_path):
    project = tmp_path / "project"
    run = project / ".research/runtime/runs/writer"
    state = State(run_id=run.name, node_type="research", root=run, project_id="study",
                  project_worktree=project)
    package = run / ".harness/python-packages/science_units"
    package.mkdir(parents=True)
    (package/"__init__.py").write_text("micro = 1e-6\n")
    raw = project / "waveform.txt"
    raw.write_text("7")
    program = """from pathlib import Path
import sys,json
from science_units import micro
value = float(Path(sys.argv[1]).read_text()) * micro
row = {'value':value,'unit':'s','population':'first event','definition':'duration in seconds'}
Path(sys.argv[-1], 'results.json').write_text(json.dumps({'duration':row}))
"""
    result = asyncio.run(_run_measurements(state, "timing", source=program, inputs=[str(raw)]))
    assert result["status"] == "success", result
    assert result["quantities"]["duration"]["value"] == 7e-6
    assert result["receipt"]["inputs"] == ["waveform.txt"]


def test_author_exports_exact_analysis_program_and_replays_its_relative_dependencies(tmp_path):
    import subprocess
    import sys
    import zipfile
    from nodes.writing.tools.w_deliver import _source_bundle
    from nodes.writing.tools.w_render import _render_manuscript
    project = tmp_path / "project"
    plan = project / "plan" / "fit"
    plan.mkdir(parents=True)
    program = plan / "estimate.py"
    program.write_text(
        "from pathlib import Path\nimport sys,json\nfrom calibration import scale\n"
        "v=float(Path(sys.argv[1]).read_text())*scale*float(Path('factor.txt').read_text())\n"
        "row=dict(value=v,unit='s',population='two trials',definition='total duration')\n"
        "Path(sys.argv[-1],'results.json').write_text(json.dumps({'duration':row}))\n"
    )
    (plan / "calibration.py").write_text("scale=0.001\n")
    factor = plan / "factor.txt"
    factor.write_text("2")
    (plan / "other-analysis.py").write_text("unrelated = True")
    data = project / "original.txt"
    data.write_text("15")
    author = State(run_id="author", node_type="research", root=tmp_path/"run",
                   project_id="study", project_worktree=project)
    result = asyncio.run(_run_measurements(author, "timing", program="plan/fit/estimate.py",
                         dependencies=["plan/fit/calibration.py", "plan/fit/factor.txt"],
                         inputs=["original.txt"]))
    assert result["status"] == "success", result
    assert result["quantities"]["duration"]["value"] == 0.03
    source = (r"\documentclass{article}\input{measured/timing/values.tex}\begin{document}"
              r"The recorded duration was \StudyValue{timing.duration} \StudyUnit{timing.duration}.\end{document}")
    render = asyncio.run(_render_manuscript(author, main_tex_source=source))
    assert render["status"] == "success", render
    exported = tmp_path / "exported"
    with zipfile.ZipFile(_source_bundle(author, render["source_manifest"], render["measurement_trace"])) as z:
        assert z.read("research/plan/fit/estimate.py") == program.read_bytes()
        assert "research/plan/fit/other-analysis.py" not in z.namelist()
        z.extractall(exported)
    subprocess.run([sys.executable, exported/"research/replay_measurement.py", "timing",
                    data, factor, "--output", tmp_path/"recomputed"], check=True)
    actual = json.loads((tmp_path/"recomputed/results.json").read_text())
    assert actual == result["quantities"]


def test_delivered_replay_accepts_bundled_records_and_external_inputs_in_original_order(tmp_path):
    import subprocess
    import sys
    import zipfile
    from nodes.writing.tools.w_deliver import _source_bundle
    from nodes.writing.tools.w_render import _render_manuscript

    project = tmp_path / "study"
    scans = project / "paper/analysis/scans"
    scans.mkdir(parents=True)
    (scans / "observed").write_text("2")
    pressure = project / "paper/analysis/pressure"
    pressure.write_text("3")
    raw = project / "original"
    raw.write_text("5")
    author = State(run_id="author", node_type="research", root=tmp_path / "runs/author",
                   project_id="bundle-test", project_worktree=project)
    program = ("import sys,json\nfrom pathlib import Path\n"
               "directory,raw,pressure,out=map(Path,sys.argv[1:])\n"
               "v=100*int((directory/'observed').read_text())+10*int(raw.read_text())+int(pressure.read_text())\n"
               "(out/'results.json').write_text(json.dumps({'total':dict(value=v,unit='1',"
               "population='three inputs',definition='ordered test statistic')}))\n")
    measured = asyncio.run(_run_measurements(author, "group", inputs=[str(scans), str(raw), str(pressure)], source=program))
    assert measured["status"] == "success", measured
    article = (r"\documentclass{article}\input{measured/group/values.tex}\begin{document}"
               r"\StudyValue{group.total}\end{document}")
    rendered = asyncio.run(_render_manuscript(author, main_tex_source=article))
    assert rendered["status"] == "success"
    bundle = _source_bundle(author, rendered["source_manifest"], rendered["measurement_trace"])
    directory = tmp_path / "export"
    with zipfile.ZipFile(bundle) as archive:
        archive.extractall(directory)
        manifest = json.loads(archive.read("research/manifest.json"))
    command = [sys.executable, directory / manifest["replay_program"], "group"]
    for i, inputs in enumerate(([raw], [scans, raw, pressure])):
        dest = tmp_path / f"results{i}"
        subprocess.run([*command, *inputs, "--output", dest], check=True)
        assert json.loads((dest / "results.json").read_text())["total"]["value"] == 253
    (directory / "research/paper/analysis/scans/observed").write_text("4")
    target = tmp_path / "tampered"
    result = subprocess.run([*command, raw, "--output", target], capture_output=True)
    assert result.returncode and b"Exported bytes changed" in result.stderr and not target.exists()


def test_analyst_can_check_a_published_summary_against_independently_selected_records(tmp_path):
    from core.research_workspace import read_workspace
    from nodes.writing.tools.w_crosscheck import _crosscheck_measurements

    project = tmp_path / "project"
    raw = project / "source/observations"
    raw.mkdir(parents=True)
    (raw / "sample").write_text("4 12")
    decoder = raw.parent / "fields"
    decoder.write_text("duration gain")
    summary = project / "processed.txt"
    summary.write_text("12")
    def actor(role):
        return State(run_id=role, node_type=role, root=tmp_path / "runs" / role,
                     project_id="study", project_worktree=project)
    author, analyst = actor("research"), actor("analysis")
    publish = """import json, sys
from pathlib import Path
v = int(Path(sys.argv[1]).read_text())
result = dict(duration=dict(value=v,unit="s",population="sample",definition="duration"))
Path(sys.argv[-1], "results.json").write_text(json.dumps(result))
"""
    independent = publish.replace("int(Path(sys.argv[1]).read_text())",
        'int((Path(sys.argv[1])/"sample").read_text().split()[Path(sys.argv[2]).read_text().split().index("duration")])')
    built = asyncio.run(_run_measurements(author, "timing", source=publish, inputs=[str(summary)]))
    assert built["status"] == "success", built
    args = [str(raw), str(decoder)]
    check = asyncio.run(_crosscheck_measurements(analyst, "timing", independent, inputs=args))
    assert check["status"] == "success", check
    assert check["inputs"] == ["source/observations", "source/fields"]
    assert check["published_inputs"] == ["processed.txt"] and check["dependencies"] == []
    assert check["input_trees"] == {"source/observations": ["sample"]}
    assert check["comparison"]["duration"]["recalculated"]["value"] == 4
    assert check["comparison"]["duration"]["differences"] == ["value"]
    assert check["issue_key"] in read_workspace(author)["records"]
    selected_output = manuscript_dir(author) / built["manuscript_input"]
    circular = asyncio.run(_crosscheck_measurements(analyst, "timing", independent, inputs=[str(selected_output)]))
    assert circular["status"] == "error" and "independent" in circular["error"]
    # The same reader works for a project with a plain results file and no recipe.
    imported = project / "previous.json"
    imported.write_text(json.dumps(built["quantities"]))
    checked_import = asyncio.run(_crosscheck_measurements(analyst, "imported", independent,
                                                          results_path="previous.json", inputs=args))
    assert checked_import["status"] == "success", checked_import
    assert checked_import["published_inputs"] is None
    fixed = asyncio.run(_run_measurements(author, "timing", program=check["source"], inputs=check["inputs"]))
    assert fixed["status"] == "success", fixed
    assert fixed["quantities"]["duration"]["value"] == 4
    assert fixed["receipt"]["inputs"] == check["inputs"]
