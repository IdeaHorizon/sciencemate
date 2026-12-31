"""Non-executable literal arithmetic for manuscript checks and exact calculations."""

from __future__ import annotations

import ast
import re
from decimal import Decimal
from fractions import Fraction

MAX_EXPRESSION = 512
MAX_PLACES = 18
_OPERATORS = str.maketrans({"·": "*", "⋅": "*", "×": "*", "÷": "/", "−": "-"})
_DECIMAL = re.compile(r"(?:[0-9]{1,30}(?:\.[0-9]{0,30})?|\.[0-9]{1,30})(?:[eE][+-]?[0-9]{1,2})?")


def _evaluate(expression, literal):
    tree = ast.parse(expression, mode="eval")
    if len(list(ast.walk(tree))) > 40:
        raise ValueError("Expression too large")

    def value(node):
        if isinstance(node, ast.Expression):
            return value(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in {int, float}:
            # The AST determines grouping, never the numeric value of a decimal.
            return literal(ast.get_source_segment(expression, node))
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

    return value(tree)


def decimal_value(expression: str) -> Decimal:
    """Keep the caller's Decimal context, exponent range and printed precision."""
    result = _evaluate(expression, Decimal)
    if not result.is_finite():
        raise ValueError("Not finite")
    return result


def _fraction(token):
    # Bound the exponent before constructing an integer power of ten.
    if not _DECIMAL.fullmatch(token):
        raise ValueError("Invalid decimal literal")
    return Fraction(token)


def exact_value(expression: str) -> Fraction:
    if not isinstance(expression, str) or len(expression) > MAX_EXPRESSION:
        raise ValueError("Invalid expression length")
    text = expression.translate(_OPERATORS).strip()
    if not re.fullmatch(r"[0-9eE+*/(). \t-]+", text):
        raise ValueError("Unsupported character")
    result = _evaluate(text, _fraction)
    if max(result.numerator.bit_length(), result.denominator.bit_length()) > 1536:
        raise ValueError("Result too large")
    return result


def rounded_value(value: Fraction, places: int) -> str:
    """Round exactly once, ties to even, independent of ambient float/Decimal precision."""
    if type(places) is not int or not 0 <= places <= MAX_PLACES:
        raise ValueError("Invalid decimal places")
    scale = 10**places
    scaled = round(value * scale)
    if not places:
        return str(scaled)
    whole, digits = divmod(abs(scaled), scale)
    return ("-" if scaled < 0 else "") + f"{whole}.{digits:0{places}d}"
