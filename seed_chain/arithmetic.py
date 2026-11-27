"""Restricted arithmetic evaluator for model-generated expressions. Never uses eval/exec.

Allowed characters: digits, ".", + - * / **, parentheses and spaces (schema rule F; the same
whitelist is enforced on CLAIM evidence.expression). Allowed syntax: numeric literals, binary
+ - * / **, unary + -. No names, calls, units, commas or "%": percentages must already be decimals.
Bounds: expression length, AST node count, exponent size and the magnitude of every value.
"""

from __future__ import annotations

import ast
import math
import operator
import re

MAX_LEN = 300
MAX_NODES = 100
MAX_EXPONENT = 100
MAX_ABS = 1e15
ALLOWED = re.compile(r"[0-9.+\-*/() ]+")

_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}


class ArithmeticError_(ValueError):
    """Expression rejected or not computable."""


def validate(expression: str) -> str:
    """Return the stripped expression if it uses only allowed characters, else raise."""
    expr = expression.strip()
    if not expr or len(expr) > MAX_LEN:
        raise ArithmeticError_("empty or too long")
    if not ALLOWED.fullmatch(expr):
        bad = sorted(set(re.sub(r"[0-9.+\-*/() ]", "", expr)))
        raise ArithmeticError_(f"disallowed characters: {''.join(bad)!r}")
    if "//" in expr:
        raise ArithmeticError_("floor division is not allowed")
    return expr


def valid_expression(expression: str) -> bool:
    """The single expression rule shared by the CLAIM contract, repair_claim and evaluate."""
    try:
        validate(expression)
    except ArithmeticError_:
        return False
    return True


def evaluate(expression: str) -> float:
    expr = validate(expression)
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ArithmeticError_(f"syntax: {e.msg}") from None
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise ArithmeticError_("too complex")
    return float(_eval(tree.body))


def _bounded(value: float) -> float:
    try:  # a huge int (e.g. 2000**100) makes math.isfinite itself raise OverflowError
        ok = not isinstance(value, complex) and math.isfinite(value) and abs(value) <= MAX_ABS
    except OverflowError:
        ok = False
    if not ok:
        raise ArithmeticError_("value out of range")
    return value


def _eval(node: ast.AST) -> float:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return _bounded(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > MAX_EXPONENT:
            raise ArithmeticError_("exponent too large")
        try:
            result = _BINOPS[type(node.op)](left, right)
        except (ZeroDivisionError, OverflowError, ValueError) as e:
            raise ArithmeticError_(str(e)) from None
        return _bounded(result)  # bound every intermediate
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _bounded(_UNARY[type(node.op)](_eval(node.operand)))
    raise ArithmeticError_(f"disallowed element: {type(node).__name__}")


_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def numbers_in(text: str) -> list[float]:
    return [float(m.replace(",", "")) for m in _NUM.findall(text)]


def matches_claim(
    value: float, claim_text: str, exclude: set[float] | frozenset[float] = frozenset()
) -> bool:
    """True if some number in the claim text (other than `exclude`, e.g. the expression's operands)
    equals `value` allowing for the claim's own rounding."""
    for raw in _NUM.findall(claim_text):
        claimed = float(raw.replace(",", ""))
        if claimed in exclude:
            continue
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        tol = max(0.5 * 10**-decimals, abs(value) * 1e-9)
        # percentages: "15%" of an expression yielding 0.15
        if abs(claimed - value) <= tol or abs(claimed / 100 - value) <= tol / 100:
            return True
    return False
