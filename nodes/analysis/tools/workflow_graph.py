"""Parse and validate computational_workflow DAG (fork / join / gate).

Supports:
- **Fork**: one step → multiple child steps (parallel branches)
- **Join**: one step with multiple predecessors (AND semantics)
- **Gate**: mermaid diamond `{condition?}` nodes with conditional edges
- **Mermaid syntax**: validate + normalize labels so renderers don't error
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import pairwise, product


_INLINE_EDGE_RE = re.compile(
    r"([A-Za-z][\w]*)\s*(?:\[[^\]]*\]|\{[^}]*\})?\s*-->\s*(?:\|[^|]*\|\s*)?"
    r"([A-Za-z][\w]*)\s*(?:\[[^\]]*\]|\{[^}]*\})?",
)
_NODE_DEF_RE = re.compile(r"^\s*([A-Za-z][\w]*)\s*[\[\{]")
_GATE_NODE_RE = re.compile(r"([A-Za-z][\w]*)\s*\{")
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_PREDECESSOR_SPLIT_RE = re.compile(r"\s*(?:,|\+|∧|/|\band\b|\&)\s*", flags=re.IGNORECASE)
_EMPTY_PREDECESSOR = frozenset({"", "-", "—", "–", "n/a", "na", "none", "null", "无", "无前置"})

# Mermaid syntax helpers
_FLOWCHART_HEAD_RE = re.compile(r"^\s*(flowchart|graph)\s+(TD|TB|BT|RL|LR)\s*$", re.IGNORECASE)
_NODE_ID_RE = re.compile(r"^[A-Za-z][\w]*$")
_SQUARE_LABEL_RE = re.compile(r'([A-Za-z][\w]*)\[(?!["\'])([^\]"\']+)\]')
_DIAMOND_LABEL_RE = re.compile(r'([A-Za-z][\w]*)\{(?!["\'])([^}"\']+)\}')
_SUBGRAPH_OPEN_RE = re.compile(r"^\s*subgraph\b", re.IGNORECASE)
_RISKY_LABEL_CHARS = frozenset(":/@+&#<>()?\\|[]{}")


@dataclass
class WorkflowGraph:
    nodes: set[str] = field(default_factory=set)
    edges: list[tuple[str, str]] = field(default_factory=list)
    outgoing: dict[str, list[str]] = field(default_factory=dict)
    incoming: dict[str, list[str]] = field(default_factory=dict)
    gate_nodes: set[str] = field(default_factory=set)


@dataclass
class TaskStep:
    step_id: str
    predecessors: list[str]
    raw_predecessors: str = ""


def extract_mermaid_block(content: str) -> str | None:
    match = re.search(r"```mermaid\s*(.*?)\s*```", content, flags=re.IGNORECASE | re.DOTALL)
    return match.group(1).strip() if match else None


def _escape_mermaid_quote(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _label_needs_quotes(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if any(c in stripped for c in _RISKY_LABEL_CHARS):
        return True
    if any(ord(c) > 127 for c in stripped):
        return True
    if stripped[0].isdigit():
        return True
    return False


def _line_without_label_text(line: str) -> str:
    """Remove label payloads so structural checks don't scan inside labels."""
    cleaned = re.sub(r'\["[^"]*"\]', "[]", line)
    cleaned = re.sub(r"\[[^\]]*\]", "[]", cleaned)
    cleaned = re.sub(r'\{"[^"]*"\}', "{}", cleaned)
    cleaned = re.sub(r"\{[^}]*\}", "{}", cleaned)
    return cleaned


