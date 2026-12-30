"""Cheap leads for independent review. Never execute a submitted program.

For a literal table of experiment arms, find pairs whose varying fields
appear only *after* a local computation or as diagnostic arguments. This
observes syntax, not runtime effects. Hidden state, aliases, decorators and
intentional evaluation-only interventions require independent interpretation.
"""
from __future__ import annotations

import ast
from itertools import combinations


def _names(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _diagnostic(call):
    return (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            and call.func.id in ("log", "print"))


def _substantive_names(node):
    used = set()
    stack = [node]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Expr) and _diagnostic(node.value):
            continue
        if isinstance(node, ast.Name):
            used.add(node.id)
        stack.extend(ast.iter_child_nodes(node))
    return used


def _logging_arguments(fn):
    parameters = fn.args.posonlyargs + fn.args.args
    used = _substantive_names(fn)
    return {i for i, arg in enumerate(parameters) if arg.arg not in used}


def _leads(loop, table, functions):
    if not isinstance(loop.target, (ast.List, ast.Tuple)) or not isinstance(table, (ast.List, ast.Tuple)):
        return
    fields = [n.id for n in loop.target.elts if isinstance(n, ast.Name)]
    if (len(fields) != len(loop.target.elts) or len(set(fields)) != len(fields)
            or not 2 <= len(fields) <= 16 or not 2 <= len(table.elts) <= 32):
        return
    rows = []
    for row in table.elts:
        if (not isinstance(row, (ast.Tuple, ast.List)) or len(row.elts) != len(fields)
                or not all(isinstance(item, ast.Constant) for item in row.elts)):
            return
        rows.append([item.value for item in row.elts])
    before = set()
    for i, stmt in enumerate(loop.body):
        call = stmt.value if isinstance(stmt, ast.Assign) else None
        if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id in functions and i + 1 < len(loop.body)):
            fn = functions[call.func.id]
            ignored = _logging_arguments(fn)
            active = before.union(*(_names(arg) for n, arg in enumerate(call.args)
                                    if n not in ignored or not isinstance(arg, ast.Name)),
                                  *(_names(k.value) for k in call.keywords))
            later = set().union(*(_names(s) for s in loop.body[i + 1:]))
            for a, b in combinations(range(len(rows)), 2):
                delta = {k for k, x, y in zip(fields, rows[a], rows[b]) if x != y}
                late = (delta & later) - _names(stmt) - before
                if late and not active.intersection(delta):
                    yield dict(table_line=table.lineno, rows=[a + 1, b + 1],
                               call=fn.name, call_line=call.lineno, definition=fn.lineno,
                               varied=sorted(delta), first_used_later=sorted(late))
                    break
        before.update(_substantive_names(stmt))


def late_factors(text):
    """Return bounded leads only. No inference from equal predictions."""
    if len(text) > 96_000:
        return []
    try:
        tree = ast.parse(text)
        functions = {f.name: f for f in tree.body if isinstance(f, ast.FunctionDef)}
        hits = []
        for scope in [tree, *functions.values()]:
            tables = {}
            for node in scope.body:
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    tables[node.targets[0].id] = node.value
                if isinstance(node, ast.For):
                    table = tables.get(node.iter.id) if isinstance(node.iter, ast.Name) else node.iter
                    hits.extend(_leads(node, table, functions))
                    if len(hits) >= 4:
                        return hits[:4]
        return hits
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return []
