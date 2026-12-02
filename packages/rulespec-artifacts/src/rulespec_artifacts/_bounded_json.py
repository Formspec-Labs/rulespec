"""Pre-parse JSON nesting and integer-digit guards using only the stdlib.

``json.loads`` leaves two input-controlled limits to the interpreter:

* nesting depth is bounded only by the Python recursion limit (and, on
  newer CPythons, the remaining C stack), so deeply nested producer bytes can
  escape ``ValueError`` refusal handlers with an uncaught ``RecursionError``;
* integer literal width follows ``sys.get_int_max_str_digits()``, which a host
  process can raise, disable (``0``), or lower below 4,300 digits.

This module enforces fixed ceilings before/during decoding:

* ``MAX_DEPTH = 128`` nested containers (arrays and objects combined);
* ``MAX_INTEGER_DIGITS = 4300`` decimal digits in one integer literal
  (excluding a leading ``-``).

Violations raise :class:`JsonBoundError`, a :class:`ValueError` subclass, so
callers never leak an uncaught ``RecursionError`` or depend on process-global
interpreter limits.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

#: Maximum number of open JSON containers (arrays and objects combined).
MAX_DEPTH = 128

#: Maximum number of decimal digits in one integer literal (excluding ``-``).
MAX_INTEGER_DIGITS = 4300

# Match one JSON string token (closed or running to EOF, consuming escaped
# characters with ``\\.`` so brackets inside strings are ignored) or one
# structural bracket. ``[^"\\]`` and ``\\.`` are disjoint on their first
# character, so matching is strictly linear without backtracking.
_STRUCTURE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"?|[\[\]{}]')
_WHITESPACE = " \t\r\n"


class JsonBoundError(ValueError):
    """Raised when JSON input exceeds the nesting or integer-digit bound."""


def _too_deep(offset: int) -> str:
    return f"JSON nesting exceeds {MAX_DEPTH} levels at char {offset}"


def _first_excess(
    text: str, *, start: int = 0, single_value: bool = False
) -> int | None:
    """Return the character offset opening container ``MAX_DEPTH + 1``, if any.

    When ``single_value`` is true, inspect only the first JSON value beginning
    at ``start`` (skipping leading JSON whitespace) and stop once that root
    container closes. Non-container leading tokens have depth 0.
    """

    scan_start = start
    if single_value:
        length = len(text)
        while scan_start < length and text[scan_start] in _WHITESPACE:
            scan_start += 1
        if scan_start >= length or text[scan_start] not in ("[", "{"):
            return None

    depth = 0
    opened = False
    for match in _STRUCTURE.finditer(text, scan_start):
        token = match.group()
        if token in ("[", "{"):
            opened = True
            depth += 1
            if depth > MAX_DEPTH:
                return match.start()
        elif token in ("]", "}"):
            depth = max(depth - 1, 0)
            if single_value and opened and depth == 0:
                return None
    return None


def _parse_int(literal: str) -> int:
    digits = len(literal) - literal.startswith("-")
    if digits > MAX_INTEGER_DIGITS:
        raise JsonBoundError(
            f"JSON integer literal has {digits} digits, more than "
            f"{MAX_INTEGER_DIGITS}"
        )
    try:
        return int(literal)
    except ValueError as exc:
        raise JsonBoundError(
            f"JSON integer literal has {digits} digits, more than this "
            "interpreter converts"
        ) from exc


def loads(
    text: str,
    *,
    object_pairs_hook: Callable[[list[tuple[str, Any]]], Any] | None = None,
    parse_float: Callable[[str], Any] | None = None,
    parse_constant: Callable[[str], Any] | None = None,
) -> Any:
    """Decode JSON ``text`` under fixed ``MAX_DEPTH`` and ``MAX_INTEGER_DIGITS``.

    Performs an iterative pre-parse depth scan before invoking ``json.loads``,
    enforces ``MAX_INTEGER_DIGITS`` via ``parse_int``, and converts any
    residual ``RecursionError`` (for example, when called near the interpreter's
    stack limit) into :class:`JsonBoundError`.
    """

    excess = _first_excess(text)
    if excess is not None:
        raise JsonBoundError(_too_deep(excess))
    try:
        return json.loads(
            text,
            parse_int=_parse_int,
            parse_float=parse_float,
            object_pairs_hook=object_pairs_hook,
            parse_constant=parse_constant,
        )
    except RecursionError:
        raise JsonBoundError(
            "JSON nesting exhausted the interpreter's recursion limit"
        ) from None


__all__ = [
    "MAX_DEPTH",
    "MAX_INTEGER_DIGITS",
    "JsonBoundError",
    "loads",
]