def normalize_mermaid_syntax(mermaid: str) -> str:
    """Quote risky node labels so Mermaid renderers don't throw Syntax Error."""
    lines: list[str] = []
    for raw_line in mermaid.splitlines():
        line = raw_line
        line = re.sub(r"(?<![\-<>])-(?![\->])>", "-->", line)
        line = re.sub(r"<(?![\-=])-(?![>])", "<--", line)

        def _quote_square(match: re.Match[str]) -> str:
            node_id, label = match.group(1), match.group(2).strip()
            if not _label_needs_quotes(label):
                return match.group(0)
            return f'{node_id}["{_escape_mermaid_quote(label)}"]'

        def _quote_diamond(match: re.Match[str]) -> str:
            node_id, label = match.group(1), match.group(2).strip()
            if not _label_needs_quotes(label):
                return match.group(0)
            return f'{node_id}{{"{_escape_mermaid_quote(label)}"}}'

        line = _SQUARE_LABEL_RE.sub(_quote_square, line)
        line = _DIAMOND_LABEL_RE.sub(_quote_diamond, line)
        lines.append(line)
    return "\n".join(lines).strip()


def validate_mermaid_syntax(mermaid: str) -> tuple[bool, list[str]]:
    """Static checks for common Mermaid Syntax Error causes."""
    issues: list[str] = []
    if not mermaid.strip():
        return False, ["mermaid 代码块为空"]

    lines = [ln.rstrip() for ln in mermaid.splitlines()]
    non_empty = [ln for ln in lines if ln.strip() and not ln.strip().startswith("%%")]
    if not non_empty:
        return False, ["mermaid 代码块为空"]

    if not _FLOWCHART_HEAD_RE.match(non_empty[0]):
        issues.append("首行必须是 flowchart TD/TB/LR 或 graph TD/TB/LR")

    subgraph_depth = 0
    for lineno, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("%%"):
            continue

        if _SUBGRAPH_OPEN_RE.match(line):
            subgraph_depth += 1
            # subgraph id with slash breaks some renderers: subgraph H1/H2
            bad_id = re.match(r"subgraph\s+([^\s\[]+/[^\s\[]+)", line, flags=re.IGNORECASE)
            if bad_id:
                issues.append(
                    f"第 {lineno} 行 subgraph ID 含 '/'（{bad_id.group(1)}），"
                    "请改为 subgraph H1_H2 [\"H1/H2\"]"
                )
        if line.lower() == "end":
            subgraph_depth = max(0, subgraph_depth - 1)

        if re.search(r"(?<![\-<>])-(?![\->])>", line):
            issues.append(f"第 {lineno} 行使用了 `-` 单箭头，应写 `-->`")

        for bracket, close in (("[", "]"), ("{", "}")):
            if line.count(bracket) != line.count(close):
                issues.append(f"第 {lineno} 行 {bracket}{close} 括号未闭合")

        structural = _line_without_label_text(line)

        for node_id in re.findall(r"\b(\d+[A-Za-z]\w*)\b", structural):
            issues.append(f"第 {lineno} 行节点 ID `{node_id}` 不能以数字开头")

        for node_id in re.findall(r"([A-Za-z][\w]*)\s*[\[\{]", structural):
            if not _NODE_ID_RE.match(node_id):
                issues.append(f"第 {lineno} 行节点 ID `{node_id}` 不合法")

        for match in _SQUARE_LABEL_RE.finditer(line):
            label = match.group(2)
            if _label_needs_quotes(label):
                issues.append(
                    f"第 {lineno} 行节点 {match.group(1)} 标签 `{label}` "
                    "含特殊字符/中文，需用双引号包裹，如 "
                    f'{match.group(1)}["{label}"]'
                )
        for match in _DIAMOND_LABEL_RE.finditer(line):
            label = match.group(2)
            if _label_needs_quotes(label):
                issues.append(
                    f"第 {lineno} 行门控 {match.group(1)} 标签 `{label}` "
                    f'需加引号: {match.group(1)}{{"{label}"}}'
                )

        # duplicate shape redefinition on same line is ok; across file we warn lightly
        pipe_count = line.count("|")
        if "-->" in line and pipe_count % 2 == 1 and re.search(r"-->\s*\|[^|]*$", line):
            issues.append(f"第 {lineno} 行边标签 `|…|` 可能未闭合")

    if subgraph_depth > 0:
        issues.append("subgraph 未闭合：缺少 end")

    # dedupe while preserving order
    seen: set[str] = set()
    deduped: list[str] = []
    for item in issues:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return len(deduped) == 0, deduped


