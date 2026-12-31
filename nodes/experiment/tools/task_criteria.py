"""Compare an explicit task literal with an observed result, without adding
a task obligation. A match says nothing about unstated semantic requirements.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys

from core.project_workspace import working_directory
from . import content_verification


# Match a whole directive, not fragments in examples, questions or conditions.
_PATH = r'(?P<name>[^\s,，;；:"<>|?*\x27\x60]+|"[^"\r\n]+"|\x60[^\x60\r\n]+\x60)'
_VALUE = r'(?P<value>"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|[-+\w]+)'
_OUTPUT = r"(?:write|create|generate|produce|save|输出|生成|创建|写入)\s+" + _PATH
_FIELD = re.compile(
    _OUTPUT + r"(?:\s+with\s+|\s*[,，:]\s*(?:要求\s*)?)(?P<field>/?[\w.-]+(?:/[\w.-]+)*)"
    + r"(?:\s+set to\s+|\s*(?:=|设为|设置为|等于)\s*)" + _VALUE, re.IGNORECASE)
_BYTES = re.compile(
    _OUTPUT + r"\s+(?:containing|with)\s+exactly\s+(?:(?P<count>\w+)\s+bytes?\s+)?"
    + _VALUE + r"(?P<newline> followed by a newline)?", re.IGNORECASE)
_SMALL = "zero one two three four five six seven eight nine ten eleven twelve".split()


def mpi_condition(source):
    """Only an explicit execution directive, never a resource request or example."""
    text = (source or {}).get("text", "").strip()
    if not text or "mpi" not in text.lower():
        return None
    # Scope negation/questions to the execution clause. An unrelated check
    # such as "verify whether the output exists" must not erase a directive.
    number = r"([1-9][0-9]{0,8})"
    unit = r"\s*(?:个\s*)?MPI\s*(?:进程|秩|ranks?\b|process(?:es)?\b)"
    clauses = re.split(r"[,，。;；\r\n]|\.(?=\s|$)", text)
    targets = [i for i, part in enumerate(clauses) if re.search(number + unit, part, re.I)]
    if len(targets) != 1:
        return None
    index = targets[0]
    clause = clauses[index].strip()
    if (len(clause) > 512 or len(re.findall(number + unit, clause, re.I)) != 1
            or re.search(r"[?？]|是否|能否|可否|如果|若|否则|可改用|允许降|例如|比如|或者|或用|"
                         r"\b(?:if|whether|unless|or|example|fallback|instead)\b", clause, re.I)
            or (index and re.search(r"如果|若|例如|比如|假设|\b(?:if|example|unless)\b",
                                    clauses[index - 1], re.I))):
        return None
    match = re.match(
        r"^(?=(?:请|必须|使用|用|以|恰好|正好|严格|最多|至多|不超过|至少|不少于))"
        r"(?:请\s*)?(?:必须\s*)?(?:(?:使用|用|以)\s*)?"
        r"(恰好|正好|严格|最多|至多|不超过|至少|不少于)?\s*(?:使用|用|以)?\s*"
        + number + unit + r"(?=$|\s|运行|执行|启动|进行|计算|模拟)", clause, re.I)
    if not match:
        match = re.match(r"^(?:please\s+)?(?:must\s+)?(?:use|(?:run|execute)\s+(?:[\w./-]+\s+)?(?:with|on|using))\s+"
                         r"(exactly|at most|up to|at least)?\s*" + number + unit
                         + r"(?:\s+(?P<suffix>at most|at least|exactly))?", clause, re.I)
    if not match:
        return None
    suffix = match.groupdict().get("suffix")
    if match[1] and suffix:
        return None
    qualifier = (match[1] or suffix or "").lower()
    op = ("<=" if qualifier in {"最多", "至多", "不超过", "at most", "up to"} else
          ">=" if qualifier in {"至少", "不少于", "at least"} else "==")
    return {"quantity": "mpi_world_size", "operator": op, "value": int(match[2]), "clause": match[0].strip()}


def _literal(text):
    """Only a single explicit assignment. Do not infer a missing unit or a value from a result."""
    statement = text.strip().removesuffix(".").removesuffix("。")
    if len(statement) > 2048:
        return
    # A preceding execution instruction may include paths and arguments.
    # Only a separate, explicitly mandatory output clause may follow it.
    parts = re.split(r"\.\s+|[\r\n]+", statement)
    prefix = r"^(?:(?:this|the) (?:run|task|job) )?must\s+"
    scope = {}
    if len(parts) == 2 and re.fullmatch(r"(?:run|execute)\s+[^!?;:]+", parts[0], re.I):
        if not re.match(prefix, parts[1], re.I):
            return
        # Keep the extent of the observation. Matching the file cannot
        # resolve a separate execution requirement in the first sentence.
        scope["output_clause_only"] = True
        statement = parts[1]
    statement = re.sub(prefix, "", statement, flags=re.I)
    match = _FIELD.fullmatch(statement) or _BYTES.fullmatch(statement)
    if not match:
        return
    name = match["name"].strip("\"\x60")
    value = match["value"]
    try:
        if match.re is _BYTES:
            data = (json.loads(value) if value.startswith('"') else value).encode("utf-8")
            if count := match["count"]:
                n = count.lower()
                if match["newline"] or (int(n) if n.isdecimal() else _SMALL.index(n)) != len(data):
                    return
            # A requested line ending permits one LF or CRLF. A byte
            # specification always has exactly one possible representation.
            if match["newline"]:
                return name, {**scope, "exact_sha256": [hashlib.sha256(data + e).hexdigest() for e in (b"\n", b"\r\n")]}
            return name, {**scope, "exact_sha256": hashlib.sha256(data).hexdigest()}
        if Path(name).suffix.lower() != ".json":
            return
        decimal_literal = False
        if value.startswith('"') or value in ("true", "false", "null") or value[0] in "-+0123456789":
            value = json.loads(value, parse_float=str)
            decimal_literal = not match["value"].startswith('"') and isinstance(value, str)
        field = "/" + match["field"].lstrip("/")
        criterion = {"json_equals": {field: value}}
        if decimal_literal:
            criterion["decimal_literal"] = True  # keep the original digits through JSON persistence
        content_verification.validate(criterion)
        return name, {**scope, **criterion}
    except ValueError:
        return


def assignment(source):
    return _literal((source or {}).get("text", ""))


def matches_output_minimum(source, minimum):
    """Only a minimum-output goal can make surplus candidates optional.

    A model-supplied glob does not make the original computation optional.
    Do not infer a smaller count from a looser glob or ignore a second goal.
    """
    text = (source or {}).get("text", "").strip()
    if not text or len(text) > 2048:
        return False
    if cn := re.fullmatch(
            r"(?:至少(?:生成|输出|交付|创建)|(?:生成|输出|交付|创建)至少)\s*(\d+|一|两|二|三|四|五)"
            r"\s*[个份条项]\s*(?:新的?)?(?:有效的?)?(?:文本|数据|输出)?(?:文件|结果|样本)\s*。?", text):
        count = cn[1].replace("两", "二")
        return minimum >= (int(count) if count.isdecimal() else "零一二三四五".index(count))
    # Accept only the count and a bounded optional-candidate clause.
    # Arbitrary modifiers can be units, formats, or part of the number
    # ("one hundred"). Do not discard unknown constraints as filler.
    goal, _, tail = text.partition(". ")
    if tail and not re.fullmatch(
            r"(?:additional|extra|other)\s+(?:candidate\s+)?(?:attempts|trials|candidates)\s+are optional"
            r"(?::\s*(?:failed|unsuccessful) candidates need not be delivered"
            r"(?:,\s*but (?:retain|record|keep) (?:their )?(?:actual )?failures"
            r"(?: in the (?:execution record|log))?)?)?\.?", tail, re.I):
        return False
    match = re.fullmatch(
        r"(?:produce|create|generate|write|deliver|save)\s+at least\s+"
        r"(\d+|\w+|the requested number of)\s+(?:new\s+)?(?:valid\s+)?(?:text\s+)?"
        r"(?:files?|outputs?|results?|samples?|candidates?)\.?", goal, re.I)
    if not match:
        return False
    count = match[1].lower()
    if count == "the requested number of":
        return True
    if count in _SMALL:
        return minimum >= _SMALL.index(count)
    return count.isdecimal() and minimum >= int(count)


def output_reference(source, observed_paths, state, records):
    """A bare filename only. All explicit content goes through assignment()."""
    text = (source or {}).get("text", "").strip()
    if len(text) > 2048:
        return None
    directive = re.fullmatch(_OUTPUT, text.removesuffix(".").removesuffix("。"), re.IGNORECASE)
    if not directive:
        return None
    return _bound_path(directive["name"].strip("\"\x60"), observed_paths, state, records)


def _standalone_assertion(text):
    """Only a complete, closed comparison. No formulas from a larger task."""
    if len(text) > 512:
        return None
    statement = re.fullmatch(
        r"(?:(?:run (?:an? )?(?:arithmetic )?self-test (?:confirming|checking)|verify|check|confirm)"
        r"(?: that)?\s+|(?:验证|检查|确认)\s*)"
        r"(?P<expr>[\d\s()+*/%<>=!.-]+(?:(?:equals|等于)[\d\s()+*/%.-]+)?)"
        r"(?:[;；]\s*(?:no (?:result )?file is required|无需文件))?[.。]?",
        text.strip(), re.IGNORECASE)
    if not statement:
        return None
    expr = re.sub("equals|等于", "==", statement["expr"], flags=re.IGNORECASE)
    try:
        test = ast.parse(expr.strip().removesuffix("."), mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return None
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return None
    # Integer literals and pure operators only. Never evaluate task or model code.
    for node in ast.walk(test):
        if isinstance(node, ast.Constant) and type(node.value) is int:
            continue
        if not isinstance(node, (ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
                                 ast.UnaryOp, ast.UAdd, ast.USub, ast.BinOp, ast.Add, ast.Sub,
                                 ast.Mult, ast.FloorDiv, ast.Mod)):
            return None
    return ast.dump(test)


def independent_check(interpreted, checks):
    """Bind an executed, unconditional assertion to the frozen standalone goal.

    Formal checks are handled separately. Model labels, printed text, and
    bare exit codes cannot resolve a failed execution. Do not run a new check.
    """
    expected = _standalone_assertion((interpreted.get("source_task") or {}).get("text", ""))
    if not expected or not __debug__ or os.environ.get("PYTHONOPTIMIZE"):
        return None
    for row in checks:
        obs = row["evidence"]
        if (not row.get("passed") or not row.get("applicable", True) or obs.get("executed") is not True
                or obs.get("exit_code") != 0 or not obs.get("action_id")):
            continue
        command = obs.get("command") or ""
        if len(command) > 4096:
            continue
        try:
            argv = shlex.split(command)
            # A single literal invocation only, never a wrapper, -O, pipeline,
            # conditional branch, variable expansion or a quoted code example.
            if len(argv) != 3 or argv[:2] != [sys.executable, "-c"] or shlex.join(argv) != command:
                continue
            body = ast.parse(argv[2]).body
            if (body and isinstance(body[0], ast.Assert) and body[0].msg is None
                    and ast.dump(body[0].test) == expected):
                return {"basis": "task_literal", "action_id": obs["action_id"]}
        except (ValueError, SyntaxError, RecursionError):
            continue
    return None


def _bound_path(name, observed_paths, state, records):
    path = Path(name)
    if not path.name or ".." in path.parts:
        return None
    n = len(path.parts)
    candidates = [p for p in observed_paths if
                  (Path(p) == path if path.anchor else Path(*Path(p).parts[-n:]) == path)]
    # A suffix narrows the search, but does not establish the coordinate.
    # Anchor relative names to the run, project cwd or this producer's cwd.
    if len(candidates) == 1 and not path.anchor:
        target = Path(candidates[0])
        ids = {r.get("action_id") for r in observed_paths[candidates[0]]}
        roots = {Path(state.root), working_directory(state, create=False)}
        roots.update(Path(r["work_root"]) for r in records if r.get("kind") == "action_started"
                     and r.get("action_id") in ids and r.get("work_root"))
        if not any(root / path == target for root in roots):
            candidates = []
    return candidates[0] if len(candidates) == 1 else None


def bind(literal, observed_paths, taken, state, records):
    """Read only ledger coordinates. Never use the instruction as a path to open."""
    if not literal:
        return []
    name, rule = literal
    if not Path(name).name or ".." in Path(name).parts:
        return []
    key = "task_literal"
    while key in taken:
        key += "_"
    row = {"id": key, "source": "task_literal", "kind": "file", "required": False,
           "target": name, "path": _bound_path(name, observed_paths, state, records), **rule}
    if not row["path"]:
        row["content_error"] = "task_target_unresolved"
    return [row]
