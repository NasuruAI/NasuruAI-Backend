"""A small, deterministic JSON Logic evaluator with three-valued results.

Why in-house (docs/nasuru-ai/architecture.md §5):

* **Unknown is not false.** A candidate with no job offer yet doesn't *fail*
  the salary rule; we don't know yet. Missing inputs evaluate to
  :data:`UNKNOWN`, which propagates through comparisons and combines with
  Kleene logic (``false and unknown`` is false; ``true or unknown`` is true).
  That difference is exactly "Not eligible" versus "Eligible if…".
* **Every read is recorded.** The evaluator logs each ``var`` it resolves, so a
  result can show the candidate which of their facts decided it.
* **Nothing else runs.** No I/O, no clock inside expressions (the context
  carries "today"), no unbounded recursion: rules are data written by
  researchers, and data must not be able to do anything but compute.

Supported operators: ``var``, ``missing``, ``missing_some``, ``if``, ``==``,
``!=``, ``===``, ``!==``, ``<``, ``<=``, ``>``, ``>=`` (with the 3-argument
"between" form), ``!``, ``!!``, ``and``, ``or``, ``in``, ``+``, ``-``, ``*``,
``/``, ``min``, ``max``, ``cat``, ``some``, ``all``, ``none``, ``count``.
Rule values are referenced as ``{"var": "$value"}`` so a researcher can change a
threshold without touching the logic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class _Unknown:
    """The value of anything we don't know. A singleton."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNKNOWN"

    def __bool__(self) -> bool:  # pragma: no cover - guarded against everywhere
        raise TypeError("UNKNOWN has no truth value; use truth() instead.")


UNKNOWN = _Unknown()
MAX_DEPTH = 64


class LogicError(ValueError):
    """The rule itself is malformed. Raised at validation, never silently."""


@dataclass
class Evaluation:
    value: Any
    reads: dict[str, Any] = field(default_factory=dict)


def truth(value: Any) -> bool | _Unknown:
    """JSON Logic truthiness, with UNKNOWN preserved."""
    if value is UNKNOWN:
        return UNKNOWN
    if isinstance(value, list):
        return len(value) > 0
    if isinstance(value, str):
        return value != ""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return True


def _to_number(value: Any):
    if value is UNKNOWN or value is None:
        return UNKNOWN
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return float(value) if "." in value else int(value)
        except ValueError:
            return UNKNOWN
    return UNKNOWN


def _orderable(value: Any):
    """A value for <, <=, >, >=: numbers and numeric strings become numbers;
    other strings stay strings, so ISO-style dates ("2021-03") compare in order."""
    if isinstance(value, str):
        number = _to_number(value)
        return value if number is UNKNOWN else number
    return _to_number(value)


class Evaluator:
    def __init__(self, data: dict, rule_value: Any = None):
        self.data = data
        self.rule_value = rule_value
        self.reads: dict[str, Any] = {}

    # -- entry point ---------------------------------------------------------

    def evaluate(self, logic: Any) -> Evaluation:
        value = self._eval(logic, self.data, 0)
        return Evaluation(value=value, reads=self.reads)

    # -- core ------------------------------------------------------------------

    def _eval(self, logic: Any, data: Any, depth: int) -> Any:
        if depth > MAX_DEPTH:
            raise LogicError("Rule is nested too deeply.")
        if isinstance(logic, list):
            return [self._eval(item, data, depth + 1) for item in logic]
        if not isinstance(logic, dict) or len(logic) != 1:
            return logic  # a literal
        operator, args = next(iter(logic.items()))
        handler = _OPERATORS.get(operator)
        if handler is None:
            raise LogicError(f"Unknown operator {operator!r}.")
        if not isinstance(args, list):
            args = [args]
        return handler(self, args, data, depth + 1)

    def resolve(self, path: Any, data: Any, default: Any = UNKNOWN, record: bool = True) -> Any:
        if path in (None, ""):
            return data
        if path == "$value":
            return self.rule_value
        current = data
        for part in str(path).split("."):
            if isinstance(current, dict) and part in current:
                current = current[part]
            elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
                current = current[int(part)]
            else:
                current = UNKNOWN
                break
        if current is None:
            current = UNKNOWN  # an unanswered question is unknown, not falsy
        if current is UNKNOWN:
            current = default
        if record and data is self.data:
            self.reads[str(path)] = None if current is UNKNOWN else current
        return current