def validate_mermaid_render_safe(content: str) -> tuple[bool, list[str], str | None]:
    """Validate mermaid syntax; return normalized block if fixable."""
    mermaid = extract_mermaid_block(content)
    if not mermaid:
        return False, ["缺少 mermaid 流程图"], None
    normalized = normalize_mermaid_syntax(mermaid)
    ok, issues = validate_mermaid_syntax(normalized)
    return ok, issues, normalized if normalized != mermaid else None


def _add_edge(graph: WorkflowGraph, src: str, dst: str) -> None:
    graph.nodes.add(src)
    graph.nodes.add(dst)
    graph.edges.append((src, dst))
    graph.outgoing.setdefault(src, [])
    if dst not in graph.outgoing[src]:
        graph.outgoing[src].append(dst)
    graph.incoming.setdefault(dst, [])
    if src not in graph.incoming[dst]:
        graph.incoming[dst].append(src)


def parse_mermaid_flowchart(mermaid: str) -> WorkflowGraph:
    graph = WorkflowGraph()
    for raw_line in mermaid.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("flowchart", "graph", "subgraph", "end", "style", "class", "linkStyle")):
            continue
        if line.startswith("direction "):
            continue

        for gate_id in _GATE_NODE_RE.findall(line):
            graph.gate_nodes.add(gate_id)
            graph.nodes.add(gate_id)

        node_match = _NODE_DEF_RE.match(line)
        if node_match:
            graph.nodes.add(node_match.group(1))

        position = 0
        while match := _INLINE_EDGE_RE.search(line, position):
            _add_edge(graph, match.group(1), match.group(2))
            # The destination can immediately start the next edge in A --> B --> C.
            position = match.start(2)
    return graph


def normalize_step_id(raw: str) -> str:
    """Strip balanced Markdown presentation around an identifier, preserving its spelling."""
    token = raw.strip()
    while match := re.fullmatch(r"(`+|\*{1,3}|_{1,3})(.+?)\1", token):
        token = match.group(2).strip()
    return token


_NUMBERED_STEP = re.compile(r"([A-Za-z_]+)([0-9]+)([A-Za-z_]*)")


def _grouped_steps(steps: dict[str, TaskStep]) -> dict[str, tuple[str, int, int, str]]:
    """A range groups named steps but does not specify their internal dependency edges."""
    groups = {}
    for label in steps:
        bounds = re.split(r"\s*(?:[–—]|\.\.|-)\s*", label, maxsplit=1)
        if len(bounds) != 2:
            continue
        lo, hi = (_NUMBERED_STEP.fullmatch(bound) for bound in bounds)
        if lo and hi and lo[1] == hi[1] and lo[3] == hi[3] and int(lo[2]) <= int(hi[2]):
            groups[label] = (lo[1], int(lo[2]), int(hi[2]), lo[3])
    return groups


def _parse_predecessors(raw: str) -> list[str]:
    text = (raw or "").strip()
    if text.lower() in _EMPTY_PREDECESSOR:
        return []
    parts = [p.strip() for p in _PREDECESSOR_SPLIT_RE.split(text) if p.strip()]
    cleaned: list[str] = []
    for part in parts:
        token = normalize_step_id(part)
        if token.lower() in _EMPTY_PREDECESSOR:
            continue
        # Conditional dependency, e.g. S2(fail), still refers to step S2.
        conditional = re.fullmatch(
            r"(.+?)(?:\s*[(（][^()（）]+[)）]|\s+(?:pass(?:ed)?|fail(?:ed)?|成功|失败|通过|未通过))",
            token, re.IGNORECASE,
        )
        cleaned.append(normalize_step_id(conditional[1]) if conditional else token)
    return cleaned


