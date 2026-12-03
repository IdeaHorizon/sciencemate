"""Materialize measured quantities and figures from one saved program and declared inputs."""
from __future__ import annotations

import ast
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

from core.measurement_records import observed_builds, project_manifests
from core.project_workspace import BOOKKEEPING, classify_project_path
from core.tool_registry import ToolDefinition, register_tool
from shared.lib import filelock
from shared.tools.library.python_exec import _execute_python, run_package_directory
from ..replay_measurement import tree_members
from .w_claims import _mask_comments, _resolve_source, build_final_claim_targets
from .w_common import checked_write_path, ensure_directory, manuscript_dir, paper_dir, worktree_root


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _measurement_inputs(state, root, inputs):
    paths, files, trees = [], [], {}
    for item in inputs:
        path = _resolve_source(state, item, allow_directory=True)
        if not path.is_relative_to(root):
            raise ValueError("Measured inputs must be inside the project")
        paths.append(path)
        if path.is_file():
            files.append(path)
            continue
        if paper_dir(state).is_relative_to(path) or (paper_dir(state) / "analysis").is_relative_to(path):
            raise ValueError("Select the original dataset directory, outside the generated analysis")
        names = trees[path.relative_to(root).as_posix()] = tree_members(path)
        files.extend(_resolve_source(state, str(path / name)) for name in names)
    return paths, files, trees


def _changed_trees(root, trees):
    changed = []
    for name, expected in trees.items():
        try:
            if tree_members(root / name) == expected:
                continue
        except (OSError, ValueError):
            pass
        changed.append(name)
    return changed


def _json_input_shapes(root, sources):
    """Describe original inputs after a parser error without repairing or discarding records."""
    shapes = []
    remaining = 4 * 1024 * 1024
    for path in sources:
        if path.suffix.lower() not in {".json", ".jsonl", ".ndjson"} or remaining <= 0:
            continue
        try:
            with path.open("rb") as stream:
                sample = stream.read(remaining)
                complete = not stream.read(1)
        except OSError:
            continue
        remaining -= len(sample)
        shape = {"input": path.relative_to(root).as_posix(), "complete_scan": complete}
        if complete:
            try:
                value = json.loads(sample)
            except (ValueError, RecursionError):
                pass
            else:
                shapes.append({**shape, "valid_single_document": True,
                               "top_level": type(value).__name__})
                continue
        lines = sample.split(b"\n")
        if not complete:
            lines.pop()
        good = bad = 0
        errors = []
        for i, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                json.loads(line)
            except (ValueError, RecursionError):
                bad += 1
                if len(errors) < 8:
                    errors.append(i)
            else:
                good += 1
        shapes.append({**shape, "valid_single_document": False if complete else None,
                       "independently_parseable_lines": good, "nonparseable_lines": bad,
                       "first_nonparseable_line_numbers": errors})
    return shapes


def _atomic(state, path, data):
    path = checked_write_path(state, path)
    directory = ensure_directory(state, path.parent)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        stream.write(data)
        tmp = Path(stream.name)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _printed_number(value, digits):
    if digits is None:
        return str(value)
    printed = format(value, f".{digits}f")
    if value and float(printed) == 0:
        # A typeset literal also works inside siunitx numeric arguments.
        rounded = format(value, f".{max(1, min(digits, 3))}g")
        fixed = format(Decimal(rounded), "f")
        return fixed if len(fixed) <= 20 else rounded
    return printed


def _interval_bounds(row):
    """Only use ordered finite endpoints supplied by the executed producer."""
    interval = row.get("reported_interval", row.get("ci95"))
    if (isinstance(interval, list) and len(interval) == 2
            and all(type(x) in (int, float) and math.isfinite(x) for x in interval)
            and interval[0] <= interval[1]):
        return interval
    return None


_NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d{1,3})?"
_LITERAL_INTERVAL = re.compile(
    r"\\StudyValue\s*\{(?P<key>[A-Za-z0-9_.-]+)\}"
    r"(?:[ \t]+[A-Za-z]+){0,3}\s*\(\s*(?:(?:95\s*\\?%\s*)?(?i:CI)\s*[:,]?\s*)?"
    rf"(?P<lo>{_NUMBER})\s*(?:--|–|…|,)\s*(?P<hi>{_NUMBER})\s*\)")


def _literal_interval_differences(text, target, tables):
    differences = []
    for match in _LITERAL_INTERVAL.finditer(text):
        key = match["key"]
        group, _, metric = key.partition(".")
        bounds = _interval_bounds(tables.get(group, {}).get(metric, {}))
        if bounds is None:
            continue
        printed = [Decimal(match[name]) for name in ("lo", "hi")]
        # A 0.12 endpoint can legitimately stand for 0.1196. Assess it at
        # the precision actually supplied, including for signed exponents.
        if all(abs(Decimal(str(value)) - literal) <= Decimal("0.5").scaleb(literal.as_tuple().exponent)
               for value, literal in zip(bounds, printed)):
            continue
        differences.append({"key": key, "target": target["id"], "path": target["location"]["path"],
                            "line": target["location"]["start_line"] + text.count("\n", 0, match.start()),
                            "printed": [match["lo"], match["hi"]], "recorded": bounds})
    return differences


def _comparison_phrase(key, row, values):
    """Verify a reported contrast from its named operands and render its direction."""
    spec = row["comparison"]
    if not isinstance(spec, dict):
        raise ValueError(f"{key}: comparison must name observed, reference and operation")
    observed, reference = spec.get("observed"), spec.get("reference")
    if not all(isinstance(k, str) and k in values and k != key for k in (observed, reference)):
        raise ValueError(f"{key}: observed={str(observed)[:80]!r}, reference={str(reference)[:80]!r}. "
                         "Save each operand as its own quantity in this results.json and reference its key in comparison.")
    a, b = values[observed], values[reference]
    if a["unit"] != b["unit"]:
        raise ValueError(f"{key}: convert both operands to the same unit before comparing")
    x, y = a["value"], b["value"]
    operation = spec.get("operation")
    if operation not in ("ratio", "percent_change"):
        raise ValueError(f"{key}: comparison operation must be ratio or percent_change")
    if y == 0:
        raise ValueError(f"{key}: ratio and percent_change require a nonzero reference")
    if operation == "percent_change" and y < 0:
        raise ValueError(f"{key}: use an explicitly defined estimator for a negative reference")
    units = {"ratio": {"1", "ratio", "dimensionless", "fold", "times", "×"},
             "percent_change": {"%", "percent", "percentage"}}
    if row["unit"].strip().casefold() not in units[operation]:
        raise ValueError(f"{key}: {operation} needs one of {sorted(units[operation])} as its unit")
    expected = x / y if operation == "ratio" else (x - y) / y * 100
    if not math.isclose(expected, row["value"], rel_tol=1e-9, abs_tol=0.0):
        raise ValueError(f"{key}: {operation} of {observed} against {reference} is {expected}, "
                         f"but the producer reported {row['value']}. Use full precision; digits controls presentation.")
    digits = row.get("digits")
    number = abs(expected) if operation == "percent_change" else expected
    printed = _printed_number(number, digits)
    if operation == "ratio":
        return printed + r"\ times the reference"
    if expected == 0:
        return "equal to the reference"
    return printed + (r"\% below" if expected < 0 else r"\% above") + " the reference"