# --- Operators ----------------------------------------------------------------


def _var(ev: Evaluator, args, data, depth):
    path = ev._eval(args[0], data, depth) if args else ""
    default = ev._eval(args[1], data, depth) if len(args) > 1 else UNKNOWN
    return ev.resolve(path, data, default)


def _missing(ev: Evaluator, args, data, depth):
    keys = (
        ev._eval(args[0], data, depth)
        if len(args) == 1 and isinstance(args[0], dict)
        else [ev._eval(a, data, depth) for a in args]
    )
    if isinstance(keys, str):
        keys = [keys]
    return [key for key in keys if ev.resolve(key, data) is UNKNOWN]


def _missing_some(ev: Evaluator, args, data, depth):
    need = ev._eval(args[0], data, depth)
    keys = ev._eval(args[1], data, depth)
    missing = [key for key in keys if ev.resolve(key, data) is UNKNOWN]
    return [] if len(keys) - len(missing) >= need else missing


def _if(ev: Evaluator, args, data, depth):
    # {"if": [cond1, then1, cond2, then2, ..., else]}
    index = 0
    while index + 1 < len(args):
        condition = truth(ev._eval(args[index], data, depth))
        if condition is UNKNOWN:
            return UNKNOWN
        if condition:
            return ev._eval(args[index + 1], data, depth)
        index += 2
    return ev._eval(args[index], data, depth) if index < len(args) else None


def _compare(op):
    def compare(ev: Evaluator, args, data, depth):
        values = [ev._eval(arg, data, depth) for arg in args]
        if any(value is UNKNOWN for value in values):
            return UNKNOWN
        if op in ("==", "!="):
            left, right = values[0], values[1]
            if (
                isinstance(left, (int, float, str))
                and isinstance(right, (int, float, str))
                and type(left) is not type(right)
            ):
                left_n, right_n = _to_number(left), _to_number(right)
                if left_n is not UNKNOWN and right_n is not UNKNOWN:
                    left, right = left_n, right_n
            return (left == right) if op == "==" else (left != right)
        if op in ("===", "!=="):
            same = type(values[0]) is type(values[1]) and values[0] == values[1]
            return same if op == "===" else not same
        numbers = [_orderable(value) for value in values]
        if any(number is UNKNOWN for number in numbers):
            return UNKNOWN
        try:
            if len(numbers) == 3 and op in ("<", "<="):
                a, b, c = numbers
                return (a < b < c) if op == "<" else (a <= b <= c)
            a, b = numbers[0], numbers[1]
            return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]
        except TypeError:
            return UNKNOWN

    return compare


def _not(ev: Evaluator, args, data, depth):
    value = truth(ev._eval(args[0], data, depth))
    return UNKNOWN if value is UNKNOWN else not value


def _double_not(ev: Evaluator, args, data, depth):
    return truth(ev._eval(args[0], data, depth))


def _and(ev: Evaluator, args, data, depth):
    """Kleene AND: any false wins; otherwise unknown if any unknown."""
    saw_unknown = False
    for arg in args:
        value = truth(ev._eval(arg, data, depth))
        if value is UNKNOWN:
            saw_unknown = True
        elif not value:
            return False
    return UNKNOWN if saw_unknown else True


def _or(ev: Evaluator, args, data, depth):
    """Kleene OR: any true wins; otherwise unknown if any unknown."""
    saw_unknown = False
    for arg in args:
        value = truth(ev._eval(arg, data, depth))
        if value is UNKNOWN:
            saw_unknown = True
        elif value:
            return True
    return UNKNOWN if saw_unknown else False