def _find_predecessor_column(cells: list[str]) -> int | None:
    for idx, cell in enumerate(cells):
        lower = cell.strip().lower()
        if "前置" in cell or "predecessor" in lower or "depends" in lower or "dependenc" in lower or "prerequisite" in lower or "依赖" in cell:
            return idx
    return None


def step_id_column(cells: list[str]) -> int | None:
    for idx, cell in enumerate(cells):
        label = cell.strip(" `*").lower().replace("_", " ")
        if label in {"step", "step id", "task id", "步骤", "步骤编号", "步骤id", "步骤 id"}:
            return idx
    return None


def parse_task_tables(content: str) -> dict[str, TaskStep]:
    steps: dict[str, TaskStep] = {}
    lines = content.splitlines()
    idx = 0
    while idx < len(lines):
        row_match = _TABLE_ROW_RE.match(lines[idx])
        if not row_match:
            idx += 1
            continue

        header_cells = [c.strip() for c in row_match.group(1).split("|")]
        id_col = step_id_column(header_cells)
        if id_col is None:
            idx += 1
            continue

        pred_col = _find_predecessor_column(header_cells)
        if pred_col is None:
            idx += 1
            continue

        idx += 1
        if idx < len(lines) and _TABLE_ROW_RE.match(lines[idx]):
            sep_cells = [c.strip() for c in _TABLE_ROW_RE.match(lines[idx]).group(1).split("|")]
            if all(set(c) <= {"-", ":", " "} for c in sep_cells if c):
                idx += 1

        while idx < len(lines):
            row_match = _TABLE_ROW_RE.match(lines[idx])
            if not row_match:
                break
            cells = [c.strip() for c in row_match.group(1).split("|")]
            if len(cells) <= max(id_col, pred_col):
                break
            step_id = normalize_step_id(cells[id_col])
            if not step_id or step_id.lower() in {"step id", "step_id", "步骤"}:
                idx += 1
                continue
            raw_pred = cells[pred_col]
            predecessors = _parse_predecessors(raw_pred)
            if step_id in steps:
                merged = list(dict.fromkeys(steps[step_id].predecessors + predecessors))
                steps[step_id] = TaskStep(
                    step_id=step_id,
                    predecessors=merged,
                    raw_predecessors=steps[step_id].raw_predecessors or raw_pred,
                )
            else:
                steps[step_id] = TaskStep(
                    step_id=step_id,
                    predecessors=predecessors,
                    raw_predecessors=raw_pred,
                )
            idx += 1
    return steps


def _dependency_edges_from_steps(steps: dict[str, TaskStep]) -> list[tuple[str, str]]:
    edges: list[tuple[str, str]] = []
    for step_id, step in steps.items():
        for pred in step.predecessors:
            if pred in steps:
                edges.append((pred, step_id))
    return edges


def find_cycles(nodes: set[str], edges: list[tuple[str, str]]) -> list[list[str]]:
    """Return dependency cycles as node lists (pred → step direction)."""
    graph: dict[str, list[str]] = {n: [] for n in nodes}
    for src, dst in edges:
        graph.setdefault(src, []).append(dst)
        graph.setdefault(dst, graph.get(dst, []))

    color: dict[str, int] = {n: 0 for n in nodes}  # 0=unseen 1=stack 2=done
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in color:
                color[nxt] = 0
            state = color.get(nxt, 0)
            if state == 1:
                start = stack.index(nxt)
                cycle = stack[start:] + [nxt]
                if cycle not in cycles:
                    cycles.append(cycle)
            elif state == 0:
                dfs(nxt)
        stack.pop()
        color[node] = 2

    for node in nodes:
        if color.get(node, 0) == 0:
            dfs(node)
    return cycles