def _quantities(raw, group):
    values = json.loads(raw)
    if not isinstance(values, dict) or not values:
        raise ValueError("results.json must be a nonempty object keyed by quantity name")
    lines = [r"\providecommand{\StudyValue}[1]{\ifcsname studyvalue@#1\endcsname\csname studyvalue@#1\endcsname\else\PackageError{measurements}{Unknown result #1}{Rebuild its measured group}\fi}"]
    lines.append(r"\providecommand{\StudyUnit}[1]{\ifcsname studyunit@#1\endcsname\csname studyunit@#1\endcsname\else\PackageError{measurements}{Unknown unit #1}{Rebuild its measured group}\fi}")
    escapes = {"\\": r"\textbackslash{}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
               **{c: "\\" + c for c in "#$%&_{}"}}
    for key, row in values.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", key) or not isinstance(row, dict):
            raise ValueError("Each quantity needs a stable identifier and an object")
        value = row.get("value")
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"{key}: expected a finite numeric value")
        if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("unit", "population", "definition")):
            raise ValueError(f"{key}: specify unit, population and definition")
        digits = row.get("digits")
        if digits is not None and (type(digits) is not int or not 0 <= digits <= 12):
            raise ValueError(f"{key}: digits must be an integer in [0,12]")
        unit = "".join(escapes.get(c, c) for c in " ".join(row["unit"].split()))
        lines.append(r"\expandafter\def\csname studyunit@" + group + "." + key + r"\endcsname{\mbox{" + unit + "}}")
        formatted = _printed_number(value, digits)
        lines.append(r"\expandafter\def\csname studyvalue@" + group + "." + key + r"\endcsname{" + formatted + "}")
        bounds = _interval_bounds(row)
        if bounds is not None:
            endpoints = r"\textendash{}".join(_printed_number(bound, digits) for bound in bounds)
            lines.append(r"\expandafter\def\csname studyinterval@" + group + "." + key + r"\endcsname{" + endpoints + "}")
    lines.append(r"\providecommand{\StudyInterval}[1]{\ifcsname studyinterval@#1\endcsname\csname studyinterval@#1\endcsname\else\PackageError{measurements}{No recorded interval for #1}{Check its producer and rebuild the measured group}\fi}")
    comparisons = {}
    errors = []
    for key, row in values.items():
        if "comparison" in row:
            try:
                comparisons[key] = _comparison_phrase(key, row, values)
            except ValueError as exc:
                errors.append(str(exc))
    if errors:
        extra = [f"{len(errors) - 8} additional invalid comparisons."] if len(errors) > 8 else []
        raise ValueError("\n".join(errors[:8] + extra))
    if comparisons:
        lines.append(r"\providecommand{\StudyComparison}[1]{\ifcsname studycompare@#1\endcsname\csname studycompare@#1\endcsname\else\PackageError{measurements}{Unknown comparison #1}{Rebuild its measured group}\fi}")
        for key, phrase in comparisons.items():
            lines.append(r"\expandafter\def\csname studycompare@" + group + "." + key + r"\endcsname{" + phrase + "}")
    return values, ("\n".join(lines) + "\n").encode()


def saved_measurement_groups(state):
    return list(project_manifests(state))


