"""Bounded, nonblocking diagnostics for explicit numerical printed equalities.

This is arithmetic, not a checker of scientific meaning, denominators or evidence.
Ambiguous notation, symbolic expressions and image-only text remain unchecked.
"""
from __future__ import annotations

import ast
import re
from decimal import Decimal, DecimalException, localcontext


# Each replacement preserves character offsets into the original PDF text.
_PRODUCT_SIGNS = str.maketrans({"·": "*", "⋅": "*", "×": "*", "÷": "/"})
_OTHER_OPERATORS = frozenset("+-*/^−±∓∕∗⊗")
_NUM = r"(?:\d{1,30}(?:\.\d{0,30})?|\.\d{1,30})(?:[eE][+\-]?\d{1,5})?"
_ATOM = r"\({0,6}[+\-]?" + _NUM + r"\){0,6}"
_EQUALITY = re.compile(
    r"(?<![\w.−])(?P<left>" + _ATOM + r"(?:[ \t]*[+\-*/][ \t]*" + _ATOM + r"){1,12})[ \t]*="
    r"[ \t]*(?P<right>[+\-]?" + _NUM + r")"
    r"(?P<percent>[ \t]*%)?(?![ \t]*%)(?![\w])")


# A count pair is often followed by the first count's share of the total.
# Keep this as a denominator question, separate from impossible arithmetic.
_COUNT_PAIR = re.compile(
    r"(?<![\w.:∶：/−+\-])(?P<a>0|[1-9]\d{0,15})[ \t]*[:∶：][ \t]*(?P<b>0|[1-9]\d{0,15})"
    r"[ \t]*=[ \t]*(?P<value>(?:0?\.\d{1,12}|\d{1,3}(?:\.\d{1,12})?))"
    r"(?P<percent>[ \t]*%)?(?![ \t]*%)(?![\w:∶：/]|\.\d)")


_PAIR_CONTINUATION = re.compile(r"[ \t]*[+*/^−±∓∕∗⊗:∶：=\-]")


def _denominator_questions(pages):
    questions = []
    for page, text in enumerate(pages, 1):
        for match in _COUNT_PAIR.finditer(text):
            if _PAIR_CONTINUATION.match(text, match.end()):
                continue
            a, b = Decimal(match["a"]), Decimal(match["b"])
            if not a or not b or not (match["percent"] or "." in match["value"]):
                continue
            scale = 100 if match["percent"] else 1
            reported = Decimal(match["value"]) / scale
            tolerance = Decimal(5).scaleb(Decimal(match["value"]).as_tuple().exponent - 1) / scale
            ratio, share = a / b, a / (a + b)
            if abs(share - reported) <= tolerance < abs(ratio - reported):
                questions.append({"page": page, "expression": match.group(),
                    "ratio_first_to_second": str(ratio), "share_of_total": str(share),
                    "note": "The printed value agrees with first/(first+second), while first/second differs. Check the intended measure and state the denominator explicitly."})
                if len(questions) == 32:
                    return questions
    return questions


_OUTCOME = r"(?P<verb>fails?|failed|passes|pass|passed|succeeds?|succeeded)"
_COUNTS = (r"(?P<count>[0-9]{1,9})(?:\s+(?:out\s+)?of\s+|\s*/\s*)(?P<total>[0-9]{1,9})\s+"
           r"(?P<unit>samples?|cells?|cases?|trials?|participants?|patients?|studies|experiments?|"
           r"runs?|conditions?|sites?|datasets?|subjects?|replicates?|tests?|trajectories)")
_OUTCOME_COUNTS = (
    re.compile(r"\b" + _OUTCOME + r"\s+(?:in|for|on)\s+" + _COUNTS + r"\b", re.I),
    re.compile(r"\b" + _COUNTS + r"\s+" + _OUTCOME + r"\b", re.I),
)


def printed_outcome_count_questions(pages: list[str]) -> list[dict]:
    """Locate comparable wording across pages. Equal totals can describe different groups."""
    groups = {}
    for page, raw in enumerate(pages, 1):
        text = " ".join(raw.split())
        for pattern in _OUTCOME_COUNTS:
            for match in pattern.finditer(text):
                if re.search(r"\b(?:not|never)\s+$", text[max(0, match.start()-14):match.start()], re.I):
                    continue
                verb = match["verb"].lower()
                outcome = "fail" if verb.startswith("fail") else "pass" if verb.startswith("pass") else "succeed"
                key = (outcome, int(match["total"]), match["unit"].lower())
                count = int(match["count"])
                if count > key[1] or key[1] == 0:
                    continue
                locations = groups.setdefault(key, {})
                locations.setdefault((page, count), {
                    "page": page, "count": count,
                    "text": text[max(0, match.start()-85):match.end()+65],
                })
    questions = []
    for (outcome, total, unit), locations in groups.items():
        if len({page for page, _ in locations}) < 2 or len({count for _, count in locations}) < 2:
            continue
        questions.append({"outcome": outcome, "total": total, "unit": unit,
                          "passages": list(locations.values()),
                          "scope": "Check whether these passages describe the same criterion and population. "
                                   "Verify against the original results or clarify differing conditions."})
    return questions