def _format_cycle(cycle: list[str]) -> str:
    if len(cycle) <= 1:
        return " → ".join(cycle)
    body = " → ".join(cycle[:-1])
    if cycle[0] == cycle[-1]:
        return f"{body} → {cycle[0]} (环)"
    return " → ".join(cycle)


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TEXT_ARROW = re.compile(r"(?:[-─━]+>|→|⟶|⟹|⇒)")
_DRAWING = re.compile(r"[│┬└┌┤├┴┐┘]|^\s*\|\s*$|\+[-=]{2,}\+")
_BARE_LABEL = re.compile(r"[\w.-]+")
_TEXT_FENCES = {"", "txt", "text", "plaintext", "ascii", "diagram", "flowchart"}
_OTHER_DIAGRAMS = {"dot", "graphviz", "plantuml", "d2", "graph"}


def _text_diagram_blocks(content: str, steps: dict[str, TaskStep]):
    """Yield fenced diagrams and standalone unfenced step chains, excluding code and tables."""
    lines = content.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        fence = _FENCE.match(line)
        if fence:
            start = index + 1
            marker = fence[1]
            language = fence[2].strip().split(maxsplit=1)[0].lower() if fence[2].strip() else ""
            index = start
            closing = re.compile(rf"^ {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t]*$")
            while index < len(lines) and not closing.fullmatch(lines[index]):
                index += 1
            block = lines[start:index]
            if language in _OTHER_DIAGRAMS:
                yield start, block, False
            elif language in _TEXT_FENCES:
                # Ordinary code/log excerpts sometimes contain arrows. A named diagram,
                # box drawing or an arrow endpoint that is an actual step locates a workflow.
                if language in {"ascii", "diagram", "flowchart"} or any(
                    _looks_like_diagram_line(row, steps) for row in block
                ):
                    yield start, block, True
            index += 1
            continue
        # A standalone literal chain outside a fence can also describe the workflow.
        # Prose, protocol tables and snippets of code are not dependency declarations.
        if not line.lstrip().startswith("|") and _TEXT_ARROW.search(line):
            start = index
            while index < len(lines) and _TEXT_ARROW.search(lines[index]) and all(
                _diagram_ids(part, steps) for part in _TEXT_ARROW.split(lines[index])
            ):
                index += 1
            if index != start:
                yield start, lines[start:index], True
                continue
        index += 1


def _looks_like_diagram_line(line: str, steps: dict[str, TaskStep]) -> bool:
    if _DRAWING.search(line):
        return True
    parts = _TEXT_ARROW.split(line)
    return len(parts) > 1 and (
        any(_diagram_ids(part, steps) for part in parts)
        or all(_BARE_LABEL.fullmatch(part.strip()) for part in parts)
    )


def _diagram_ids(segment: str, steps: dict[str, TaskStep]) -> list[str]:
    ids = [normalize_step_id(part) for part in re.split(r"[,，]", segment)]
    return ids if all(identifier in steps for identifier in ids) else []


def _inspect_text_diagrams(content: str, steps: dict[str, TaskStep], issues: list[str]) -> list[dict]:
    """Compare only literal direct edges. Never infer edges from layout, prose or branch labels."""
    reports = []
    table_edges = set(_dependency_edges_from_steps(steps))
    for start, lines, supported in _text_diagram_blocks(content, steps):
        checked: set[tuple[str, str]] = set()
        unresolved = []
        for number, line in enumerate(lines, start + 1):
            if not line.strip():
                continue
            segments = [_diagram_ids(part, steps) for part in _TEXT_ARROW.split(line)] if supported else []
            complete = len(segments) >= 2 and all(segments)
            for parents, children in pairwise(segments):
                if len(parents) > 1 and len(children) > 1:
                    # Two lists could describe paired or all-to-all edges.
                    complete = False
                    continue
                for source, target in product(parents, children):
                    if (source, target) in checked:
                        continue
                    checked.add((source, target))
                    if source not in steps[target].predecessors:
                        issues.append(
                            f"第 {number} 行文本流程图的直接边 {source} → {target} 与任务表不一致；"
                            f"{target} 的表列前置为 {steps[target].raw_predecessors or '空'}"
                        )
            if not complete:
                unresolved.append(number)
        # A summary diagram need not repeat all table edges. Treat omitted or
        # unreadable portions as unverified, not inconsistent or confirmed.
        table_only = table_edges - checked
        reports.append({
            "first_line": start + 1,
            "checked_edges": sorted(checked),
            "unverified_lines": unresolved,
            "table_edges_not_verified": sorted(table_only),
            "fully_compared": bool(checked) and not unresolved and not table_only,
        })
    return reports