def _result_table(state, group, build, tables):
    if group not in tables:
        path = Path(build["receipt"]).with_name("results.json").as_posix()
        raw = _resolve_source(state, path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != build["results_sha256"]:
            raise ValueError(f"Measured output changed while reading: {group}")
        tables[group] = json.loads(raw)
    return tables[group]


def _comparison_inputs(rows, metric):
    """Follow only the operand identities supplied by the executed recipe."""
    visited = set()
    pending = [metric]
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        comparison = rows[name].get("comparison")
        if comparison:
            pending.extend((comparison["observed"], comparison["reference"]))
    return sorted(visited - {metric})


def affected_passages(passages, keys):
    """Locate explicit quantity uses and figures produced by the affected group."""
    keys = set(keys)
    groups = {key.partition(".")[0] for key in keys}
    return [p for p in passages
            if any(ref["key"] in keys or keys.intersection(ref.get("operand_keys", ())) for ref in p["quantities"])
            or any(f["figure"].split("/")[1] in groups for f in p["measured_figures"])]


def measurement_status(state, *, render=None, targets=False):
    root = worktree_root(state)
    groups = {}
    receipts = observed_builds(state)
    for group, receipt in receipts.items():
        changed = _changed_trees(root, receipt.get("input_trees", {}))
        for name, digest in receipt["files"].items():
            path = (root / name).resolve()
            if not path.is_relative_to(root.resolve()) or not path.is_file() or _sha(path) != digest:
                changed.append(name)
        groups[group] = {"producer": receipt["program"], "inputs": receipt["inputs"],
                         "dependencies": receipt.get("dependencies", []),
                         "changed_or_missing": changed, "receipt": receipt["manifest"],
                         "build_sha256": receipt["build_sha256"], "quantity_keys": receipt["quantity_keys"],
                         "observed_by_run": receipt.get("observed_by_run", state.run_id),
                         "results_sha256": receipt["files"].get(Path(receipt["manifest"]).with_name("results.json").as_posix())}
    result = {"groups": groups, "scientific_validity_attested": False,
              "saved_recipes_without_execution_witness": sorted(project_manifests(state).keys() - groups.keys())}
    if targets and root is not None:
        from core.research_workspace import read_workspace
        records = read_workspace(state)["records"]
        links = []
        tables = {}
        operands = {}
        interval_differences = []
        for target in build_final_claim_targets(state, render=render):
            text = target["text"]
            text = _mask_comments(text)
            keys = target["quantity_keys"]
            figures = re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{(measured/[^{}]+)\}", text)
            refs = []
            for key in sorted(set(keys)):
                group, _, metric = key.partition(".")
                build = groups.get(group, {})
                current = metric in build.get("quantity_keys", []) and not build.get("changed_or_missing")
                ref = {"key": key, "current_build": current, "receipt": build.get("receipt")}
                if current:
                    if key not in operands:
                        rows = _result_table(state, group, build, tables)
                        operands[key] = [f"{group}.{name}" for name in _comparison_inputs(rows, metric)]
                    if operands[key]:
                        ref["operand_keys"] = operands[key]
                refs.append(ref)
            interval_differences.extend(_literal_interval_differences(text, target, tables))
            figure_refs = []
            for name in figures:
                rel = (manuscript_dir(state) / name).resolve()
                relative = rel.relative_to(root.resolve()).as_posix() if rel.is_relative_to(root.resolve()) else ""
                _, group, *_ = name.split("/")
                receipt = receipts.get(group, {})
                figure_refs.append({"figure": name, "current_build": relative in receipt.get("files", {})
                                    and not groups.get(group, {}).get("changed_or_missing"),
                                    "receipt": receipt.get("manifest")})
            reasoning = []
            for key in sorted(set(re.findall(r"\\label\s*\{claim:([^{}\s]+)\}", text))):
                row = records.get(key, {})
                exists = row.get("kind") == "claim"
                reasoning.append({"key": key, "record_exists": exists,
                    "needs_reassessment": row.get("needs_reassessment") if exists else None,
                    "evidence": row.get("evidence", []) if exists else [],
                    "measurement_groups": row.get("measurement_groups", []) if exists else [],
                    "reasoning": row.get("text") if exists else None})
            links.append({"target": target["target_id"], "location": target["location"],
                          "quantities": refs, "measured_figures": figure_refs, "reasoning_claims": reasoning})
        result["passages"] = links
        if interval_differences:
            result["literal_interval_differences"] = interval_differences
        result["recalculations"] = {}
        for key, record in records.items():
            if not key.startswith("recalculation:"):
                continue
            affected = [p["location"] for p in affected_passages(links, record.get("quantity_keys", []))]
            result["recalculations"][key] = {"finding": record["text"], "evidence": record["evidence"],
                "needs_reassessment": record["needs_reassessment"], "manuscript_and_figure_locations": affected}

        used_keys = {ref["key"] for passage in links for ref in passage["quantities"] if ref["current_build"]}
        result["cited_estimates"] = adjudicated_quantities(state, sorted(used_keys), result, tables=tables)
        result["reviewed_quantities"] = {}
        for record in records.values():
            if record.get("kind") != "decision" or not record.get("quantity_keys"):
                continue
            try:
                facts = adjudicated_quantities(state, record["quantity_keys"], result, tables=tables)
            except (ValueError, OSError, KeyError) as exc:
                facts = {"observation_error": str(exc)}
            result["reviewed_quantities"][record["key"]] = facts
        result["passage_coverage"] = {
            "source_passages_examined": len(links),
            "with_current_declared_binding": sum(any(
                ref["current_build"] for ref in row["quantities"] + row["measured_figures"]) or any(
                ref["evidence"] and ref["needs_reassessment"] is False for ref in row["reasoning_claims"])
                for row in links),
            "scope": "Counts passages with at least one explicit current binding. Determine individual claim support and inference by reading the article and evidence."}
    return result


def adjudicated_quantities(state, keys, trace, *, tables=None):
    """Expose the named estimands and where the actual source uses them."""

    groups = trace["groups"]
    facts = {}
    results = {} if tables is None else tables
    for key in dict.fromkeys(keys):
        group, _, metric = key.partition(".")
        current = groups.get(group, {})
        if metric not in current.get("quantity_keys", []) or current.get("changed_or_missing"):
            raise ValueError(f"Missing or stale measured quantity: {key}")
        rows = _result_table(state, group, current, results)
        result = rows[metric]
        locations = [row["location"] for row in trace["passages"]
                     if any(ref["key"] == key and ref["current_build"] for ref in row["quantities"])]
        facts[key] = {"result": result, "receipt": current["receipt"], "manuscript_uses": locations}
        dependent = []
        for passage in trace["passages"]:
            via = [ref["key"] for ref in passage["quantities"] if key in ref.get("operand_keys", ())]
            if via:
                dependent.append({"location": passage["location"], "cited_comparisons": via})
        if dependent:
            facts[key]["dependent_manuscript_uses"] = dependent
        comparison = result.get("comparison")
        if isinstance(comparison, dict):
            facts[key]["operands"] = {field: rows[comparison[field]]
                                      for field in ("observed", "reference")}
            direct = {comparison["observed"], comparison["reference"]}
            facts[key]["indirect_operands"] = {name: rows[name] for name in _comparison_inputs(rows, metric)
                                               if name not in direct}
    return facts


def _reviewed_estimate_changes(state, current):
    """Compare claims against the frozen figures supplied to the last actual referee."""
    review = state.hook_state.get("last_reviewed_estimates") or {}
    name = review.get("path")
    if not name:
        return None
    paper = paper_dir(state)
    identity = {"critique": review["critique"], "reviewed_pdf": review["reviewed_pdf"]}
    try:
        path = (paper / name).resolve()
        if not path.is_relative_to((paper / "review_snapshots").resolve()):
            raise ValueError("Frozen estimates outside the review snapshot")
        raw = path.read_bytes()
        if path.name != "estimates-" + hashlib.sha256(raw).hexdigest() + ".json":
            raise ValueError("Frozen estimate bytes differ")
        old = json.loads(raw)["estimates"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {**identity, "observation_error": str(exc)}
    changed = {}
    for key in sorted(old.keys() & current.keys()):
        before, after = old[key], current[key]
        # Older review snapshots never observed the operands of nested contrasts.
        nested_changed = "indirect_operands" in before and before["indirect_operands"] != after.get("indirect_operands")
        if before["result"] != after["result"] or before.get("operands") != after.get("operands") or nested_changed:
            changed[key] = {"reviewed": before, "current": after}
    return {**identity, "changed": changed, "no_longer_cited": sorted(old.keys() - current.keys()),
            "newly_cited": sorted(current.keys() - old.keys()),
            "scope": "Differences among explicitly cited estimates. Reassess affected prose, captions and plotted values against the original calculation."}


def manuscript_measurement_trace(state, render):
    try:
        trace = measurement_status(state, render=render, targets=True)
        revision = _reviewed_estimate_changes(state, trace.get("cited_estimates", {}))
        if revision is not None:
            trace["changes_since_review"] = revision
        return {**trace, "source_revision": render.get("source_revision"), "pdf_sha256": render.get("pdf_sha256")}
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return {"groups": {}, "observation_error": f"{type(exc).__name__}: {exc}",
                "source_revision": render.get("source_revision"), "pdf_sha256": render.get("pdf_sha256"),
                "scientific_validity_attested": False}


async def _execute_staged(state, root, scratch, script, sources, before):
    # Preserve project-relative topology. A producer can use sibling tables or modules
    # only if supplied; the user's original inputs are never used as writable scratch.
    staged = scratch / "project"
    for name, digest in before.items():
        target = staged / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)
        if _sha(target) != digest:
            raise ValueError(f"Input changed while staging {name}")
    output = scratch / "products"
    output.mkdir()
    runner = Path(__file__).resolve().parents[1] / "replay_measurement.py"
    driver = scratch / "driver.py"
    shutil.copyfile(runner, driver)
    argv = [str(staged / path.relative_to(root)) for path in [script, *sources]] + [str(output)]
    packages = run_package_directory(state)
    if packages.resolve() != Path(state.root).resolve() / ".harness" / "python-packages":
        raise ValueError("The run package directory no longer belongs to this worker")
    code = ("import runpy\n" + f"runpy.run_path({str(driver)!r})['execute_staged']("
            + f"{argv!r}, {str(root)!r}, {str(scratch)!r}, {str(packages.resolve())!r})\n")
    execution = await _execute_python(state, code=code, cwd=str(staged / script.parent.relative_to(root)))
    return staged, output, execution


async def _run_measurements(state, group, program=None, inputs=None, source=None, dependencies=None, **_):
    root = worktree_root(state)
    if root is None or not isinstance(group, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,47}", group):
        return {"status": "error", "error": "A project and a simple stable group identifier are required"}
    scratch = None
    try:
        root = root.resolve()
        analysis = (paper_dir(state) / "analysis").resolve()
        record_dir = analysis / "measurements" / group
        manifest = record_dir / "build.json"
        previous = None
        previous_digest = _sha(manifest) if manifest.is_file() else None
        if program is None and source is None and inputs is None and dependencies is None:
            archived = _resolve_source(state, str(manifest))
            data = archived.read_bytes()
            previous_digest = hashlib.sha256(data).hexdigest()
            previous = json.loads(data)
            if not isinstance(previous, dict) or previous.get("group") != group or not isinstance(previous.get("files"), dict):
                raise ValueError("Invalid saved measurement recipe")
            program, inputs, dependencies = previous.get("program"), previous.get("inputs"), previous.get("dependencies", [])
        if bool(source) == bool(program):
            raise ValueError("Supply either a saved program path or its complete source")
        saved_program = None
        if isinstance(program, str) and "\n" in program:
            try:
                saved_program = _resolve_source(state, program)
            except (ValueError, OSError):
                try:
                    ast.parse(program)
                except (SyntaxError, ValueError) as exc:
                    raise ValueError("Expected an existing program path or valid multiline Python source") from exc
                source = program
        if source:
            if not isinstance(source, str):
                raise ValueError("The producer source must be text")
            raw_source = source.encode()
            slug = hashlib.sha256(raw_source).hexdigest()[:24]
            script = analysis / "producers" / (group + "-" + slug + ".py")
            _atomic(state, script, raw_source)
        else:
            script = saved_program or _resolve_source(state, program)
        if (not script.is_relative_to(root) or script.suffix != ".py"
                or classify_project_path(script.relative_to(root).as_posix()) == BOOKKEEPING):
            raise ValueError("Select a Python producer from this project’s research files")
        if not isinstance(inputs, list) or not inputs:
            raise ValueError("Supply actual source inputs in command-line order")
        sources, members, trees = _measurement_inputs(state, root, inputs)
        if dependencies is not None and not isinstance(dependencies, list):
            raise ValueError("dependencies must be a list of additional project files")
        support = [_resolve_source(state, item) for item in dependencies or []]
        if any(not source.is_relative_to(root) for source in [*sources, *support]):
            raise ValueError("Declared inputs must belong to the project")
        before = {p.relative_to(root).as_posix(): _sha(p) for p in [script, *members, *support]}
        if previous is not None:
            if trees != previous.get("input_trees", {}):
                raise ValueError("Saved dataset membership changed. Supply an explicit revised analysis to use it.")
            changed = [name for name, digest in before.items() if previous["files"].get(name) != digest]
            if changed:
                raise ValueError(f"Saved recipe inputs or producer have changed: {changed}. Supply an explicit revised analysis to use the new bytes.")
        stage_parent = ensure_directory(state, paper_dir(state) / ".measurement-work")
        scratch = Path(tempfile.mkdtemp(dir=stage_parent))
        staged, output, execution = await _execute_staged(state, root, scratch, script, sources, before)
        if execution["status"] != "success":
            if execution.get("status") == "unknown" or execution.get("do_not_resubmit"):
                scratch = None
            elif execution.get("returncode") and "JSONDecodeError" in str(execution.get("stderr_tail", "")):
                shapes = _json_input_shapes(root, sources)
                if shapes:
                    return {**execution, "producer_path": script.relative_to(root).as_posix(),
                            "original_input_shapes": shapes,
                            "note": "The program failed. These are syntactic observations on the original inputs. Investigate record identities and denominators before using an exclusion or repair."}
            if execution.get("returncode") and any(e in str(execution.get("stderr_tail", "")) for e in
                                                   ("FileNotFoundError", "ModuleNotFoundError", "Unstaged project file")):
                return {**execution, "producer_path": script.relative_to(root).as_posix(),
                        "input_help": "This measured run sees staged inputs in their original relative locations. Include all sibling data and local helper modules under dependencies, or pass the original archive and read its members. An ordinary working calculation can still be used for exploration."}
            return execution
        if any(_sha(staged / name) != digest for name, digest in before.items()):
            raise ValueError("The calculation modified a staged input or its producer")
        if _changed_trees(root, trees) or any(_sha(root / name) != digest for name, digest in before.items()):
            raise ValueError("Producer or declared inputs changed during calculation")
        report = output / "results.json"
        if not report.is_file() or report.is_symlink() or report.stat().st_size > 2_000_000:
            raise ValueError("The producer must write a fresh results.json (up to 2 MB) in argv[-1]")
        raw = report.read_bytes()
        quantities, macros = _quantities(raw, group)
        if previous is not None:
            stored = record_dir / "results.json"
            recorded = previous["files"].get(stored.relative_to(root).as_posix())
            if hashlib.sha256(raw).hexdigest() != recorded:
                if (not stored.is_file() or _sha(stored) != recorded or
                        json.loads(stored.read_bytes()) != quantities):
                    raise ValueError("Recalculation differs from the saved results. Inspect the evidence before explicitly revising the measurement.")

        dest = manuscript_dir(state) / "measured" / group
        products = {dest / "values.tex": macros, record_dir / "results.json": raw}
        for path in output.iterdir():
            if path.suffix.lower() in {".png", ".pdf", ".jpg", ".jpeg"}:
                if path.is_symlink() or not path.is_file() or not re.fullmatch(r"[\w.-]+", path.name):
                    raise ValueError("A produced figure must be a regular named file")
                products[dest / path.name] = path.read_bytes()
        files = {**before, **{p.relative_to(root).as_posix(): hashlib.sha256(b).hexdigest() for p, b in products.items()}}
        receipt = {"group": group, "program": script.relative_to(root).as_posix(),
                   "inputs": [p.relative_to(root).as_posix() for p in sources],
                   **({"input_trees": trees} if trees else {}),
                   "dependencies": [p.relative_to(root).as_posix() for p in support], "files": files,
                   "quantity_keys": list(quantities), "returncode": execution["returncode"],
                   "replay": "python PROGRAM INPUT... NEW_OUTPUT_DIRECTORY",
                   "scope": "Declared file identities and actual outputs. Interpretation and completeness of input declarations require review."}
        encoded = (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode()
        lock = ensure_directory(state, stage_parent) / (group + ".lock")
        with filelock.exclusive(lock):
            current_digest = _sha(manifest) if manifest.is_file() else None
            if current_digest != previous_digest and current_digest != hashlib.sha256(encoded).hexdigest():
                raise ValueError("Another run revised this group during calculation. Read the current recipe.")
            for path, data in products.items():
                _atomic(state, path, data)
            _atomic(state, manifest, encoded)
            receipt = {**receipt, "files": {**files, manifest.relative_to(root).as_posix(): _sha(manifest)},
                       "manifest": manifest.relative_to(root).as_posix(),
                       "build_sha256": hashlib.sha256(encoded).hexdigest()}
            state.hook_state.setdefault("measurement_builds", {})[group] = receipt
        state.append_transcript("research_measurements_built", **receipt)
        return {"status": "success", "receipt": receipt, "quantities": quantities,
                "manuscript_input": f"measured/{group}/values.tex",
                "independent_check": "For a load-bearing estimate, use crosscheck_measurements on original records or send its group to Analysis. Print StudyUnit alongside StudyValue and check the actual plot annotations.",
                "figure_paths": [p.relative_to(manuscript_dir(state)).as_posix() for p in products if p.parent == dest and p.suffix != ".tex"]}
    except (ValueError, OSError, TypeError, OverflowError) as exc:
        return {"status": "error", "error": str(exc)}
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)


register_tool(ToolDefinition(name="run_measurements", allowed_node_types=["research", "writing"],
    description=("With group alone, replay its saved project recipe from the actual inputs and verify its numerical results. For a new analysis, run a saved program OR give its complete Python source inline; the tool will keep that producer in paper/analysis. Execute with argv = [script, input1, ..., existing empty output directory]. "
        "Write results.json there: {key:{value:number,unit:text,population:text,definition:text,digits:optional int}} "
        "For a ratio or signed percent change, add comparison:{observed:key,reference:key,operation:ratio|percent_change} "
        "to the full-precision derived result, alongside its two operands in the same group. Use \\StudyComparison{GROUP.key} "
        "for a direction-aware English phrase in prose. Write any PNG/PDF figures from the same calculation. Tool emits editable "
        "results and TeX values. Use \\input{measured/GROUP/values.tex} then \\StudyValue{GROUP.key} in claims, tables "
        "and captions. For an interval from this estimator, save reported_interval:[lower,upper] (ci95 also supported) "
        "and print \\StudyInterval{GROUP.key}. Name its level, interpretation and sampling method in the paper. "
        "For scientific exponents use siunitx numeric typesetting. Include figures at measured/GROUP/NAME. Rerun that group after revisions."),
    parameters_schema={"type": "object", "properties": {"group": {"type": "string"},
        "program": {"type": "string", "description": "Existing project Python producer, including the exact program returned by Analysis. Supply its original inputs and any local dependencies."},
        "source": {"type": "string", "description": "Complete inline Python source to save and execute."},
        "dependencies": {"type": "array", "items": {"type": "string"}, "description": "All additional project files read by this calculation, including sibling data and imported local programs. These are staged in place, not passed as extra arguments."},
        "inputs": {"type": "array", "items": {"type": "string"}, "description": "Original files or dataset directories in argv order. A directory (including an extracted archive) stays one argument with its regular files and relative layout preserved."}},
        "required": ["group"]}), _run_measurements)
