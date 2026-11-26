"""Restricted arithmetic evaluator for model-generated expressions. Never uses eval/exec.

Allowed: numeric literals, + - * / // % **, unary +/-, parentheses, and a few pure functions.
Bounds: expression length, AST node count, exponent size and result magnitude.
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

_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS = {"abs": abs, "round": round, "min": min, "max": max, "sqrt": math.sqrt}


class ArithmeticError_(ValueError):
    """Expression rejected or not computable."""


def evaluate(expression: str) -> float:
    expr = expression.strip().replace("^", "**").replace("×", "*").replace("÷", "/")
    if not re.search(r"[A-Za-z_]\s*\(", expr):  # inside calls, commas separate arguments
        expr = re.sub(r"(?<=\d),(?=\d{3}\b)", "", expr)  # 1,200 -> 1200
    if not expr or len(expr) > MAX_LEN:
        raise ArithmeticError_("empty or too long")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ArithmeticError_(f"syntax: {e.msg}") from None
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise ArithmeticError_("too complex")
    value = _eval(tree.body)
    if not math.isfinite(value) or abs(value) > MAX_ABS:
        raise ArithmeticError_("result out of range")
    return float(value)


def _bounded(value: float) -> float:
    if isinstance(value, complex) or not math.isfinite(value) or abs(value) > MAX_ABS:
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
        if isinstance(result, complex) or abs(result) > MAX_ABS:  # bound every intermediate
            raise ArithmeticError_("intermediate result out of range")
        return result
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _bounded(_UNARY[type(node.op)](_eval(node.operand)))
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _FUNCS
        and not node.keywords
        and 0 < len(node.args) <= 10
    ):
        args = [_eval(a) for a in node.args]
        if node.func.id == "round" and not (
            len(args) == 1 or (len(args) == 2 and type(args[1]) is int and -15 <= args[1] <= 15)
        ):
            raise ArithmeticError_("round() takes a value and an integer ndigits in [-15, 15]")
        try:
            return _bounded(_FUNCS[node.func.id](*args))
        except (TypeError, ValueError, OverflowError) as e:
            raise ArithmeticError_(str(e)) from None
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