def _number(expression: str) -> Decimal:
    tree = ast.parse(expression, mode="eval")
    if len(list(ast.walk(tree))) > 40:
        raise ValueError("Expression too large")

    def value(node):
        if isinstance(node, ast.Expression):
            return value(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in {int, float}:
            return Decimal(ast.get_source_segment(expression, node))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return value(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        if isinstance(node, ast.BinOp):
            left, right = value(node.left), value(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
        raise ValueError("Not a plain numerical expression")

    result = value(tree)
    if not result.is_finite():
        raise ValueError("Not finite")
    return result


_ORDER_NUMBER = r"[+\-−]?(?:\d{1,30}(?:\.\d{1,30})?|\.\d{1,30})(?:[eE][+\-]?\d{1,4})?"
_ORDER_UNIT = r"(?:%|‰|[a-zA-Zµμ°]{1,20}(?:/[a-zA-Zµμ]{1,10})?)"
_ORDER_WORD = {"above": ">", "below": "<", "exceeds": ">", "at least": ">=", "at most": "<=",
               "大于": ">", "小于": "<", "高于": ">", "低于": "<", "不大于": "<=", "不小于": ">=", "larger": ">", "greater": ">", "higher": ">", "smaller": "<", "less": "<", "lower": "<"}
_ORDER = re.compile(
    rf"(?<![\w.,])(?P<left>{_ORDER_NUMBER})(?P<lu>[ \t]*{_ORDER_UNIT})?"
    r"(?:[ \t]*(?P<symbol><=|>=|[<>≤≥])[ \t]*|\s*(?P<zh>不大于|不小于|大于|小于|高于|低于)\s*|"
    r"\s+(?:(?:is|was|are|were)\s+(?P<bound>above|below|at least|at most)|(?P<exceeds>exceeds))\s+|"
    r"\s+(?:is|was|are|were)\s+(?P<word>larger|greater|higher|smaller|less|lower)\s+than\s+"
    r"(?:(?:the|a|an)\s+(?:(?:whole|total|reported|observed|reference)\s+)?"
    r"(?:value|shift|change|deviation|difference|baseline|threshold|limit|estimate)\s+of\s+)?)"
    rf"(?P<right>{_ORDER_NUMBER})(?![.\d]\d)(?P<ru>[ \t]*{_ORDER_UNIT})?(?![\w/])", re.I)
# A sentence can continue directly after the right operand.
_CONNECTIVES = {"and", "or", "but", "so", "whereas", "although", "which", "when", "in", "for", "on", "at", "under"}
_LITERAL_UNITS = set("% ‰ s ms μs µs ns min h days hours seconds m km cm mm nm µm μm g kg mg µg μg "
                     "L mL K °C Hz kHz MHz GHz Pa kPa MPa N J kJ W kW V mV A mA m/s km/h "
                     "samples cases cells counts trials units events items participants runs".split())
_ORDER_ADJACENT = _OTHER_OPERATORS | set("<>≤≥=–—±~≈:")


def _order_resolution(value, literal):
    return Decimal(5).scaleb(value.as_tuple().exponent - 1) if "." in literal or "e" in literal.lower() else 0



def printed_order_observations(pages):
    findings, questions = [], []
    for page, raw in enumerate(pages, 1):
        # Permit line wrapping within a sentence. Retain blank/column boundaries
        # from the layout extraction so unrelated table columns are not joined.
        for block in re.split(r"\n[ \t]*\n|[ \t]{3,}", raw):
            text = " ".join(block.split())
            for m in _ORDER.finditer(text):
                before = text[max(0, m.start()-80):m.start()].rstrip()
                after = text[m.end():m.end()+60].lstrip()
                left_unit, right_unit = ((m[k] or "").strip() for k in ("lu", "ru"))
                end = m.end()
                if right_unit.lower() in _CONNECTIVES:
                    right_unit, end = "", m.end("right")
                if (before and before[-1] in _ORDER_ADJACENT
                        or after and after[0] in _ORDER_ADJACENT
                        or re.match(r"\d|[,\.]\d|[²³⁰¹⁴⁵⁶⁷⁸⁹]|(?:per|squared|cubed)\b", after, re.I)
                        or re.search(r"(?:\b(?:between|from|approximately|about|if|whether|suppose|assuming|false that)|[≈~])\s*$", before, re.I)):
                    continue
                left, right = (Decimal(m[k].replace("−", "-")) for k in ("left", "right"))
                word = m["word"] or m["bound"] or m["exceeds"] or m["zh"]
                op = _ORDER_WORD[word.lower()] if word else {"≥": ">=", "≤": "<="}.get(m["symbol"], m["symbol"])
                row = {"page": page, "expression": text[m.start():end], "operator": op,
                       "left_value": str(left), "right_value": str(right), "left_unit": left_unit, "right_unit": right_unit,
                       "context": text[max(0, m.start()-65):min(len(text), end+65)]}
                if left_unit != right_unit:
                    questions.append({**row, "note": "Units differ or appear on only one side. Check the common scale before comparing."})
                elif left_unit and left_unit not in _LITERAL_UNITS:
                    questions.append({**row, "note": "The label could be a symbol or an unknown unit. Verify its meaning before comparing."})
                elif not {"<": left < right, ">": left > right, "<=": left <= right, ">=": left >= right}[op]:
                    uncertainty = _order_resolution(left, m["left"]) + _order_resolution(right, m["right"])
                    if uncertainty and abs(left - right) <= uncertainty:
                        questions.append({**row, "note": "The displayed order may depend on rounding. Check the unrounded operands."})
                    else:
                        findings.append({**row, "note": "The printed numbers contradict this order on a common scale. Check their units and scientific interpretation in context."})
                if len(findings) + len(questions) >= 32:
                    return {"order_findings": findings, "order_questions": questions, "order_truncated": True}
    return {"order_findings": findings, "order_questions": questions}


def printed_arithmetic_observations(pages: list[str]) -> dict:
    findings, examined, skipped = [], 0, 0
    denominator_questions = _denominator_questions(pages)
    orders = printed_order_observations(pages)
    with localcontext() as context:
        context.prec = 50
        for page, text in enumerate(pages, 1):
            normalized = text.translate(_PRODUCT_SIGNS)
            for match in _EQUALITY.finditer(normalized):
                # Do not evaluate a numeric suffix of a larger unsupported
                # expression, or a numeric prefix of the right hand side.
                start, end = match.span()
                while start and normalized[start - 1] in " \t":
                    start -= 1
                while end < len(normalized) and normalized[end] in " \t":
                    end += 1
                if ((start and normalized[start - 1] in _OTHER_OPERATORS)
                        or (end < len(normalized) and normalized[end] in _OTHER_OPERATORS)):
                    continue
                expression = match["left"].strip()
                if not any(op in expression for op in ("/", "*", "+", "-")):
                    continue
                try:
                    left = _number(expression)
                    right = Decimal(match["right"])
                    # A printed decimal may be rounded. Integer equalities
                    # retain their exact interpretation; no '%' denominator is guessed.
                    tolerance = (Decimal(5).scaleb(right.as_tuple().exponent - 1)
                                 if match["percent"] or any(ch in match["right"].lower() for ch in (".", "e")) else Decimal(0))
                    if match["percent"]:
                        right /= 100
                        tolerance /= 100
                    examined += 1
                    epsilon = max(abs(left), abs(right), Decimal(1)) * Decimal("1e-12")
                    if abs(left - right) > tolerance + epsilon:
                        findings.append({"page": page, "expression": text[match.start():match.end()].strip(),
                            "left_value": str(left), "right_value": str(right),
                            "printed_rounding_tolerance": str(tolerance),
                            "note": "The literal numerical equality does not hold. Check the intended denominator/notation against the scientific sources; do not change data to fit it."})
                except (SyntaxError, TypeError, ValueError, DecimalException):
                    skipped += 1
                if examined + skipped >= 200:
                    return {**orders, "equalities_examined": examined, "skipped_candidates": skipped,
                            "findings": findings, "denominator_questions": denominator_questions, "truncated": True,
                            "scope": "Limited literal arithmetic, not scientific verification."}
    return {**orders, "equalities_examined": examined, "skipped_candidates": skipped, "findings": findings,
            "denominator_questions": denominator_questions,
            "scope": "Only explicit simple printed equations and numerical orders on comparable scales, allowing printed rounding. Symbolic, ambiguous and image-only expressions are unchecked. No scientific pass is inferred."}
