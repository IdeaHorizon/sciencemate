"""Insert runtime helpers without invalidating valid Python module headers."""
import ast


def prepend(source: str, helper: str) -> str:
    tree = ast.parse(source)
    header = None
    for index, statement in enumerate(tree.body):
        if (index == 0 and isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)):
            header = statement
        elif isinstance(statement, ast.ImportFrom) and statement.module == "__future__":
            header = statement
        else:
            break
    raw = source.encode("utf-8")
    position = 0
    if header is not None:
        lines = raw.splitlines(keepends=True)
        position = sum(map(len, lines[:header.end_lineno - 1])) + header.end_col_offset
    before, after = raw[:position].decode(), raw[position:].decode()
    if after.startswith(";"):
        after = after[1:].lstrip(" \t")
    return before + ("\n" if before else "") + helper.rstrip() + "\n" + after
