"""Compare a separately authored calculation against a published measurement recipe."""
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile

from core.project_workspace import working_directory
from core.research_workspace import remember
from core.tool_registry import ToolDefinition, register_tool
from .w_claims import _resolve_source
from .w_common import ensure_directory, worktree_root
from .w_measurements import _atomic, _changed_trees, _execute_staged, _measurement_inputs, _quantities, _sha


async def _crosscheck_measurements(state, group, source, results_path=None, inputs=None, **_):
    root = worktree_root(state)
    if not root or not isinstance(group, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,47}", group):
        return {"status": "error", "error": "Select an existing measured group in this project"}
    root = root.resolve()
    scratch = None
    try:
        if inputs is not None and (not isinstance(inputs, list) or not inputs or not all(isinstance(n, str) and n for n in inputs)):
            raise ValueError("Supply a nonempty list of project input paths")
        if results_path is None:
            manifest = _resolve_source(state, str(root / "paper/analysis/measurements" / group / "build.json"))
            manifest_hash = _sha(manifest)
            build = json.loads(manifest.read_bytes())
            if build["group"] != group:
                raise ValueError("The measured build belongs to a different group")
            values_path = _resolve_source(state, str(manifest.with_name("results.json")))
        else:
            # Imported projects can have a results file and raw inputs before a measured build exists.
            values_path = _resolve_source(state, str(root / results_path))
            if inputs is None or values_path.stat().st_size > 2_000_000:
                raise ValueError("Supply raw input paths and a keyed results.json (up to 2 MB)")
            build = {"files": {values_path.relative_to(root).as_posix(): _sha(values_path)}}
            manifest = values_path
            manifest_hash = _sha(manifest)

        def project_file(name):
            path = _resolve_source(state, str(root / name))
            if not path.is_relative_to(root) or _sha(path) != build["files"][name]:
                raise ValueError(f"File differs from the measured build: {name}")
            return path

        project_file(values_path.relative_to(root).as_posix())
        reported = json.loads(values_path.read_bytes())
        if not isinstance(source, str) or not source.strip():
            raise ValueError("Provide a separately written Python cross-calculation")
        source_hash = hashlib.sha256(source.encode()).hexdigest()
        original_program = project_file(build["program"]) if build.get("program") else None
        if original_program and source_hash == _sha(original_program):
            raise ValueError("Use a separate calculation; replaying the original checks reproducibility only")
        # A published recipe can consume an already decoded table. An independent
        # calculation may need the underlying instrument records and its codebook.
        selected = build["inputs"] if inputs is None else inputs
        sources, members, trees = _measurement_inputs(state, root, [str(root / n) for n in selected])
        support = []
        if inputs is None:
            if trees != build.get("input_trees", {}):
                raise ValueError("The original dataset membership changed since the measured build")
            support = [project_file(name) for name in build.get("dependencies", [])
                       if Path(name).suffix.lower() not in {".py", ".pyc"}]
        for path in members:
            name = path.relative_to(root).as_posix()
            if inputs is None or name in build["files"]:
                project_file(name)
        outputs = {values_path, manifest, original_program}
        if results_path is None:
            # Only recipe inputs, directory members and explicitly named dependencies
            # are upstream of this build. Its plots and typeset values are products.
            upstream = {build["program"], *build["inputs"], *build.get("dependencies", [])}
            upstream.update(str(Path(parent) / member) for parent, names in build.get("input_trees", {}).items() for member in names)
            outputs.update(root / name for name in build["files"].keys() - upstream)
        if any(path in outputs or (results_path is None and path.is_relative_to(manifest.parent)) for path in members + support):
            raise ValueError("The cross-calculation needs inputs independent of the reported quantities")
        directory = ensure_directory(state, working_directory(state, create=False) / "analysis" / "crosschecks" / group)
        script = directory / (source_hash + ".py")
        _atomic(state, script, source.encode())
        before = {p.relative_to(root).as_posix(): _sha(p) for p in [script, *members, *support]}
        scratch = Path(tempfile.mkdtemp(dir=directory))
        staged, output, execution = await _execute_staged(state, root, scratch, script, sources, before)
        if execution["status"] != "success":
            if execution.get("status") == "unknown" or execution.get("do_not_resubmit"):
                scratch = None
            return execution
        path = output / "results.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
            raise ValueError("Write fresh results.json in argv[-1]")
        checked, _macros = _quantities(path.read_bytes(), group)
        if unknown := checked.keys() - reported.keys():
            raise ValueError(f"Use the original keys for comparable estimates: {sorted(unknown)}")
        if (_changed_trees(root, trees)
                or any(_sha(root / name) != digest or _sha(staged / name) != digest for name, digest in before.items())
                or _sha(manifest) != manifest_hash or _sha(values_path) != build["files"][values_path.relative_to(root).as_posix()]):
            raise ValueError("Calculation inputs or the target changed during the check")
        comparison = {}
        definition_changes = []
        for key, measured in checked.items():
            original = reported[key]
            flags = []
            # SI prefixes and symbols are case-sensitive. Equivalent spellings can be adjudicated.
            if original["unit"].strip() != measured["unit"].strip():
                flags.append("unit")
            if not math.isclose(original["value"], measured["value"], rel_tol=1e-9):
                flags.append("value")
            changed_terms = [field for field in ("population", "definition")
                             if " ".join(original[field].split()) != " ".join(measured[field].split())]
            if changed_terms:
                definition_changes.append(key)
            comparison[key] = {"reported": original, "recalculated": measured,
                               "differences": flags, "wording_to_reconcile": changed_terms}
        observation = {"group": group, "target_build": manifest_hash, "source": script.relative_to(root).as_posix(),
                       "inputs": [p.relative_to(root).as_posix() for p in sources],
                       "input_trees": trees, "published_inputs": build.get("inputs"),
                       "input_selection": "published_recipe" if inputs is None else "selected_project_records",
                       "dependencies": [p.relative_to(root).as_posix() for p in support],
                       "input_hashes": before, "comparison": comparison, "node": state.node_type,
                       "run": state.run_id, "scope": "Compare definitions, population, scale and figures; numerical agreement does not establish validity."}
        content = json.dumps(observation, ensure_ascii=False, indent=2).encode()
        report = directory / (hashlib.sha256(content).hexdigest() + ".json")
        _atomic(state, report, content)
        evidence = [str(report.relative_to(root)), str(manifest.relative_to(root)), str(values_path.relative_to(root)), *before]
        flagged = [k for k, row in comparison.items() if row["differences"]]
        identity = f"recalculation:{group}:{hashlib.sha256(content).hexdigest()[:16]}"
        remember(state, key=identity, kind="issue" if flagged or definition_changes else "decision",
                 text=f"Separate raw-input calculation for {group}. Differences in value or unit: {flagged}. Different population or definition wording: {definition_changes}. Reconcile both estimands and dependent text, tables and figure axes with the original evidence.",
                 evidence_paths=evidence, quantity_keys=[group + "." + k for k in checked])
        state.append_transcript("research_estimates_crosschecked", record=evidence[0], differences=flagged)
        return {"status": "success", "record": evidence[0], "issue_key": identity, **observation}
    except (KeyError, TypeError, ValueError, OSError, OverflowError) as exc:
        return {"status": "error", "error": str(exc)}
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)


register_tool(ToolDefinition(name="crosscheck_measurements", allowed_node_types=["analysis", "research", "writing"],
    description="Check a saved group’s estimates using a separate Python calculation. By default argv[1:-1] contains the published recipe inputs. If the recipe starts from a derived table, supply inputs in order to read underlying records, the original decoder or its definitions directly. Derive units, population and meaning from those records. Write results.json in argv[-1] with the published keys and independently obtained value,unit,population,definition. For an imported project without a saved group, supply its results_path and inputs. Differences and both definitions reach the author and persist across recovery. Use the record to investigate and revise or rebut; labels and numbers alone cannot decide scientific validity.",
    parameters_schema={"type": "object", "properties": {"group": {"type": "string"}, "source": {"type": "string"},
            "results_path": {"type": "string"}, "inputs": {"type": "array", "items": {"type": "string"}}},
                       "required": ["group", "source"]}), _crosscheck_measurements)