def _in(ev: Evaluator, args, data, depth):
    needle, haystack = ev._eval(args[0], data, depth), ev._eval(args[1], data, depth)
    if needle is UNKNOWN or haystack is UNKNOWN:
        return UNKNOWN
    if isinstance(haystack, (list, str)):
        return needle in haystack
    return False


def _arith(op):
    def arith(ev: Evaluator, args, data, depth):
        numbers = [_to_number(ev._eval(arg, data, depth)) for arg in args]
        if any(number is UNKNOWN for number in numbers):
            return UNKNOWN
        if op == "+":
            return sum(numbers)
        if op == "*":
            result = 1
            for number in numbers:
                result *= number
            return result
        if op == "-":
            return -numbers[0] if len(numbers) == 1 else numbers[0] - numbers[1]
        if op == "/":
            return UNKNOWN if numbers[1] == 0 else numbers[0] / numbers[1]
        if op == "min":
            return min(numbers) if numbers else UNKNOWN
        return max(numbers) if numbers else UNKNOWN

    return arith


def _cat(ev: Evaluator, args, data, depth):
    values = [ev._eval(arg, data, depth) for arg in args]
    if any(value is UNKNOWN for value in values):
        return UNKNOWN
    return "".join("" if value is None else str(value) for value in values)


def _array_op(kind):
    """some / all / none over an array, evaluating the test per item."""

    def array_op(ev: Evaluator, args, data, depth):
        items = ev._eval(args[0], data, depth)
        if items is UNKNOWN:
            return UNKNOWN
        if not isinstance(items, list):
            items = []
        results = [truth(ev._eval(args[1], item, depth)) for item in items]
        if kind == "some":
            if any(r is True for r in results):
                return True
            return UNKNOWN if any(r is UNKNOWN for r in results) else False
        if kind == "all":
            if not items or any(r is False for r in results):
                return False
            return UNKNOWN if any(r is UNKNOWN for r in results) else True
        # none
        if any(r is True for r in results):
            return False
        return UNKNOWN if any(r is UNKNOWN for r in results) else True

    return array_op


def _count(ev: Evaluator, args, data, depth):
    items = ev._eval(args[0], data, depth)
    if items is UNKNOWN:
        return UNKNOWN
    return len(items) if isinstance(items, list) else 0


_OPERATORS = {
    "var": _var,
    "missing": _missing,
    "missing_some": _missing_some,
    "if": _if,
    "?:": _if,
    "==": _compare("=="),
    "!=": _compare("!="),
    "===": _compare("==="),
    "!==": _compare("!=="),
    "<": _compare("<"),
    "<=": _compare("<="),
    ">": _compare(">"),
    ">=": _compare(">="),
    "!": _not,
    "!!": _double_not,
    "and": _and,
    "or": _or,
    "in": _in,
    "+": _arith("+"),
    "-": _arith("-"),
    "*": _arith("*"),
    "/": _arith("/"),
    "min": _arith("min"),
    "max": _arith("max"),
    "cat": _cat,
    "some": _array_op("some"),
    "all": _array_op("all"),
    "none": _array_op("none"),
    "count": _count,
}


def evaluate(logic: Any, data: dict, rule_value: Any = None) -> Evaluation:
    return Evaluator(data, rule_value).evaluate(logic)


def validate(logic: Any) -> None:
    """Reject unknown operators and over-deep rules before they are saved."""

    def walk(node: Any, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise LogicError("Rule is nested too deeply.")
        if isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
        elif isinstance(node, dict):
            if len(node) != 1:
                raise LogicError("Each operation is an object with exactly one operator.")
            operator, args = next(iter(node.items()))
            if operator not in _OPERATORS:
                raise LogicError(f"Unknown operator {operator!r}.")
            walk(args, depth + 1)

    walk(logic, 0)
