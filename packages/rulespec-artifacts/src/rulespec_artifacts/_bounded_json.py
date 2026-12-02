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


def _too_deep(offset: int, max_depth: int = MAX_DEPTH) -> str:
    return f"JSON nesting exceeds {max_depth} levels at char {offset}"


def _validate_max_depth(max_depth: int) -> int:
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        raise ValueError("max_depth must be a positive integer")
    return max_depth


def _container_depth_delta(text: str) -> int:
    """Return the net open-container depth after scanning a JSON prefix."""

    depth = 0
    for match in _STRUCTURE.finditer(text):
        token = match.group()
        if token in ("[", "{"):
            depth += 1
        elif token in ("]", "}"):
            depth = max(depth - 1, 0)
    return depth


def _first_excess(
    text: str,
    *,
    start: int = 0,
    single_value: bool = False,
    initial_depth: int = 0,
    max_depth: int = MAX_DEPTH,
) -> int | None:
    """Return the character offset opening container ``max_depth + 1``, if any.

    When ``single_value`` is true, inspect only the first JSON value beginning
    at ``start`` (skipping leading JSON whitespace) and stop once that value's
    root container closes back to ``initial_depth``. ``initial_depth`` accounts
    for enclosing containers already opened by a streaming caller.
    """

    limit = _validate_max_depth(max_depth)
    if initial_depth < 0:
        raise ValueError("initial_depth must be non-negative")
    scan_start = start
    if single_value:
        length = len(text)
        while scan_start < length and text[scan_start] in _WHITESPACE:
            scan_start += 1
        if initial_depth > limit:
            return scan_start
        if scan_start >= length or text[scan_start] not in ("[", "{"):
            return None
    elif initial_depth > limit:
        return scan_start

    depth = initial_depth
    opened = False
    for match in _STRUCTURE.finditer(text, scan_start):
        token = match.group()
        if token in ("[", "{"):
            opened = True
            depth += 1
            if depth > limit:
                return match.start()
        elif token in ("]", "}"):
            depth = max(depth - 1, 0)
            if single_value and opened and depth == initial_depth:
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
    max_depth: int | None = MAX_DEPTH,
) -> Any:
    """Decode JSON ``text`` under fixed ``MAX_INTEGER_DIGITS`` and optional ``max_depth``.

    When ``max_depth`` is an integer (default :data:`MAX_DEPTH`), performs an
    iterative pre-parse depth scan before invoking ``json.loads``. When
    ``max_depth`` is ``None``, preserves unbounded format-1.0 compatibility
    while still enforcing ``MAX_INTEGER_DIGITS`` and converting any
    ``RecursionError`` into :class:`JsonBoundError`.
    """

    if max_depth is not None:
        limit = _validate_max_depth(max_depth)
        excess = _first_excess(text, max_depth=limit)
        if excess is not None:
            raise JsonBoundError(_too_deep(excess, limit))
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