def validate_workflow_dag(content: str) -> tuple[bool, list[str], dict]:
    """Inspect represented dependencies and record which diagram edges could be compared."""
    issues: list[str] = []
    meta: dict = {
        "fork_nodes": [],
        "join_nodes": [],
        "gate_nodes": [],
        "n_steps": 0,
        "n_edges": 0,
    }

    mermaid = extract_mermaid_block(content)
    steps = parse_task_tables(content)
    graph = WorkflowGraph()
    diagrams = _inspect_text_diagrams(content, steps, issues)
    if diagrams:
        meta["text_diagrams"] = diagrams
    meta["represented"] = bool(mermaid or steps or diagrams)
    meta["table_only"] = bool(steps and not mermaid and not diagrams)
    if mermaid:
        syntax_ok, syntax_issues, _ = validate_mermaid_render_safe(content)
        if not syntax_ok:
            return False, issues + [f"mermaid 语法: {i}" for i in syntax_issues], meta
        graph = parse_mermaid_flowchart(normalize_mermaid_syntax(mermaid))
    elif not steps:
        return False, [], meta

    meta["gate_nodes"] = sorted(graph.gate_nodes)
    meta["n_steps"] = len(steps)
    meta["n_edges"] = len(graph.edges)

    all_step_ids = set(steps)
    # A condition node that is also a named executable stage must obey that
    # stage's dependencies, including cycles and edges to its consumers.
    routing_gates = graph.gate_nodes - all_step_ids
    groups = _grouped_steps(steps)
    meta["grouped_steps"] = sorted(groups)
    grouped_ids = set()
    for ref in graph.nodes | {pred for step in steps.values() for pred in step.predecessors}:
        point = _NUMBERED_STEP.fullmatch(ref)
        if point and ref not in steps and any(
            point[1] == prefix and point[3] == suffix and lo <= int(point[2]) <= hi
            for prefix, lo, hi, suffix in groups.values()
        ):
            grouped_ids.add(ref)
    for step in steps.values():
        for pred in step.predecessors:
            if pred not in all_step_ids and pred not in grouped_ids and pred not in routing_gates:
                issues.append(
                    f"{step.step_id} 的前置步骤 {pred} 不存在于任务表"
                )

    table_cycles = find_cycles(all_step_ids, _dependency_edges_from_steps(steps))
    if table_cycles:
        meta["cycles"] = table_cycles
        for cycle in table_cycles[:3]:
            issues.append(
                f"任务表存在循环依赖: {_format_cycle(cycle)}；"
                "门控回退请用 S8b→S9b 独立链，勿把下游 Step 列为回退 Step 的前置"
            )
    else:
        meta["cycles"] = []

    mermaid_exec_nodes = set(graph.nodes) - routing_gates
    mermaid_cycles = find_cycles(mermaid_exec_nodes, graph.edges)
    if mermaid_cycles:
        meta["mermaid_cycles"] = mermaid_cycles
        for cycle in mermaid_cycles[:3]:
            issues.append(
                f"mermaid 存在循环边: {_format_cycle(cycle)}；"
                "回退请画成 S8b→S9b→S10b 无环支链，不要 S8b→S9→…→S8b"
            )
    else:
        meta["mermaid_cycles"] = []

    if not steps or not mermaid:
        return not issues, issues, meta

    reported_edges: set[tuple[str, str]] = set()
    # Fork: out-degree >= 2 to non-gate children (gate 菱形只做条件路由，不要求写入任务表)
    for node, children in graph.outgoing.items():
        if node in routing_gates:
            continue
        non_gate_children = [c for c in children if c not in routing_gates]
        if len(non_gate_children) < 2:
            continue
        meta["fork_nodes"].append({
            "node": node,
            "children": non_gate_children,
        })
        for child in non_gate_children:
            if child in grouped_ids:
                continue
            if child not in steps:
                issues.append(
                    f"mermaid 分叉 {node} → {child}，但任务表缺少 Step {child}"
                )
                continue
            if node not in steps[child].predecessors:
                reported_edges.add((node, child))
                issues.append(
                    f"分叉节点 {node} 衍生 {child}，但 {child} 的前置步骤未包含 {node} "
                    f"(当前: {steps[child].raw_predecessors or '空'})"
                )

    # Join: in-degree >= 2 from non-gate parents
    for node, parents in graph.incoming.items():
        if node in routing_gates:
            continue
        non_gate_parents = [p for p in parents if p not in routing_gates]
        if len(non_gate_parents) < 2:
            continue
        meta["join_nodes"].append({
            "node": node,
            "parents": non_gate_parents,
        })
        if node in grouped_ids:
            continue
        if node not in steps:
            issues.append(
                f"mermaid 汇合 {', '.join(non_gate_parents)} → {node}，但任务表缺少 Step {node}"
            )
            continue
        missing = [p for p in non_gate_parents if p not in steps[node].predecessors]
        if missing:
            reported_edges.update((parent, node) for parent in missing)
            issues.append(
                f"汇合节点 {node} 需要多前置 {non_gate_parents}，"
                f"任务表缺少: {', '.join(missing)} "
                f"(当前: {steps[node].raw_predecessors or '空'})"
            )

    # Compare each represented table dependency, including a single wrong parent.
    join_seen: set[str] = {j["node"] for j in meta["join_nodes"]}
    for step_id, step in steps.items():
        if step_id not in graph.nodes:
            continue
        if len(step.predecessors) >= 2 and step_id not in join_seen:
            meta["join_nodes"].append({
                "node": step_id,
                "parents": step.predecessors,
                "source": "task_table",
            })
            join_seen.add(step_id)
        mermaid_parents = [
            p for p in graph.incoming.get(step_id, [])
            if p not in routing_gates
        ]
        # A condition node can sit between the actual executable stages.
        reachable_parents = set(mermaid_parents)
        gates = set(graph.incoming.get(step_id, ())) & routing_gates
        seen_gates = set()
        while gates:
            gate = gates.pop()
            if gate in seen_gates:
                continue
            seen_gates.add(gate)
            gate_parents = set(graph.incoming.get(gate, ()))
            reachable_parents.update(gate_parents - routing_gates)
            gates.update(gate_parents & routing_gates)
        for pred in step.predecessors:
            if pred in routing_gates:
                continue
            if pred not in reachable_parents and pred in graph.nodes:
                issues.append(
                    f"{step_id} 任务表声明前置 {pred}，但 mermaid 缺少边 {pred} --> {step_id}"
                )
    # Mermaid edges → table predecessors (skip gate sources/targets)
    for src, dst in graph.edges:
        if dst in routing_gates or src in routing_gates or (src, dst) in reported_edges:
            continue
        if dst not in steps:
            continue
        if src not in steps[dst].predecessors and src in all_step_ids:
            issues.append(
                f"mermaid 边 {src} --> {dst} 未反映在 {dst} 的前置步骤 "
                f"(当前: {steps[dst].raw_predecessors or '空'})"
            )

    passed = len(issues) == 0
    return passed, issues, meta
