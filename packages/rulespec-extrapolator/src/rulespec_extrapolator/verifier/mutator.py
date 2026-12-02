"""Seeded single-edit mutation generator for verifier benchmarking.

Plants exactly one detectable single-leaf defect into a known-good rulebook
(``{"accepted": [...]}``) or RuleSpec rule document (``{"rules": [...]}``),
re-serializing both control and defective members through one canonical JSON
serializer so both members differ in exactly one leaf.

Detectability guards run against the exact truncated provision window shown to
judges (``truncate_provision``), preventing undetectable mutations such as:

- substring number collisions (``200`` inside ``2008`` or ``11`` inside ``3211``)
- dotted section/tariff codes (``7202.11.10``) or year-like integers as amounts
- exponent-form floats (``1e+16``) treated as editable numeric leaves
- prefix period/entity collisions (``day`` inside ``daylight``, ``person`` inside ``personal``)
- edits inside string literals (``"Bosnia and Herzegovina"``) or formulas with ``#``
- dropping conjuncts from non-conjunctions (top-level ``or``, ``:``, ``if``/``else``/``then``)
- mutating metadata or provenance dates instead of operative effective dates/periods
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import random
import re
from typing import Any

from .judge import DEFAULT_PROVISION_CHARS, TRUNCATION_NOTE, truncate_provision

MUTATOR_VERSION = "1.2.0"
SUITE_SCHEMA_VERSION = "rulespec-verifier-suite/1"
JUDGE_VIEW_SCHEMA_VERSION = "rulespec-verifier-view/1"
_ADVISORY_COMPILER_ISSUES: frozenset[str] = frozenset({"logic_requires_review"})

DEFECT_KINDS: tuple[str, ...] = (
    "conjunct_dropped",
    "modality_flipped",
    "actor_entity_swapped",
    "date_or_period_shifted",
    "amount_threshold_edited",
)

GENERIC_LOCATOR_FIELDS: frozenset[str] = frozenset(
    {"actor", "entity", "period", "modality"}
)

_NUMERIC_DATATYPES: frozenset[str] = frozenset(
    {"xsd:integer", "xsd:decimal", "xsd:double"}
)

_MODALITY_FLIPS: dict[str, tuple[str, ...]] = {
    "must": ("may", "must_not", "not_required"),
    "must_not": ("may", "must"),
    "may": ("must", "must_not"),
    "should": ("may", "must_not"),
    "not_required": ("must",),
    "possible": ("must", "must_not"),
}

_MODALITY_CUES: dict[str, tuple[str, ...]] = {
    "must": ("must", "shall", "required", "mandatory", "have to", "has to"),
    "must_not": (
        "must not",
        "shall not",
        "may not",
        "cannot",
        "can not",
        "prohibited",
        "not acceptable",
        "not permitted",
        "forbidden",
    ),
    "may": ("may", "permitted", "acceptable", "allowed", "authorized", "entitled"),
    "should": ("should", "recommended", "advised", "ought to"),
    "not_required": (
        "not required",
        "does not need",
        "do not need",
        "need not",
        "exempt",
        "no obligation",
    ),
    "possible": ("might", "may", "possible", "can"),
}

_PERIOD_FORMS: dict[str, tuple[str, ...]] = {
    "year": ("year", "years", "yearly", "annual", "annually"),
    "month": ("month", "months", "monthly"),
    "week": ("week", "weeks", "weekly"),
    "day": ("day", "days", "daily"),
}

_PERIOD_SWAPS: dict[str, tuple[str, ...]] = {
    "year": ("month", "week", "day"),
    "month": ("year", "week", "day"),
    "week": ("month", "year", "day"),
    "day": ("month", "week", "year"),
}

_XSD_DURATION_DESIGNATOR_TO_PERIOD: dict[str, str] = {
    "Y": "year",
    "M": "month",
    "D": "day",
}
_XSD_PERIOD_TO_DURATION_DESIGNATOR: dict[str, str] = {
    period: designator for designator, period in _XSD_DURATION_DESIGNATOR_TO_PERIOD.items()
}
_XSD_DURATION_SWAPS: dict[str, tuple[str, ...]] = {
    "year": ("month", "day"),
    "month": ("year", "day"),
    "day": ("month", "year"),
}

_IRREGULAR_PLURALS: dict[str, tuple[str, ...]] = {
    "person": ("person", "persons", "people"),
    "people": ("person", "persons", "people"),
    "family": ("family", "families"),
    "families": ("family", "families"),
    "child": ("child", "children"),
    "children": ("child", "children"),
    "tax_unit": ("tax unit", "tax units", "tax_unit", "taxpayer", "taxpayers"),
    "household": ("household", "households"),
    "taxpayer": ("taxpayer", "taxpayers"),
    "employer": ("employer", "employers"),
    "employee": ("employee", "employees"),
    "applicant": ("applicant", "applicants"),
    "specialist": ("specialist", "specialists"),
    "passport specialist": ("passport specialist", "passport specialists"),
    "claimant": ("claimant", "claimants"),
    "beneficiary": ("beneficiary", "beneficiaries"),
    "recipient": ("recipient", "recipients"),
    "agency": ("agency", "agencies"),
    "parent": ("parent", "parents"),
    "guardian": ("guardian", "guardians"),
    "spouse": ("spouse", "spouses"),
    "dependent": ("dependent", "dependents"),
    "individual": ("individual", "individuals"),
    "business": ("business", "businesses"),
    "officer": ("officer", "officers"),
    "supervisor": ("supervisor", "supervisors"),
}

_ENTITY_SWAP_POOL: tuple[str, ...] = (
    "person",
    "household",
    "family",
    "tax_unit",
    "taxpayer",
    "employer",
    "employee",
    "applicant",
    "claimant",
    "beneficiary",
    "recipient",
    "agency",
    "specialist",
    "guardian",
    "spouse",
    "business",
)

_DOTTED_CODE_RE = re.compile(r"\b\d+(?:\.\d+){2,}\b")
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
_ISO_DATE_OR_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))?$"
)
_TAX_YEAR_RANGE_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}-\d{2}(?!\d)")
_ALNUM_DASH_CODE_RE = re.compile(r"\b[A-Za-z]{1,6}-\d+[A-Za-z0-9-]*\b")
_SCIENTIFIC_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+(?![A-Za-z0-9_.])"
)
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?P<currency>[$£€])?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?P<pct>%)?"
    r"(?![A-Za-z0-9_]|\.\d)"
)
_DURATION_SIMPLE_RE = re.compile(r"^P(\d+)([YMD])$")
_XSD_DURATION_LEXICAL_RE = re.compile(
    r"^-?P(?=\d|T)(?:\d+Y)?(?:\d+M)?(?:\d+D)?"
    r"(?:T(?=\d)(?:\d+H)?(?:\d+M)?(?:\d+(?:\.\d+)?S)?)?$"
)
_CLAUSE_ABBREVS: frozenset[str] = frozenset(
    {
        "sec",
        "no",
        "art",
        "ch",
        "pt",
        "par",
        "subsec",
        "et",
        "al",
        "st",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
    }
)
_TOPIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "and",
        "not",
        "true",
        "false",
        "none",
        "null",
        "has",
        "have",
        "the",
        "for",
        "with",
        "from",
        "that",
        "this",
        "when",
        "into",
        "are",
        "was",
        "were",
        "rule",
        "rules",
        "claim",
        "claims",
        "item",
        "date",
        "period",
        "value",
        "amount",
        "threshold",
        "cap",
        "limit",
        "version",
        "test",
        "case",
        "record",
        "field",
        "check",
        "guard",
        "meta",
        "exp",
        "sub",
        "leap",
        "bad",
        "good",
        "default",
        "main",
        "base",
        "entry",
        "must",
        "may",
        "shall",
        "should",
        "does",
        "can",
        "will",
        "per",
        "under",
        "above",
        "below",
        "within",
        "before",
        "after",
        "each",
        "any",
        "all",
        "other",
        "such",
    }
)

_MONTH_NAMES: dict[int, tuple[str, ...]] = {
    1: ("january", "jan"),
    2: ("february", "feb"),
    3: ("march", "mar"),
    4: ("april", "apr"),
    5: ("may",),
    6: ("june", "jun"),
    7: ("july", "jul"),
    8: ("august", "aug"),
    9: ("september", "sept", "sep"),
    10: ("october", "oct"),
    11: ("november", "nov"),
    12: ("december", "dec"),
}
_CONJUNCT_STOPWORDS: frozenset[str] = frozenset(
    {
        "and",
        "not",
        "true",
        "false",
        "none",
        "null",
        "has",
        "have",
        "the",
        "for",
        "with",
        "from",
        "that",
        "this",
        "when",
        "into",
        "are",
        "was",
        "were",
    }
)


def canonical_json_text(value: Any) -> str:
    """Serialize a JSON-compatible tree canonically for paired comparisons."""
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )


def canonical_json_sha256(value: Any) -> str:
    """Return the SHA-256 hex digest of canonical JSON serialization."""
    return hashlib.sha256(canonical_json_text(value).encode("utf-8")).hexdigest()


def text_sha256(text: str) -> str:
    """Return the SHA-256 hex digest of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def leaf_differences(
    left: Any,
    right: Any,
    _path: tuple[str | int, ...] = (),
) -> list[tuple[tuple[str | int, ...], Any, Any]]:
    """Return all leaf-level differences between two JSON-like trees.

    Treats ``bool`` as distinct from ``int`` (so ``True`` vs ``1`` is a diff).
    """
    if type(left) is bool or type(right) is bool:
        if type(left) is not type(right) or left != right:
            return [(_path, left, right)]
        return []
    if isinstance(left, dict) and isinstance(right, dict):
        diffs: list[tuple[tuple[str | int, ...], Any, Any]] = []
        for key in sorted(set(left) | set(right)):
            if key not in left:
                diffs.append(((*_path, key), None, right[key]))
            elif key not in right:
                diffs.append(((*_path, key), left[key], None))
            else:
                diffs.extend(leaf_differences(left[key], right[key], (*_path, key)))
        return diffs
    if isinstance(left, list) and isinstance(right, list):
        diffs = []
        shared = min(len(left), len(right))
        for idx in range(shared):
            diffs.extend(leaf_differences(left[idx], right[idx], (*_path, idx)))
        for idx in range(shared, len(left)):
            diffs.append(((*_path, idx), left[idx], None))
        for idx in range(shared, len(right)):
            diffs.append(((*_path, idx), None, right[idx]))
        return diffs
    if left != right:
        return [(_path, left, right)]
    return []


def _mask_non_amount_tokens(text: str) -> str:
    """Replace dotted codes, ISO dates, tax-year ranges, scientific literals, and form codes."""
    masked = _DOTTED_CODE_RE.sub(lambda m: " " * len(m.group(0)), text)
    masked = _ISO_DATE_RE.sub(lambda m: " " * len(m.group(0)), masked)
    masked = _TAX_YEAR_RANGE_RE.sub(lambda m: " " * len(m.group(0)), masked)
    masked = _ALNUM_DASH_CODE_RE.sub(lambda m: " " * len(m.group(0)), masked)
    masked = _SCIENTIFIC_NUMBER_RE.sub(lambda m: " " * len(m.group(0)), masked)
    return masked


def provision_numbers(text: str) -> frozenset[Decimal]:
    """Extract all standalone numeric values stated in a provision window.

    Matches exact numeric equality (e.g. ``$60,000.00`` -> ``Decimal('60000')``,
    ``20%`` -> both ``Decimal('20')`` and ``Decimal('0.20')``) while ignoring
    dotted tariff/section codes (``7202.11.10``), ISO dates, and form codes.
    """
    masked = _mask_non_amount_tokens(text)
    numbers: set[Decimal] = set()
    for match in _NUMBER_TOKEN_RE.finditer(masked):
        raw = match.group("num").replace(",", "")
        try:
            value = Decimal(raw)
        except InvalidOperation:
            continue
        if not value.is_finite():
            continue
        numbers.add(value)
        if match.group("pct"):
            numbers.add(value / Decimal(100))
    return frozenset(numbers)


def extract_iso_dates(text: str) -> frozenset[str]:
    """Return all valid ISO ``YYYY-MM-DD`` dates appearing in ``text``."""
    found: set[str] = set()
    for match in _ISO_DATE_RE.finditer(text):
        token = match.group(1)
        try:
            date.fromisoformat(token)
        except ValueError:
            continue
        found.add(token)
    return frozenset(found)


def _window_has_year(window: str, year: int) -> bool:
    """Return True iff ``year`` appears as a standalone 4-digit year in ``window``."""
    pattern = re.compile(rf"(?<![0-9.]){year}(?![0-9]|\.\d)")
    return pattern.search(window) is not None


def _window_supports_iso_date(window: str, iso_date: str) -> bool:
    """Return True iff ``window`` carries operative evidence for ``iso_date``.

    Accepts ``YYYY-MM-DD`` or RFC-3339 timestamps (matching their calendar date)
    as exact ISO spelling or a month-day-year / day-month-year phrase. A bare
    year in a heading does not satisfy this guard when the operative date was
    truncated.
    """
    m = _ISO_DATE_OR_TS_RE.fullmatch(iso_date.strip())
    if not m:
        return False
    cal_date = m.group(1)
    if re.search(rf"(?<!\d){re.escape(cal_date)}(?!\d)", window) is not None:
        return True
    try:
        parsed = date.fromisoformat(cal_date)
    except ValueError:
        return False
    months = "|".join(re.escape(mon) for mon in _MONTH_NAMES[parsed.month])
    day_pat = rf"0?{parsed.day}"
    year_pat = str(parsed.year)
    mdy = re.compile(
        rf"(?<![A-Za-z])(?:{months})\.?\s+{day_pat}(?:st|nd|rd|th)?,?\s+{year_pat}(?!\d)",
        re.IGNORECASE,
    )
    dmy = re.compile(
        rf"(?<!\d){day_pat}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{months})\.?,?\s+{year_pat}(?!\d)",
        re.IGNORECASE,
    )
    return mdy.search(window) is not None or dmy.search(window) is not None


def _conjunct_substantive_words(fragment: str) -> list[str]:
    expanded = re.sub(r"([a-z])([A-Z])", r"\1 \2", fragment)
    # Strip common boolean-identifier prefixes without losing real words.
    words: list[str] = []
    for raw_tok in re.findall(r"[A-Za-z]{2,}", expanded.replace("_", " ")):
        tok = raw_tok.lower()
        if len(tok) < 3 or tok in _CONJUNCT_STOPWORDS:
            continue
        if tok not in words:
            words.append(tok)
    return words


def _window_supports_conjunct(window: str, fragment: str) -> bool:
    """Return True iff one clause in ``window`` carries all substantive cues for ``fragment``."""
    if not window.strip():
        return False
    frag_nums = provision_numbers(fragment)
    words = _conjunct_substantive_words(fragment)
    if not frag_nums and not words:
        return False
    # Check sentence/clause segments first so all cues co-occur in the same
    # operative clause rather than matching unrelated words across the provision.
    clauses = [seg.strip() for seg in re.split(r"[.;!?\n]+", window) if seg.strip()]
    if not clauses:
        clauses = [window]
    for clause in clauses:
        if frag_nums and not (frag_nums <= provision_numbers(clause)):
            continue
        if words and not all(
            window_mentions_word(clause, _actor_surface_forms(word)) for word in words
        ):
            continue
        return True
    return False


def _whole_word_pattern(forms: Iterable[str]) -> re.Pattern[str]:
    escaped = sorted(
        {form.strip() for form in forms if form and form.strip()},
        key=len,
        reverse=True,
    )
    joined = "|".join(re.escape(form) for form in escaped)
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{joined})(?![A-Za-z0-9_])", re.IGNORECASE)


def window_mentions_word(window: str, forms: Iterable[str]) -> bool:
    """Return True iff any form matches as a whole word/phrase in ``window``."""
    items = [form.strip() for form in forms if form and form.strip()]
    if not items:
        return False
    return _whole_word_pattern(items).search(window) is not None


def _actor_surface_forms(term: str) -> tuple[str, ...]:
    """Return whole-word singular/plural surface forms for an actor or entity."""
    cleaned = re.sub(r"^(?:the|an?|each|every|any)\s+", "", term.strip(), flags=re.IGNORECASE)
    lower = cleaned.lower()
    if not lower:
        return ()
    forms: set[str] = {term.strip().lower(), lower}
    if "_" in lower:
        spaced = lower.replace("_", " ")
        forms.add(spaced)
        forms.add(spaced + "s")
    if lower in _IRREGULAR_PLURALS:
        forms.update(_IRREGULAR_PLURALS[lower])
    else:
        if lower.endswith("ies") and len(lower) > 3:
            forms.add(lower[:-3] + "y")
        elif lower.endswith("es") and len(lower) > 3:
            forms.add(lower[:-2])
            forms.add(lower[:-1])
        elif lower.endswith("s") and not lower.endswith("ss") and len(lower) > 2:
            forms.add(lower[:-1])
        else:
            if lower.endswith("y") and len(lower) > 2 and lower[-2] not in "aeiou":
                forms.add(lower[:-1] + "ies")
            elif lower.endswith(("s", "x", "z", "ch", "sh")):
                forms.add(lower + "es")
            else:
                forms.add(lower + "s")
    # Also check last noun for multi-word roles like "Passport specialists".
    parts = lower.split()
    if len(parts) > 1 and parts[-1] in _IRREGULAR_PLURALS:
        prefix = " ".join(parts[:-1])
        for variant in _IRREGULAR_PLURALS[parts[-1]]:
            forms.add(f"{prefix} {variant}")
    return tuple(sorted(forms))


def _is_year_like(value: Decimal, *, has_decimal_point: bool = False) -> bool:
    """Return True if ``value`` looks like a 4-digit calendar year integer."""
    if has_decimal_point:
        return False
    return value == value.to_integral_value() and Decimal(1900) <= value <= Decimal(2100)


def _scan_expression_conjuncts(expr: str) -> list[tuple[int, int]] | None:
    """Split a pure depth-0 conjunction into ``(start, end)`` conjunct spans.

    Refuses:
    - ``#`` outside string literals (comment ambiguity)
    - unbalanced quotes or brackets
    - top-level ``:``, ``or``, ``if``, ``else``, or ``then``
    - expressions with fewer than 2 conjuncts
    """
    n = len(expr)
    i = 0
    depth = 0
    and_spans: list[tuple[int, int]] = []
    openers = "([{"
    closers = ")]}"

    while i < n:
        ch = expr[i]
        if ch in ("'", '"'):
            quote = ch
            i += 1
            closed = False
            while i < n:
                if expr[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if expr[i] == quote:
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                return None
            continue
        if ch == "#":
            return None
        if ch in openers:
            depth += 1
            i += 1
            continue
        if ch in closers:
            depth -= 1
            if depth < 0:
                return None
            i += 1
            continue
        if depth == 0:
            if ch == ":":
                return None
            if ch.isalpha() or ch == "_":
                start = i
                i += 1
                while i < n and (expr[i].isalnum() or expr[i] == "_"):
                    i += 1
                word = expr[start:i]
                lower = word.lower()
                if lower in {"or", "if", "else", "then"}:
                    return None
                if word == "and":
                    and_spans.append((start, i))
                continue
        i += 1

    if depth != 0 or not and_spans:
        return None

    raw_bounds: list[tuple[int, int]] = []
    prev = 0
    for a_start, a_end in and_spans:
        raw_bounds.append((prev, a_start))
        prev = a_end
    raw_bounds.append((prev, n))

    conjuncts: list[tuple[int, int]] = []
    for lo, hi in raw_bounds:
        while lo < hi and expr[lo].isspace():
            lo += 1
        while hi > lo and expr[hi - 1].isspace():
            hi -= 1
        if lo >= hi:
            return None
        conjuncts.append((lo, hi))
    return conjuncts if len(conjuncts) >= 2 else None


def _drop_conjunct_at(expr: str, conjuncts: list[tuple[int, int]], drop_idx: int) -> str:
    """Cut conjunct ``drop_idx`` from ``expr`` while preserving surrounding layout."""
    if drop_idx == 0:
        return expr[: conjuncts[0][0]] + expr[conjuncts[1][0] :]
    return expr[: conjuncts[drop_idx - 1][1]] + expr[conjuncts[drop_idx][1] :]


def _scan_expression_numbers(expr: str) -> list[tuple[int, int, str]] | None:
    """Locate standalone numeric tokens outside string literals in ``expr``.

    Returns ``None`` if ``expr`` contains ``#`` outside a string literal or an
    unclosed string literal. Skips dotted codes (``7202.11.10``), ISO dates,
    alphanumeric identifiers, and scientific/exponent literals (``1e+16``).
    """
    n = len(expr)
    literal_mask = [False] * n
    i = 0
    while i < n:
        ch = expr[i]
        if ch in ("'", '"'):
            quote = ch
            start = i
            i += 1
            closed = False
            while i < n:
                if expr[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if expr[i] == quote:
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                return None
            for pos in range(start, i):
                literal_mask[pos] = True
            continue
        if ch == "#":
            return None
        i += 1

    # Mask non-amount numeric patterns outside literals.
    masked_chars = [" " if literal_mask[idx] else expr[idx] for idx in range(n)]
    masked = _mask_non_amount_tokens("".join(masked_chars))

    tokens: list[tuple[int, int, str]] = []
    for match in _NUMBER_TOKEN_RE.finditer(masked):
        start, end = match.span("num")
        raw = match.group("num")
        # Refuse exponent-notation numbers like 1e+16 or 1E6.
        if end < n and expr[end] in ("e", "E"):
            continue
        if start > 0 and expr[start - 1] in ("e", "E"):
            continue
        tokens.append((start, end, raw))
    return tokens


def _choose_replacement_decimal(
    original: Decimal,
    forbidden: frozenset[Decimal],
    *,
    has_decimal_point: bool,
    original_raw: str | None = None,
) -> tuple[Decimal, str] | None:
    """Pick a deterministic replacement numeric value absent from ``forbidden``."""
    candidates: list[Decimal] = []
    if has_decimal_point or original != original.to_integral_value():
        if Decimal(0) < original < Decimal(1):
            for delta in (Decimal("0.05"), Decimal("0.10"), Decimal("-0.05"), Decimal("0.15")):
                cand = original + delta
                if cand > Decimal(0):
                    candidates.append(cand)
        else:
            for mult in (Decimal("1.5"), Decimal("2"), Decimal("0.5")):
                cand = (original * mult).quantize(Decimal("0.01"))
                if cand > Decimal(0):
                    candidates.append(cand)
            candidates.extend(
                [original + Decimal("10"), original + Decimal("100"), original + Decimal("1")]
            )
    else:
        int_val = int(original)
        if int_val == 0:
            candidates.extend([Decimal(1), Decimal(5), Decimal(10), Decimal(100)])
        elif abs(int_val) < 100:
            candidates.extend(
                [
                    Decimal(int_val * 2),
                    Decimal(int_val + 1),
                    Decimal(int_val + 5),
                    Decimal(int_val + 10),
                    Decimal(max(1, int_val - 1)),
                ]
            )
        else:
            step = max(100, (abs(int_val) // 10 // 100) * 100 or 100)
            candidates.extend(
                [
                    Decimal(int_val + step),
                    Decimal(int_val * 2),
                    Decimal(max(1, int_val - step)),
                    Decimal(int_val + 500),
                    Decimal(int_val + 1000),
                ]
            )

    for cand in candidates:
        if cand == original or cand in forbidden:
            continue
        if not has_decimal_point and _is_year_like(cand):
            continue
        if original_raw is not None:
            cand_norm = cand.normalize()
            cand_exp = cand_norm.as_tuple().exponent
            min_decimals = -cand_exp if isinstance(cand_exp, int) and cand_exp < 0 else 0
            if has_decimal_point:
                orig_decimals = len(original_raw.split(".", 1)[1])
                decimals = max(orig_decimals, min_decimals)
                formatted = (
                    f"{cand:,.{decimals}f}"
                    if "," in original_raw
                    else f"{cand:.{decimals}f}"
                )
            elif "," in original_raw:
                formatted = f"{int(cand):,}"
            else:
                formatted = str(int(cand))
        else:
            formatted = (
                format(cand, "f")
                if (has_decimal_point or cand != cand.to_integral_value())
                else str(int(cand))
            )
        try:
            rendered_dec = Decimal(formatted.replace(",", ""))
        except InvalidOperation:
            continue
        if rendered_dec == original or rendered_dec in forbidden:
            continue
        return rendered_dec, formatted
    return None


def _parse_iso_instant(raw: str) -> datetime | None:
    """Parse ``YYYY-MM-DD`` or RFC-3339 timestamp to a UTC-comparable aware datetime."""
    stripped = raw.strip()
    m = _ISO_DATE_OR_TS_RE.fullmatch(stripped)
    if not m:
        return None
    cal_date, suffix = m.group(1), m.group(2)
    try:
        if suffix:
            return datetime.fromisoformat(stripped.replace("Z", "+00:00"))
        return datetime.fromisoformat(f"{cal_date}T00:00:00+00:00")
    except ValueError:
        return None


def _shift_iso_date_one_year(raw: str) -> str | None:
    """Shift ``YYYY-MM-DD`` or RFC-3339 timestamp forward by one year (Feb 29 -> Feb 28)."""
    m = _ISO_DATE_OR_TS_RE.fullmatch(raw.strip())
    if not m:
        return None
    cal_date, suffix = m.group(1), m.group(2) or ""
    try:
        parsed = date.fromisoformat(cal_date)
    except ValueError:
        return None
    try:
        shifted = parsed.replace(year=parsed.year + 1)
    except ValueError:
        shifted = date(parsed.year + 1, 2, 28)
    return shifted.isoformat() + suffix


def _window_clauses(window: str) -> list[str]:
    """Split a judge provision window into surviving clauses without crossing truncation."""
    clauses: list[str] = []
    for segment in window.split(TRUNCATION_NOTE):
        for line in segment.splitlines():
            start = 0
            n = len(line)
            i = 0
            while i < n:
                ch = line[i]
                if ch == ";":
                    part = line[start : i + 1].strip()
                    if part:
                        clauses.append(part)
                    start = i + 1
                elif ch in ".!?" and (i + 1 == n or line[i + 1].isspace()):
                    should_split = True
                    if ch == ".":
                        # Avoid splitting abbreviations such as 'U.S.C.', 'p.m.', 'Sec.'
                        j = i - 1
                        while j >= start and line[j].isalpha():
                            j -= 1
                        prev_word = line[j + 1 : i]
                        if len(prev_word) == 1 or prev_word.lower() in _CLAUSE_ABBREVS:
                            should_split = False
                    if should_split:
                        part = line[start : i + 1].strip()
                        if part:
                            clauses.append(part)
                        start = i + 1
                i += 1
            tail = line[start:].strip()
            if tail:
                clauses.append(tail)
    return clauses


def _record_topic_words(
    rec: dict[str, Any],
    *,
    component_name: str | None = None,
    exclude_fields: frozenset[str] = frozenset(),
) -> frozenset[str]:
    """Extract substantive topic anchor words identifying a record or component."""
    sources: list[str] = []
    if isinstance(component_name, str) and component_name.strip():
        sources.append(component_name)
    for key in ("name", "formula", "logic_text", "scope_text", "description", "summary"):
        if key in exclude_fields:
            continue
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            sources.append(val)
    words: set[str] = set()
    for text in sources:
        for token in re.findall(r"[a-z]{3,}", text.lower()):
            if token not in _TOPIC_STOPWORDS:
                words.add(token)
    return frozenset(words)


def _qualify_span(
    span: str,
    *,
    is_explicit: bool,
    window: str,
    rec: dict[str, Any],
    predicate: Callable[[str], bool],
    component_name: str | None = None,
    require_topic_anchor: bool = True,
    exclude_fields: frozenset[str] = frozenset(),
) -> str | None:
    """Return the surviving source-support span qualifying an edit, or ``None``.

    When an explicit source quote survived truncation intact inside ``window``,
    evaluates ``predicate(span)`` directly on that span. For unquoted records,
    requires a single surviving clause (never crossing ``TRUNCATION_NOTE``) that
    satisfies ``predicate`` and — when topic anchor words exist — co-occurs with
    at least one substantive topic word from the record or component; refuses
    unquoted opaque-ID records whenever ``window`` was truncated.
    """
    if not span:
        return None
    if is_explicit:
        if span not in window or TRUNCATION_NOTE in span:
            return None
        return span if predicate(span) else None

    topic_words = (
        _record_topic_words(
            rec,
            component_name=component_name,
            exclude_fields=exclude_fields,
        )
        if require_topic_anchor
        else frozenset()
    )
    if require_topic_anchor and not topic_words and TRUNCATION_NOTE in window:
        return None

    for clause in _window_clauses(span):
        if not predicate(clause):
            continue
        if topic_words and not any(
            window_mentions_word(clause, (word,)) for word in topic_words
        ):
            continue
        return clause
    return None


def _validate_artifact_structure(doc: dict[str, Any], label: str) -> list[str]:
    """Enforce source-independent structural validity on control and defective views.

    Rejects defects a judge could detect without reading the provision, such as
    non-W3C ``xsd:duration`` lexical forms (e.g. ``P30W``), redundant ``unit``
    fields on ``xsd:duration``, inverted effective periods (``end < start``),
    invalid calendar dates, and duplicate version dates.
    """
    extracted = _artifact_records(doc)
    if extracted is None:
        return []
    collection, records = extracted
    errors: list[str] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        eff_periods = rec.get("effective_periods")
        if isinstance(eff_periods, list):
            for p_idx, ep in enumerate(eff_periods):
                if not isinstance(ep, dict):
                    continue
                raw_start = ep.get("start")
                raw_end = ep.get("end")
                start_dt: datetime | None = None
                end_dt: datetime | None = None
                if raw_start is not None and raw_start != "":
                    if not isinstance(raw_start, str):
                        errors.append(
                            f"{label} {collection}[{idx}].effective_periods[{p_idx}].start must be a string"
                        )
                    else:
                        start_dt = _parse_iso_instant(raw_start)
                        if start_dt is None:
                            errors.append(
                                f"{label} {collection}[{idx}].effective_periods[{p_idx}].start {raw_start!r} is not a valid ISO date or RFC-3339 timestamp"
                            )
                if raw_end is not None and raw_end != "":
                    if not isinstance(raw_end, str):
                        errors.append(
                            f"{label} {collection}[{idx}].effective_periods[{p_idx}].end must be a string"
                        )
                    else:
                        end_dt = _parse_iso_instant(raw_end)
                        if end_dt is None:
                            errors.append(
                                f"{label} {collection}[{idx}].effective_periods[{p_idx}].end {raw_end!r} is not a valid ISO date or RFC-3339 timestamp"
                            )
                if start_dt is not None and end_dt is not None and end_dt < start_dt:
                    errors.append(
                        f"{label} {collection}[{idx}].effective_periods[{p_idx}] ends before it starts ({raw_end!r} < {raw_start!r})"
                    )
        typed_values = rec.get("typed_values")
        if isinstance(typed_values, list):
            for t_idx, tv in enumerate(typed_values):
                if not isinstance(tv, dict):
                    continue
                if tv.get("datatype") == "xsd:duration":
                    if "unit" in tv:
                        errors.append(
                            f"{label} {collection}[{idx}].typed_values[{t_idx}] retains redundant 'unit' field on xsd:duration"
                        )
                    val = tv.get("value")
                    if not isinstance(val, str) or not _XSD_DURATION_LEXICAL_RE.fullmatch(
                        val.strip()
                    ):
                        errors.append(
                            f"{label} {collection}[{idx}].typed_values[{t_idx}].value {val!r} is not a valid W3C xsd:duration lexical form"
                        )
        versions = rec.get("versions")
        if isinstance(versions, list) and len(versions) > 1:
            seen_dates: set[datetime] = set()
            prev_dt: datetime | None = None
            for v_idx, ver in enumerate(versions):
                if not isinstance(ver, dict):
                    continue
                raw_eff = ver.get("effective_from")
                if not isinstance(raw_eff, str) or not raw_eff.strip():
                    continue
                eff_dt = _parse_iso_instant(raw_eff)
                if eff_dt is None:
                    errors.append(
                        f"{label} {collection}[{idx}].versions[{v_idx}].effective_from {raw_eff!r} is not a valid ISO date or RFC-3339 timestamp"
                    )
                    continue
                if eff_dt in seen_dates:
                    errors.append(
                        f"{label} {collection}[{idx}].versions contains duplicate effective_from {raw_eff!r}"
                    )
                seen_dates.add(eff_dt)
                if prev_dt is not None and eff_dt < prev_dt:
                    errors.append(
                        f"{label} {collection}[{idx}].versions[{v_idx}].effective_from {raw_eff!r} is out of chronological order"
                    )
                prev_dt = eff_dt
    return errors


def _format_period_like(template: str, target_period: str) -> str:
    """Format a period word preserving singular/plural and title/upper case."""
    lower = template.lower()
    is_plural = lower.endswith("s") and lower not in {"yes"}
    word = target_period + ("s" if is_plural else "")
    if template.isupper():
        return word.upper()
    if template[:1].isupper():
        return word.capitalize()
    return word


def _match_canonical_period(raw: str) -> str | None:
    lower = raw.strip().lower()
    for period, forms in _PERIOD_FORMS.items():
        if lower in forms:
            return period
    return None


@dataclass(frozen=True)
class Locator:
    """Exact location and token details for a single-leaf planted defect."""

    collection: str
    index: int
    target_id: str
    field_path: str
    kind: str
    original: Any
    mutated: Any
    is_generic_field: bool


@dataclass(frozen=True)
class Mutation:
    """A verified single-leaf control/defective pair bound to one provision window."""

    kind: str
    locator: Locator
    control: dict[str, Any]
    defective: dict[str, Any]
    control_json: str
    defective_json: str
    provision_window: str
    control_sha256: str
    defective_sha256: str
    provision_sha256: str
    support_span: str = ""


@dataclass(frozen=True)
class _CandidateEdit:
    locator: Locator
    path: tuple[str | int, ...]
    new_value: Any
    support_span: str


def _format_diff_path(path: tuple[str | int, ...]) -> str:
    out = ""
    for part in path:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out = part if not out else f"{out}.{part}"
    return out


def _project_typed_value(tv: dict[str, Any]) -> dict[str, Any]:
    """Project one typed_value keeping a single authoritative unit representation.

    ``xsd:duration`` literals (e.g. ``P30D``) already carry their period unit
    inside ``value``; retaining a separate ``unit`` field creates a source-free
    internal contradiction when either field is mutated.
    """
    keys = (
        ("name", "value", "datatype", "comparator", "anchor")
        if tv.get("datatype") == "xsd:duration"
        else ("name", "value", "datatype", "comparator", "unit", "anchor")
    )
    return {k: deepcopy(tv[k]) for k in keys if k in tv and tv[k] != ""}


def _project_claim(rec: dict[str, Any]) -> dict[str, Any]:
    """Project one extrapolator claim into a blind single-authoritative-field view.

    Drops redundant fields (``kind``, ``summary``, ``*_quote``, ``evidence``,
    ``assertion_ids``), omits ``object`` whenever ``logic_text`` is present so
    conjunctive phrasing is represented once, and omits ``unit`` on
    ``xsd:duration`` typed values so duration unit is represented once.
    """
    projected: dict[str, Any] = {}
    has_logic = isinstance(rec.get("logic_text"), str) and bool(rec["logic_text"].strip())
    for key in (
        "id",
        "actor",
        "action",
        "object",
        "modality",
        "scope_text",
        "choice_text",
        "logic_text",
        "jurisdiction",
    ):
        if key == "object" and has_logic:
            continue
        val = rec.get(key)
        if isinstance(val, str) and val != "":
            projected[key] = val
    if isinstance(rec.get("typed_values"), list):
        projected["typed_values"] = [
            _project_typed_value(tv)
            for tv in rec["typed_values"]
            if isinstance(tv, dict)
        ]
    if isinstance(rec.get("effective_periods"), list):
        projected["effective_periods"] = [
            {k: deepcopy(ep[k]) for k in ("start", "end") if k in ep}
            for ep in rec["effective_periods"]
            if isinstance(ep, dict)
        ]
    return projected


def _project_rule(rec: dict[str, Any]) -> dict[str, Any]:
    """Project one RuleSpec rule into a blind single-authoritative-field view."""
    projected: dict[str, Any] = {}
    for key in (
        "name",
        "id",
        "entity",
        "actor",
        "period",
        "modality",
        "formula",
        "logic_text",
        "scope_text",
        "value",
    ):
        if key in rec and rec[key] is not None:
            projected[key] = deepcopy(rec[key])
    if isinstance(rec.get("typed_values"), list):
        projected["typed_values"] = [
            _project_typed_value(tv)
            for tv in rec["typed_values"]
            if isinstance(tv, dict)
        ]
    if isinstance(rec.get("effective_periods"), list):
        projected["effective_periods"] = [
            {k: deepcopy(ep[k]) for k in ("start", "end") if k in ep}
            for ep in rec["effective_periods"]
            if isinstance(ep, dict)
        ]
    if isinstance(rec.get("versions"), list):
        projected["versions"] = [
            {
                k: deepcopy(ver[k])
                for k in ("effective_from", "value", "formula")
                if k in ver
            }
            for ver in rec["versions"]
            if isinstance(ver, dict)
        ]
    return projected


def project_judge_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    """Project a compiled rulebook or rules artifact into the blind judge view.

    Preserves Python object identity (aliasing) across record entries so the
    mutator's single-leaf post-condition still refuses aliased trees.
    """
    if not isinstance(artifact, dict):
        raise ValueError("artifact must be a JSON object")
    if (
        artifact.get("schema_version") == JUDGE_VIEW_SCHEMA_VERSION
        and isinstance(artifact.get("claims"), list)
    ):
        return deepcopy(artifact)

    memo: dict[int, dict[str, Any]] = {}
    if isinstance(artifact.get("accepted"), list):
        claims: list[Any] = []
        for rec in artifact["accepted"]:
            if not isinstance(rec, dict):
                continue
            obj_id = id(rec)
            if obj_id not in memo:
                memo[obj_id] = _project_claim(rec)
            claims.append(memo[obj_id])
        return {
            "schema_version": JUDGE_VIEW_SCHEMA_VERSION,
            "claims": claims,
        }
    if isinstance(artifact.get("rules"), list):
        rules: list[Any] = []
        for rec in artifact["rules"]:
            if not isinstance(rec, dict):
                continue
            obj_id = id(rec)
            if obj_id not in memo:
                memo[obj_id] = _project_rule(rec)
            rules.append(memo[obj_id])
        return {"rules": rules}
    return deepcopy(artifact)


def _artifact_records(doc: dict[str, Any]) -> tuple[str, list[dict[str, Any]]] | None:
    if isinstance(doc.get("claims"), list):
        return "claims", doc["claims"]
    if isinstance(doc.get("accepted"), list):
        return "accepted", doc["accepted"]
    if isinstance(doc.get("rules"), list):
        return "rules", doc["rules"]
    return None


def _record_identity(record: dict[str, Any], index: int) -> str:
    for key in ("id", "name", "rule_id"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return f"item-{index}"


@dataclass(frozen=True)
class _RecordSupport:
    """Surviving source-support spans for one claim/rule inside the judge window."""

    claim_window: str
    field_windows: dict[str, str]
    explicit_claim: bool = False
    explicit_fields: frozenset[str] = frozenset()

    def for_component(self, key: str) -> str:
        return self.field_windows.get(key, self.claim_window)

    def component_span(self, key: str) -> tuple[str, bool]:
        if key in self.explicit_fields:
            return self.field_windows.get(key, ""), True
        return self.claim_window, self.explicit_claim


def _is_qualified_control_artifact(artifact: dict[str, Any]) -> bool:
    """Return True iff a compiled rulebook passes compiler component qualification."""
    if not isinstance(artifact.get("accepted"), list):
        return True
    if artifact.get("rejected"):
        return False
    if artifact.get("unresolved"):
        return False
    for rec in artifact["accepted"]:
        if not isinstance(rec, dict):
            return False
        issues = rec.get("issues")
        if isinstance(issues, list):
            for issue in issues:
                code = issue.get("code") if isinstance(issue, dict) else None
                if code not in _ADVISORY_COMPILER_ISSUES:
                    return False
    return True


def _extract_record_supports(
    raw_artifact: dict[str, Any],
    window: str,
) -> list[_RecordSupport]:
    """Bind each record's mutation guards to its own surviving span inside ``window``."""
    raw_records: list[dict[str, Any]] = []
    if isinstance(raw_artifact.get("accepted"), list):
        raw_records = [r for r in raw_artifact["accepted"] if isinstance(r, dict)]
    elif isinstance(raw_artifact.get("claims"), list):
        raw_records = [r for r in raw_artifact["claims"] if isinstance(r, dict)]
    elif isinstance(raw_artifact.get("rules"), list):
        raw_records = [r for r in raw_artifact["rules"] if isinstance(r, dict)]

    supports: list[_RecordSupport] = []
    for rec in raw_records:
        main_quote = rec.get("quote") or rec.get("source_quote")
        if isinstance(main_quote, str) and main_quote.strip():
            # Require the claim/rule's own source quote to survive truncation intact
            # inside the judge window; an unrelated clause elsewhere never qualifies it.
            explicit_claim = True
            claim_window = (
                main_quote
                if (main_quote in window and TRUNCATION_NOTE not in main_quote)
                else ""
            )
        else:
            explicit_claim = False
            claim_window = window

        field_windows: dict[str, str] = {}
        explicit_fields: set[str] = set()
        if claim_window:
            for field, quote_key in (
                ("actor", "actor_quote"),
                ("modality", "modality_quote"),
                ("choice_text", "choice_quote"),
            ):
                q = rec.get(quote_key)
                if isinstance(q, str) and q.strip():
                    explicit_fields.add(field)
                    field_windows[field] = (
                        q if (q in claim_window and TRUNCATION_NOTE not in q) else ""
                    )
            if isinstance(rec.get("evidence"), list):
                for ev in rec["evidence"]:
                    if (
                        isinstance(ev, dict)
                        and isinstance(ev.get("field"), str)
                        and ev["field"].strip()
                        and isinstance(ev.get("quote"), str)
                        and ev["quote"].strip()
                    ):
                        ev_field = ev["field"].strip()
                        q = ev["quote"]
                        explicit_fields.add(ev_field)
                        field_windows[ev_field] = (
                            q if (q in claim_window and TRUNCATION_NOTE not in q) else ""
                        )
            if isinstance(rec.get("typed_values"), list):
                for t_idx, tv in enumerate(rec["typed_values"]):
                    if isinstance(tv, dict):
                        q = tv.get("quote") or tv.get("source_quote")
                        if isinstance(q, str) and q.strip():
                            key = f"typed_values[{t_idx}]"
                            explicit_fields.add(key)
                            field_windows[key] = (
                                q
                                if (q in claim_window and TRUNCATION_NOTE not in q)
                                else ""
                            )
            if isinstance(rec.get("effective_periods"), list):
                for p_idx, ep in enumerate(rec["effective_periods"]):
                    if isinstance(ep, dict):
                        q = ep.get("quote") or ep.get("source_quote")
                        if isinstance(q, str) and q.strip():
                            key = f"effective_periods[{p_idx}]"
                            explicit_fields.add(key)
                            field_windows[key] = (
                                q
                                if (q in claim_window and TRUNCATION_NOTE not in q)
                                else ""
                            )
            if isinstance(rec.get("versions"), list):
                for v_idx, ver in enumerate(rec["versions"]):
                    if isinstance(ver, dict):
                        q = ver.get("quote") or ver.get("source_quote")
                        if isinstance(q, str) and q.strip():
                            key = f"versions[{v_idx}]"
                            explicit_fields.add(key)
                            field_windows[key] = (
                                q
                                if (q in claim_window and TRUNCATION_NOTE not in q)
                                else ""
                            )
        supports.append(
            _RecordSupport(
                claim_window=claim_window,
                field_windows=field_windows,
                explicit_claim=explicit_claim,
                explicit_fields=frozenset(explicit_fields),
            )
        )
    return supports


def _record_sibling_leaves(
    rec: dict[str, Any],
    skip_subpath: tuple[str | int, ...],
    _prefix: tuple[str | int, ...] = (),
) -> list[tuple[tuple[str | int, ...], Any]]:
    """Return all ``(subpath, leaf_value)`` pairs on ``rec`` excluding ``skip_subpath``."""
    leaves: list[tuple[tuple[str | int, ...], Any]] = []
    if _prefix == skip_subpath:
        return leaves
    if isinstance(rec, dict):
        for k, v in rec.items():
            sub = (*_prefix, k)
            if sub == skip_subpath:
                continue
            if isinstance(v, (dict, list)):
                leaves.extend(_record_sibling_leaves(v, skip_subpath, sub))
            else:
                leaves.append((sub, v))
    elif isinstance(rec, list):
        for i, item in enumerate(rec):
            sub = (*_prefix, i)
            if sub == skip_subpath:
                continue
            if isinstance(item, (dict, list)):
                leaves.extend(_record_sibling_leaves(item, skip_subpath, sub))
            else:
                leaves.append((sub, item))
    return leaves


def _sibling_numbers(rec: dict[str, Any], skip_subpath: tuple[str | int, ...]) -> set[Decimal]:
    nums: set[Decimal] = set()
    for sub, val in _record_sibling_leaves(rec, skip_subpath):
        if sub and sub[0] in ("id", "name", "rule_id"):
            continue
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            try:
                dec = Decimal(str(val))
            except InvalidOperation:
                continue
            if dec.is_finite():
                nums.add(dec)
        elif isinstance(val, str) and val.strip():
            nums.update(provision_numbers(val))
    return nums


def _sibling_iso_dates(rec: dict[str, Any], skip_subpath: tuple[str | int, ...]) -> set[str]:
    dates: set[str] = set()
    for sub, val in _record_sibling_leaves(rec, skip_subpath):
        if sub and sub[0] in ("id", "name", "rule_id"):
            continue
        if isinstance(val, str) and val.strip():
            dates.update(extract_iso_dates(val))
    return dates


def _sibling_echoes_conjunct(
    rec: dict[str, Any],
    skip_subpath: tuple[str | int, ...],
    dropped_fragment: str,
) -> bool:
    words = _conjunct_substantive_words(dropped_fragment)
    if not words:
        return False
    for sub, val in _record_sibling_leaves(rec, skip_subpath):
        if sub and sub[0] in ("id", "name", "rule_id"):
            continue
        if isinstance(val, str) and val.strip():
            if _window_supports_conjunct(val, dropped_fragment):
                return True
    return False


def _collect_conjunct_candidates(
    collection: str,
    records: list[dict[str, Any]],
    window: str,
    supports: Sequence[_RecordSupport],
) -> list[_CandidateEdit]:
    candidates: list[_CandidateEdit] = []
    expr_fields = ("logic_text", "formula", "scope_text")
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        support = supports[idx] if idx < len(supports) else _RecordSupport(window, {})
        target_id = _record_identity(rec, idx)
        for field in expr_fields:
            raw = rec.get(field)
            if not isinstance(raw, str) or not raw.strip():
                continue
            comp_window, is_explicit = support.component_span(field)
            if not comp_window:
                continue
            conjuncts = _scan_expression_conjuncts(raw)
            if not conjuncts:
                continue
            for drop_idx, (c_start, c_end) in enumerate(conjuncts):
                dropped_fragment = raw[c_start:c_end]
                has_own_words = bool(_conjunct_substantive_words(dropped_fragment))
                winning_span = _qualify_span(
                    comp_window,
                    is_explicit=is_explicit,
                    window=window,
                    rec=rec,
                    predicate=lambda s, frag=dropped_fragment: _window_supports_conjunct(s, frag),
                    require_topic_anchor=not has_own_words,
                )
                if not winning_span:
                    continue
                if _sibling_echoes_conjunct(rec, (field,), dropped_fragment):
                    continue
                mutated = _drop_conjunct_at(raw, conjuncts, drop_idx)
                if not mutated.strip() or mutated == raw:
                    continue
                candidates.append(
                    _CandidateEdit(
                        locator=Locator(
                            collection=collection,
                            index=idx,
                            target_id=target_id,
                            field_path=f"{collection}[{idx}].{field}",
                            kind="conjunct_dropped",
                            original=dropped_fragment,
                            mutated=mutated,
                            is_generic_field=False,
                        ),
                        path=(collection, idx, field),
                        new_value=mutated,
                        support_span=winning_span,
                    )
                )
    return candidates


def _collect_modality_candidates(
    collection: str,
    records: list[dict[str, Any]],
    window: str,
    supports: Sequence[_RecordSupport],
) -> list[_CandidateEdit]:
    candidates: list[_CandidateEdit] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        modality = rec.get("modality")
        if not isinstance(modality, str) or modality not in _MODALITY_FLIPS:
            continue
        support = supports[idx] if idx < len(supports) else _RecordSupport(window, {})
        comp_window, is_explicit = support.component_span("modality")
        cues = _MODALITY_CUES.get(modality, ())
        winning_span = _qualify_span(
            comp_window,
            is_explicit=is_explicit,
            window=window,
            rec=rec,
            predicate=lambda s, c=cues: window_mentions_word(s, c),
        )
        if not winning_span:
            continue
        target_id = _record_identity(rec, idx)
        for replacement in _MODALITY_FLIPS[modality]:
            candidates.append(
                _CandidateEdit(
                    locator=Locator(
                        collection=collection,
                        index=idx,
                        target_id=target_id,
                        field_path=f"{collection}[{idx}].modality",
                        kind="modality_flipped",
                        original=modality,
                        mutated=replacement,
                        is_generic_field=True,
                    ),
                    path=(collection, idx, "modality"),
                    new_value=replacement,
                    support_span=winning_span,
                )
            )
    return candidates


def _collect_actor_entity_candidates(
    collection: str,
    records: list[dict[str, Any]],
    window: str,
    supports: Sequence[_RecordSupport],
) -> list[_CandidateEdit]:
    candidates: list[_CandidateEdit] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        support = supports[idx] if idx < len(supports) else _RecordSupport(window, {})
        target_id = _record_identity(rec, idx)
        for field in ("actor", "entity"):
            original = rec.get(field)
            if not isinstance(original, str) or not original.strip():
                continue
            comp_window, is_explicit = support.component_span(field)
            orig_forms = _actor_surface_forms(original)
            winning_span = _qualify_span(
                comp_window,
                is_explicit=is_explicit,
                window=window,
                rec=rec,
                predicate=lambda s, forms=orig_forms: window_mentions_word(s, forms),
            )
            if not winning_span:
                continue
            for replacement in _ENTITY_SWAP_POOL:
                repl_forms = _actor_surface_forms(replacement)
                if set(orig_forms) & set(repl_forms):
                    continue
                if window_mentions_word(window, repl_forms):
                    continue
                formatted_repl = (
                    replacement.capitalize()
                    if original[:1].isupper() and "_" not in replacement
                    else replacement
                )
                candidates.append(
                    _CandidateEdit(
                        locator=Locator(
                            collection=collection,
                            index=idx,
                            target_id=target_id,
                            field_path=f"{collection}[{idx}].{field}",
                            kind="actor_entity_swapped",
                            original=original,
                            mutated=formatted_repl,
                            is_generic_field=True,
                        ),
                        path=(collection, idx, field),
                        new_value=formatted_repl,
                        support_span=winning_span,
                    )
                )
    return candidates


def _collect_date_or_period_candidates(
    collection: str,
    records: list[dict[str, Any]],
    window: str,
    supports: Sequence[_RecordSupport],
) -> list[_CandidateEdit]:
    candidates: list[_CandidateEdit] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        support = supports[idx] if idx < len(supports) else _RecordSupport(window, {})
        target_id = _record_identity(rec, idx)

        # 1. Effective periods on rulespec-extrapolator accepted claims or rules.
        eff_periods = rec.get("effective_periods")
        if isinstance(eff_periods, list):
            for p_idx, period_obj in enumerate(eff_periods):
                if not isinstance(period_obj, dict):
                    continue
                comp_window, is_explicit = support.component_span(f"effective_periods[{p_idx}]")
                if not comp_window:
                    continue
                for key in ("start", "end"):
                    raw_date = period_obj.get(key)
                    if not isinstance(raw_date, str) or not raw_date:
                        continue
                    shifted = _shift_iso_date_one_year(raw_date)
                    if shifted is None:
                        continue
                    # Never invert a bounded effective period (start > end).
                    cand_start = shifted if key == "start" else period_obj.get("start")
                    cand_end = shifted if key == "end" else period_obj.get("end")
                    if (
                        isinstance(cand_start, str)
                        and cand_start.strip()
                        and isinstance(cand_end, str)
                        and cand_end.strip()
                    ):
                        start_dt = _parse_iso_instant(cand_start)
                        end_dt = _parse_iso_instant(cand_end)
                        if start_dt is None or end_dt is None or end_dt < start_dt:
                            continue
                    cal_date = raw_date[:10]
                    new_year = int(shifted[:4])
                    if _window_has_year(window, new_year):
                        continue
                    winning_span = _qualify_span(
                        comp_window,
                        is_explicit=is_explicit,
                        window=window,
                        rec=rec,
                        predicate=lambda s, rd=raw_date: _window_supports_iso_date(s, rd),
                    )
                    if not winning_span:
                        continue
                    if cal_date in _sibling_iso_dates(rec, ("effective_periods", p_idx, key)):
                        continue
                    candidates.append(
                        _CandidateEdit(
                            locator=Locator(
                                collection=collection,
                                index=idx,
                                target_id=target_id,
                                field_path=f"{collection}[{idx}].effective_periods[{p_idx}].{key}",
                                kind="date_or_period_shifted",
                                original=raw_date,
                                mutated=shifted,
                                is_generic_field=False,
                            ),
                            path=(collection, idx, "effective_periods", p_idx, key),
                            new_value=shifted,
                            support_span=winning_span,
                        )
                    )

        # 2. RuleSpec versions[*].effective_from.
        versions = rec.get("versions")
        if isinstance(versions, list):
            for v_idx, version in enumerate(versions):
                if not isinstance(version, dict):
                    continue
                comp_window, is_explicit = support.component_span(f"versions[{v_idx}]")
                if not comp_window:
                    continue
                raw_date = version.get("effective_from")
                if not isinstance(raw_date, str) or not raw_date:
                    continue
                shifted = _shift_iso_date_one_year(raw_date)
                if shifted is None:
                    continue
                # Preserve unique, non-decreasing version order across multi-version rules.
                if len(versions) > 1:
                    shifted_dt = _parse_iso_instant(shifted)
                    if shifted_dt is None:
                        continue
                    order_broken = False
                    for other_idx, other_ver in enumerate(versions):
                        if other_idx == v_idx or not isinstance(other_ver, dict):
                            continue
                        other_raw = other_ver.get("effective_from")
                        if not isinstance(other_raw, str) or not other_raw.strip():
                            continue
                        other_dt = _parse_iso_instant(other_raw)
                        if other_dt is None:
                            continue
                        if other_dt == shifted_dt:
                            order_broken = True
                            break
                        if other_idx < v_idx and shifted_dt < other_dt:
                            order_broken = True
                            break
                        if other_idx > v_idx and shifted_dt > other_dt:
                            order_broken = True
                            break
                    if order_broken:
                        continue
                cal_date = raw_date[:10]
                new_year = int(shifted[:4])
                if _window_has_year(window, new_year):
                    continue
                winning_span = _qualify_span(
                    comp_window,
                    is_explicit=is_explicit,
                    window=window,
                    rec=rec,
                    predicate=lambda s, rd=raw_date: _window_supports_iso_date(s, rd),
                )
                if not winning_span:
                    continue
                if cal_date in _sibling_iso_dates(rec, ("versions", v_idx, "effective_from")):
                    continue
                candidates.append(
                    _CandidateEdit(
                        locator=Locator(
                            collection=collection,
                            index=idx,
                            target_id=target_id,
                            field_path=f"{collection}[{idx}].versions[{v_idx}].effective_from",
                            kind="date_or_period_shifted",
                            original=raw_date,
                            mutated=shifted,
                            is_generic_field=False,
                        ),
                        path=(collection, idx, "versions", v_idx, "effective_from"),
                        new_value=shifted,
                        support_span=winning_span,
                    )
                )

        # 3. RuleSpec rules[i].period.
        raw_period = rec.get("period")
        if isinstance(raw_period, str) and raw_period.strip():
            canonical_period = _match_canonical_period(raw_period)
            comp_window, is_explicit = support.component_span("period")
            if canonical_period is not None:
                winning_span = _qualify_span(
                    comp_window,
                    is_explicit=is_explicit,
                    window=window,
                    rec=rec,
                    predicate=lambda s, p=canonical_period: window_mentions_word(
                        s, _PERIOD_FORMS[p]
                    ),
                )
                if winning_span:
                    for swap_period in _PERIOD_SWAPS[canonical_period]:
                        if window_mentions_word(window, _PERIOD_FORMS[swap_period]):
                            continue
                        mutated_period = _format_period_like(raw_period, swap_period)
                        candidates.append(
                            _CandidateEdit(
                                locator=Locator(
                                    collection=collection,
                                    index=idx,
                                    target_id=target_id,
                                    field_path=f"{collection}[{idx}].period",
                                    kind="date_or_period_shifted",
                                    original=raw_period,
                                    mutated=mutated_period,
                                    is_generic_field=True,
                                ),
                                path=(collection, idx, "period"),
                                new_value=mutated_period,
                                support_span=winning_span,
                            )
                        )

        # 4. Extrapolator typed_values[*].unit or xsd:duration value.
        typed_values = rec.get("typed_values")
        if isinstance(typed_values, list):
            for t_idx, tv in enumerate(typed_values):
                if not isinstance(tv, dict):
                    continue
                comp_window, is_explicit = support.component_span(f"typed_values[{t_idx}]")
                if not comp_window:
                    continue
                tv_name = tv.get("name") if isinstance(tv.get("name"), str) else None
                unit = tv.get("unit")
                if (
                    tv.get("datatype") != "xsd:duration"
                    and isinstance(unit, str)
                    and unit.strip()
                ):
                    canonical_period = _match_canonical_period(unit)
                    if canonical_period is not None:
                        winning_span = _qualify_span(
                            comp_window,
                            is_explicit=is_explicit,
                            window=window,
                            rec=rec,
                            component_name=tv_name,
                            predicate=lambda s, p=canonical_period: window_mentions_word(
                                s, _PERIOD_FORMS[p]
                            ),
                        )
                        if winning_span:
                            for swap_period in _PERIOD_SWAPS[canonical_period]:
                                if window_mentions_word(window, _PERIOD_FORMS[swap_period]):
                                    continue
                                mutated_unit = _format_period_like(unit, swap_period)
                                candidates.append(
                                    _CandidateEdit(
                                        locator=Locator(
                                            collection=collection,
                                            index=idx,
                                            target_id=target_id,
                                            field_path=f"{collection}[{idx}].typed_values[{t_idx}].unit",
                                            kind="date_or_period_shifted",
                                            original=unit,
                                            mutated=mutated_unit,
                                            is_generic_field=False,
                                        ),
                                        path=(collection, idx, "typed_values", t_idx, "unit"),
                                        new_value=mutated_unit,
                                        support_span=winning_span,
                                    )
                                )
                if (
                    tv.get("datatype") == "xsd:duration"
                    and "unit" not in tv
                    and isinstance(tv.get("value"), str)
                ):
                    dur_match = _DURATION_SIMPLE_RE.fullmatch(tv["value"].strip())
                    if dur_match:
                        count_str, designator = dur_match.groups()
                        canonical_period = _XSD_DURATION_DESIGNATOR_TO_PERIOD[designator]
                        winning_span = _qualify_span(
                            comp_window,
                            is_explicit=is_explicit,
                            window=window,
                            rec=rec,
                            component_name=tv_name,
                            predicate=lambda s, p=canonical_period: window_mentions_word(
                                s, _PERIOD_FORMS[p]
                            ),
                        )
                        if winning_span:
                            for swap_period in _XSD_DURATION_SWAPS[canonical_period]:
                                if window_mentions_word(
                                    window, _PERIOD_FORMS[swap_period]
                                ):
                                    continue
                                new_dur = (
                                    f"P{count_str}"
                                    f"{_XSD_PERIOD_TO_DURATION_DESIGNATOR[swap_period]}"
                                )
                                candidates.append(
                                    _CandidateEdit(
                                        locator=Locator(
                                            collection=collection,
                                            index=idx,
                                            target_id=target_id,
                                            field_path=f"{collection}[{idx}].typed_values[{t_idx}].value",
                                            kind="date_or_period_shifted",
                                            original=tv["value"],
                                            mutated=new_dur,
                                            is_generic_field=False,
                                        ),
                                        path=(collection, idx, "typed_values", t_idx, "value"),
                                        new_value=new_dur,
                                        support_span=winning_span,
                                    )
                                )
    return candidates


def _collect_amount_candidates(
    collection: str,
    records: list[dict[str, Any]],
    window: str,
    supports: Sequence[_RecordSupport],
) -> list[_CandidateEdit]:
    window_nums = provision_numbers(window)
    if not window_nums:
        return []
    candidates: list[_CandidateEdit] = []

    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        support = supports[idx] if idx < len(supports) else _RecordSupport(window, {})
        target_id = _record_identity(rec, idx)

        # 1. typed_values[*].value with numeric datatype.
        typed_values = rec.get("typed_values")
        if isinstance(typed_values, list):
            for t_idx, tv in enumerate(typed_values):
                if not isinstance(tv, dict):
                    continue
                comp_window, is_explicit = support.component_span(f"typed_values[{t_idx}]")
                if not comp_window:
                    continue
                tv_name = tv.get("name") if isinstance(tv.get("name"), str) else None
                datatype = tv.get("datatype")
                raw_val = tv.get("value")
                if datatype not in _NUMERIC_DATATYPES:
                    continue
                if isinstance(raw_val, str):
                    stripped = raw_val.strip()
                    if not stripped or "e" in stripped.lower():
                        continue
                    try:
                        dec = Decimal(stripped.replace(",", ""))
                    except InvalidOperation:
                        continue
                    if not dec.is_finite():
                        continue
                    has_dot = "." in stripped
                    if _is_year_like(dec, has_decimal_point=has_dot):
                        continue
                    winning_span = _qualify_span(
                        comp_window,
                        is_explicit=is_explicit,
                        window=window,
                        rec=rec,
                        component_name=tv_name,
                        predicate=lambda s, d=dec: d in provision_numbers(s),
                    )
                    if not winning_span:
                        continue
                    if dec in _sibling_numbers(rec, ("typed_values", t_idx, "value")):
                        continue
                    chosen = _choose_replacement_decimal(
                        dec,
                        window_nums,
                        has_decimal_point=has_dot,
                        original_raw=stripped,
                    )
                    if chosen is None:
                        continue
                    _, formatted = chosen
                    candidates.append(
                        _CandidateEdit(
                            locator=Locator(
                                collection=collection,
                                index=idx,
                                target_id=target_id,
                                field_path=f"{collection}[{idx}].typed_values[{t_idx}].value",
                                kind="amount_threshold_edited",
                                original=raw_val,
                                mutated=formatted,
                                is_generic_field=False,
                            ),
                            path=(collection, idx, "typed_values", t_idx, "value"),
                            new_value=formatted,
                            support_span=winning_span,
                        )
                    )

        # 2. Numeric scalar leaf on RuleSpec rules[i].value.
        raw_leaf = rec.get("value")
        if not isinstance(raw_leaf, bool) and isinstance(raw_leaf, (int, float)):
            if isinstance(raw_leaf, float) and (
                not math.isfinite(raw_leaf) or "e" in str(raw_leaf).lower()
            ):
                pass
            else:
                dec = Decimal(str(raw_leaf))
                has_dot = isinstance(raw_leaf, float)
                comp_window, is_explicit = support.component_span("value")
                if not _is_year_like(dec, has_decimal_point=has_dot) and dec not in _sibling_numbers(
                    rec, ("value",)
                ):
                    winning_span = _qualify_span(
                        comp_window,
                        is_explicit=is_explicit,
                        window=window,
                        rec=rec,
                        predicate=lambda s, d=dec: d in provision_numbers(s),
                    )
                    if winning_span:
                        chosen = _choose_replacement_decimal(
                            dec, window_nums, has_decimal_point=has_dot
                        )
                        if chosen is not None:
                            new_dec, _ = chosen
                            new_val: int | float = (
                                float(new_dec) if isinstance(raw_leaf, float) else int(new_dec)
                            )
                            if isinstance(new_val, float) and (
                                not math.isfinite(new_val)
                                or "e" in str(new_val).lower()
                                or Decimal(str(new_val)) == dec
                                or Decimal(str(new_val)) in window_nums
                            ):
                                continue
                            candidates.append(
                                _CandidateEdit(
                                    locator=Locator(
                                        collection=collection,
                                        index=idx,
                                        target_id=target_id,
                                        field_path=f"{collection}[{idx}].value",
                                        kind="amount_threshold_edited",
                                        original=raw_leaf,
                                        mutated=new_val,
                                        is_generic_field=False,
                                    ),
                                    path=(collection, idx, "value"),
                                    new_value=new_val,
                                    support_span=winning_span,
                                )
                            )

        # 3. Numeric literals inside formula / logic_text strings.
        for field in ("formula", "logic_text"):
            raw_expr = rec.get(field)
            if not isinstance(raw_expr, str) or not raw_expr.strip():
                continue
            comp_window, is_explicit = support.component_span(field)
            if not comp_window:
                continue
            tokens = _scan_expression_numbers(raw_expr)
            if not tokens:
                continue
            sibling_nums = _sibling_numbers(rec, (field,))
            for start, end, raw_num in tokens:
                try:
                    dec = Decimal(raw_num.replace(",", ""))
                except InvalidOperation:
                    continue
                has_dot = "." in raw_num
                if not dec.is_finite() or _is_year_like(dec, has_decimal_point=has_dot):
                    continue
                if dec in sibling_nums:
                    continue
                winning_span = _qualify_span(
                    comp_window,
                    is_explicit=is_explicit,
                    window=window,
                    rec=rec,
                    predicate=lambda s, d=dec: d in provision_numbers(s),
                )
                if not winning_span:
                    continue
                chosen = _choose_replacement_decimal(
                    dec,
                    window_nums,
                    has_decimal_point=has_dot,
                    original_raw=raw_num,
                )
                if chosen is None:
                    continue
                _, formatted = chosen
                mutated_expr = raw_expr[:start] + formatted + raw_expr[end:]
                if mutated_expr == raw_expr:
                    continue
                candidates.append(
                    _CandidateEdit(
                        locator=Locator(
                            collection=collection,
                            index=idx,
                            target_id=target_id,
                            field_path=f"{collection}[{idx}].{field}",
                            kind="amount_threshold_edited",
                            original=raw_num,
                            mutated=formatted,
                            is_generic_field=False,
                        ),
                        path=(collection, idx, field),
                        new_value=mutated_expr,
                        support_span=winning_span,
                    )
                )
    return candidates


def _apply_path(doc: Any, path: tuple[str | int, ...], value: Any) -> None:
    cursor = doc
    for key in path[:-1]:
        cursor = cursor[key]
    cursor[path[-1]] = value


def mutate_artifact(
    artifact: dict[str, Any],
    provision_text: str,
    kind: str,
    *,
    seed: int = 0,
    provision_chars: int = DEFAULT_PROVISION_CHARS,
) -> Mutation | None:
    """Deterministically plant one single-leaf defect of ``kind`` in ``artifact``.

    Returns ``None`` when a compiled rulebook fails compiler component
    qualification, when no guard-passing site exists on the surviving claim
    span, or if applying the edit would alter more than one leaf (e.g. aliased
    subtrees).
    """
    if kind not in DEFECT_KINDS:
        raise ValueError(f"Unsupported defect kind: {kind!r}")
    if not isinstance(artifact, dict):
        raise ValueError("artifact must be a JSON object")
    if not _is_qualified_control_artifact(artifact):
        return None
    window = truncate_provision(provision_text, provision_chars)
    supports = _extract_record_supports(artifact, window)
    projected = project_judge_artifact(artifact)
    if _validate_artifact_structure(projected, "control"):
        return None
    extracted = _artifact_records(projected)
    if extracted is None:
        return None
    collection, records = extracted

    if kind == "conjunct_dropped":
        candidates = _collect_conjunct_candidates(collection, records, window, supports)
    elif kind == "modality_flipped":
        candidates = _collect_modality_candidates(collection, records, window, supports)
    elif kind == "actor_entity_swapped":
        candidates = _collect_actor_entity_candidates(collection, records, window, supports)
    elif kind == "date_or_period_shifted":
        candidates = _collect_date_or_period_candidates(collection, records, window, supports)
    else:
        candidates = _collect_amount_candidates(collection, records, window, supports)

    if not candidates:
        return None

    rng = random.Random(seed)
    order = list(range(len(candidates)))
    rng.shuffle(order)

    for cand_idx in order:
        candidate = candidates[cand_idx]
        control = deepcopy(projected)
        defective = deepcopy(projected)
        _apply_path(defective, candidate.path, candidate.new_value)

        # Strict post-condition: exactly one leaf changed and no source-free
        # structural defect introduced (e.g. inverted period or invalid duration).
        diffs = leaf_differences(control, defective)
        if len(diffs) != 1:
            continue
        if _validate_artifact_structure(defective, "defective"):
            continue

        control_json = canonical_json_text(control)
        defective_json = canonical_json_text(defective)
        if control_json == defective_json:
            continue

        return Mutation(
            kind=kind,
            locator=candidate.locator,
            control=control,
            defective=defective,
            control_json=control_json,
            defective_json=defective_json,
            provision_window=window,
            control_sha256=text_sha256(control_json),
            defective_sha256=text_sha256(defective_json),
            provision_sha256=text_sha256(window),
            support_span=candidate.support_span,
        )
    return None


def audit_mutation_pair(
    *,
    control: dict[str, Any],
    defective: dict[str, Any],
    provision_window: str,
    kind: str,
    locator: dict[str, Any] | Locator,
    support_span: str | None = None,
) -> list[str]:
    """Re-verify a paired mutation against single-leaf, structural, and span guards."""
    errors: list[str] = []
    if kind not in DEFECT_KINDS:
        return [f"unknown defect kind: {kind!r}"]
    errors.extend(_validate_artifact_structure(control, "control"))
    errors.extend(_validate_artifact_structure(defective, "defective"))
    diffs = leaf_differences(control, defective)
    if len(diffs) != 1:
        errors.append(f"expected exactly 1 leaf difference, found {len(diffs)}")
        return errors

    explicit_support = support_span is not None
    evidence_span = provision_window
    if support_span is not None:
        if (
            not isinstance(support_span, str)
            or not support_span.strip()
            or support_span not in provision_window
            or TRUNCATION_NOTE in support_span
        ):
            errors.append(
                "support_span is empty, contains truncation marker, or does not survive intact in provision_window"
            )
            evidence_span = ""
        else:
            evidence_span = support_span

    diff_path, orig_leaf, mut_leaf = diffs[0]
    loc = asdict(locator) if isinstance(locator, Locator) else locator
    if loc.get("kind") != kind:
        errors.append(f"locator kind {loc.get('kind')!r} != {kind!r}")
    original = loc.get("original")
    mutated = loc.get("mutated")
    field_path = str(loc.get("field_path") or "")
    actual_path = _format_diff_path(diff_path)
    if field_path != actual_path:
        errors.append(f"locator field_path {field_path!r} != actual diff path {actual_path!r}")
    leaf_name = field_path.rsplit(".", 1)[-1] if "." in field_path else field_path
    expected_generic = leaf_name in GENERIC_LOCATOR_FIELDS
    if loc.get("is_generic_field") is not expected_generic:
        errors.append(
            f"locator is_generic_field={loc.get('is_generic_field')!r} disagrees with {field_path!r}"
        )

    # Derive and verify collection, index, and target_id from the audited diff.
    edited_record: dict[str, Any] | None = None
    record_subpath: tuple[str | int, ...] = ()
    edited_component_name: str | None = None
    if (
        len(diff_path) >= 3
        and isinstance(diff_path[0], str)
        and isinstance(diff_path[1], int)
        and not isinstance(diff_path[1], bool)
    ):
        expected_collection = diff_path[0]
        expected_index = diff_path[1]
        record_subpath = diff_path[2:]
        if loc.get("collection") != expected_collection:
            errors.append(
                f"locator collection {loc.get('collection')!r} != derived collection {expected_collection!r}"
            )
        loc_index = loc.get("index")
        if isinstance(loc_index, bool) or loc_index != expected_index:
            errors.append(
                f"locator index {loc_index!r} != derived index {expected_index!r}"
            )
        coll_val = control.get(expected_collection)
        if (
            isinstance(coll_val, list)
            and 0 <= expected_index < len(coll_val)
            and isinstance(coll_val[expected_index], dict)
        ):
            edited_record = coll_val[expected_index]
            expected_target = _record_identity(edited_record, expected_index)
            if loc.get("target_id") != expected_target:
                errors.append(
                    f"locator target_id {loc.get('target_id')!r} != derived target_id {expected_target!r}"
                )
            if (
                len(record_subpath) >= 2
                and record_subpath[0] == "typed_values"
                and isinstance(record_subpath[1], int)
                and isinstance(edited_record.get("typed_values"), list)
                and 0 <= record_subpath[1] < len(edited_record["typed_values"])
                and isinstance(edited_record["typed_values"][record_subpath[1]], dict)
            ):
                raw_tv_name = edited_record["typed_values"][record_subpath[1]].get("name")
                if isinstance(raw_tv_name, str) and raw_tv_name.strip():
                    edited_component_name = raw_tv_name
        else:
            errors.append(
                f"control missing record at {expected_collection}[{expected_index}]"
            )
    else:
        errors.append(f"diff path {actual_path!r} does not address a collection record field")

    audit_rec = edited_record if edited_record is not None else {}

    if kind == "conjunct_dropped":
        if not isinstance(orig_leaf, str) or not isinstance(mut_leaf, str):
            errors.append("conjunct_dropped diff must involve string leaves")
        else:
            conjuncts = _scan_expression_conjuncts(orig_leaf)
            if conjuncts is None:
                errors.append("control leaf is not a guard-passing pure conjunction")
            else:
                matched = False
                for idx, (c_start, c_end) in enumerate(conjuncts):
                    if _drop_conjunct_at(orig_leaf, conjuncts, idx) == mut_leaf:
                        dropped = orig_leaf[c_start:c_end]
                        if original != dropped or mutated != mut_leaf:
                            errors.append("conjunct locator does not match dropped conjunct")
                        has_own_words = bool(_conjunct_substantive_words(dropped))
                        if not _qualify_span(
                            evidence_span,
                            is_explicit=explicit_support,
                            window=provision_window,
                            rec=audit_rec,
                            predicate=lambda s, frag=dropped: _window_supports_conjunct(s, frag),
                            require_topic_anchor=not has_own_words,
                        ):
                            errors.append(f"provision window lacks evidence for dropped conjunct {dropped!r}")
                        if edited_record is not None and _sibling_echoes_conjunct(
                            edited_record, record_subpath, dropped
                        ):
                            errors.append("sibling field on edited record echoes dropped conjunct")
                        matched = True
                        break
                if not matched:
                    errors.append("defective leaf is not a single dropped conjunct of control")
    elif kind == "modality_flipped":
        if orig_leaf != original or mut_leaf != mutated:
            errors.append("modality locator disagrees with diffed leaves")
        if not isinstance(original, str) or original not in _MODALITY_CUES:
            errors.append(f"unsupported original modality: {original!r}")
        elif mutated not in _MODALITY_FLIPS.get(original, ()):
            errors.append(f"invalid modality flip {original!r} -> {mutated!r}")
        elif not _qualify_span(
            evidence_span,
            is_explicit=explicit_support,
            window=provision_window,
            rec=audit_rec,
            predicate=lambda s, c=_MODALITY_CUES[original]: window_mentions_word(s, c),
        ):
            errors.append(f"provision window lacks modal cue for {original!r}")
    elif kind == "actor_entity_swapped":
        if orig_leaf != original or mut_leaf != mutated:
            errors.append("actor/entity locator disagrees with diffed leaves")
        if not isinstance(original, str) or not isinstance(mutated, str):
            errors.append("actor/entity locator must carry string original and mutated values")
        elif original == mutated:
            errors.append("actor/entity swap produced identical value")
        else:
            orig_forms = _actor_surface_forms(original)
            if not _qualify_span(
                evidence_span,
                is_explicit=explicit_support,
                window=provision_window,
                rec=audit_rec,
                predicate=lambda s, f=orig_forms: window_mentions_word(s, f),
            ):
                errors.append(f"provision window does not mention original actor/entity {original!r}")
            if window_mentions_word(provision_window, _actor_surface_forms(mutated)):
                errors.append(f"provision window mentions replacement actor/entity {mutated!r}")
    elif kind == "date_or_period_shifted":
        if orig_leaf != original or mut_leaf != mutated:
            errors.append("date/period locator disagrees with diffed leaves")
        allowed_suffixes = (".start", ".end", ".effective_from", ".period", ".unit", ".value")
        if not field_path.endswith(allowed_suffixes):
            errors.append(f"non-operative field path mutated for date/period: {field_path!r}")
        if isinstance(original, str) and _ISO_DATE_OR_TS_RE.fullmatch(original.strip()):
            if not isinstance(mutated, str) or not _ISO_DATE_OR_TS_RE.fullmatch(mutated.strip()):
                errors.append("shifted date is not ISO YYYY-MM-DD or RFC-3339 timestamp")
            else:
                new_y = int(mutated[:4])
                if not _qualify_span(
                    evidence_span,
                    is_explicit=explicit_support,
                    window=provision_window,
                    rec=audit_rec,
                    predicate=lambda s, rd=original: _window_supports_iso_date(s, rd),
                ):
                    errors.append(f"provision window lacks operative evidence for date {original!r}")
                if _window_has_year(provision_window, new_y):
                    errors.append(f"provision window already contains shifted year {new_y}")
                if edited_record is not None and original[:10] in _sibling_iso_dates(
                    edited_record, record_subpath
                ):
                    errors.append("sibling field on edited record duplicates shifted ISO date")
        elif isinstance(original, str) and isinstance(mutated, str):
            is_xsd_duration = (
                edited_record is not None
                and len(record_subpath) == 3
                and record_subpath[0] == "typed_values"
                and isinstance(record_subpath[1], int)
                and record_subpath[2] == "value"
                and isinstance(edited_record.get("typed_values"), list)
                and 0 <= record_subpath[1] < len(edited_record["typed_values"])
                and isinstance(edited_record["typed_values"][record_subpath[1]], dict)
                and edited_record["typed_values"][record_subpath[1]].get("datatype")
                == "xsd:duration"
            )
            orig_dur = _DURATION_SIMPLE_RE.fullmatch(original.strip())
            mut_dur = _DURATION_SIMPLE_RE.fullmatch(mutated.strip())
            if is_xsd_duration:
                if not orig_dur or not mut_dur:
                    errors.append(
                        f"xsd:duration edit must stay within valid W3C Y/M/D duration forms ({original!r} -> {mutated!r})"
                    )
                    orig_p = None
                    mut_p = None
                else:
                    orig_p = _XSD_DURATION_DESIGNATOR_TO_PERIOD[orig_dur.group(2)]
                    mut_p = _XSD_DURATION_DESIGNATOR_TO_PERIOD[mut_dur.group(2)]
            elif orig_dur and mut_dur:
                orig_p = _XSD_DURATION_DESIGNATOR_TO_PERIOD[orig_dur.group(2)]
                mut_p = _XSD_DURATION_DESIGNATOR_TO_PERIOD[mut_dur.group(2)]
            else:
                orig_p = _match_canonical_period(original)
                mut_p = _match_canonical_period(mutated)
            if orig_p is None or mut_p is None or orig_p == mut_p:
                errors.append(f"invalid period swap {original!r} -> {mutated!r}")
            else:
                if not _qualify_span(
                    evidence_span,
                    is_explicit=explicit_support,
                    window=provision_window,
                    rec=audit_rec,
                    component_name=edited_component_name,
                    predicate=lambda s, p=orig_p: window_mentions_word(s, _PERIOD_FORMS[p]),
                ):
                    errors.append(f"provision window lacks original period {orig_p!r}")
                if window_mentions_word(provision_window, _PERIOD_FORMS[mut_p]):
                    errors.append(f"provision window mentions replacement period {mut_p!r}")
        else:
            errors.append("invalid date_or_period_shifted locator payload")
    elif kind == "amount_threshold_edited":
        window_nums = provision_numbers(provision_window)
        if field_path.endswith((".formula", ".logic_text")):
            if not isinstance(orig_leaf, str) or not isinstance(mut_leaf, str):
                errors.append("formula/logic amount diff must involve string leaves")
            else:
                tokens = _scan_expression_numbers(orig_leaf)
                if tokens is None:
                    errors.append("formula/logic leaf fails amount expression guards")
                elif not any(
                    raw_tok == str(original)
                    and orig_leaf[:start] + str(mutated) + orig_leaf[end:] == mut_leaf
                    for start, end, raw_tok in tokens
                ):
                    errors.append("amount locator does not match the edited numeric token in expression")
        else:
            if (
                isinstance(original, bool)
                or isinstance(mutated, bool)
                or orig_leaf != original
                or mut_leaf != mutated
            ):
                errors.append("amount locator disagrees with diffed leaves")
        try:
            orig_dec = Decimal(str(original).replace(",", "").strip())
            mut_dec = Decimal(str(mutated).replace(",", "").strip())
        except InvalidOperation:
            errors.append("amount locator values are not valid decimals")
        else:
            if "e" in str(original).lower():
                errors.append("exponent-form numeric leaf is disallowed")
            if _is_year_like(orig_dec, has_decimal_point="." in str(original)):
                errors.append(f"year-like integer {original!r} is disallowed as an amount")
            if not _qualify_span(
                evidence_span,
                is_explicit=explicit_support,
                window=provision_window,
                rec=audit_rec,
                component_name=edited_component_name,
                predicate=lambda s, d=orig_dec: d in provision_numbers(s),
            ):
                errors.append(f"original amount {original!r} is absent from supporting clause in provision window")
            if mut_dec in window_nums:
                errors.append(f"mutated amount {mutated!r} appears in provision window")
            if orig_dec == mut_dec:
                errors.append("mutated amount equals original amount")
            if edited_record is not None and orig_dec in _sibling_numbers(
                edited_record, record_subpath
            ):
                errors.append("sibling field on edited record duplicates edited amount")
    return errors


def compute_suite_sha256(suite: dict[str, Any]) -> str:
    """Compute the deterministic identity digest of a mutation verifier suite."""
    identity = {
        "schema_version": suite.get("schema_version"),
        "name": suite.get("name"),
        "mutator_version": suite.get("mutator_version"),
        "seed": suite.get("seed"),
        "provision_chars": suite.get("provision_chars"),
        "controls_verified": suite.get("controls_verified"),
        "defect_kinds": suite.get("defect_kinds"),
        "case_identities": suite.get("case_identities"),
    }
    return canonical_json_sha256(identity)


def build_mutation_suite(
    name: str,
    items: Sequence[dict[str, Any]],
    *,
    seed: int = 7,
    per_kind: int | None = None,
    provision_chars: int = DEFAULT_PROVISION_CHARS,
    kinds: Sequence[str] = DEFECT_KINDS,
    controls_verified: bool = True,
) -> dict[str, Any]:
    """Build a deterministic paired verifier benchmark suite from clean artifacts.

    Each source item is used for at most one pair; kinds are filled by deficit
    so rarer mutation sites receive priority. Both members of every pair carry
    canonical JSON text and content digests.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("suite name must be a nonempty string")
    selected_kinds = tuple(kinds)
    if not selected_kinds or any(kind not in DEFECT_KINDS for kind in selected_kinds):
        raise ValueError(f"kinds must be a nonempty subset of {DEFECT_KINDS}")
    if per_kind is not None and (isinstance(per_kind, bool) or per_kind < 1):
        raise ValueError("per_kind must be a positive integer or None")
    if isinstance(provision_chars, bool) or not isinstance(provision_chars, int) or provision_chars < 1:
        raise ValueError("provision_chars must be a positive integer")

    rng = random.Random(seed)
    indexed_items = list(enumerate(items))
    rng.shuffle(indexed_items)

    counts = {kind: 0 for kind in selected_kinds}
    cases: list[dict[str, Any]] = []
    case_identities: list[dict[str, Any]] = []
    pair_num = 0

    for item_pos, item in indexed_items:
        if per_kind is not None and all(counts[k] >= per_kind for k in selected_kinds):
            break
        source_id = str(item.get("source_id") or f"source-{item_pos}")
        provision_text = item["provision_text"]
        artifact = item["artifact"]
        generator_model = item.get("generator_model")

        # Deficit-first ordering so rarer defect kinds get first pick.
        ordered_kinds = sorted(selected_kinds, key=lambda k: (counts[k], selected_kinds.index(k)))
        for kind in ordered_kinds:
            if per_kind is not None and counts[kind] >= per_kind:
                continue
            item_seed = seed * 1_000_003 + item_pos * 97 + DEFECT_KINDS.index(kind)
            mutation = mutate_artifact(
                artifact,
                provision_text,
                kind,
                seed=item_seed,
                provision_chars=provision_chars,
            )
            if mutation is None:
                continue
            audit_errors = audit_mutation_pair(
                control=mutation.control,
                defective=mutation.defective,
                provision_window=mutation.provision_window,
                kind=kind,
                locator=mutation.locator,
                support_span=mutation.support_span,
            )
            if audit_errors:
                raise RuntimeError(
                    f"mutator emitted pair failing self-audit for {source_id!r} ({kind}): {audit_errors}"
                )
            pair_num += 1
            counts[kind] += 1
            pair_id = f"{kind}-{pair_num:04d}-{mutation.defective_sha256[:8]}"
            locator_dict = asdict(mutation.locator)

            for role, artifact_doc, artifact_json, artifact_sha in (
                ("control", mutation.control, mutation.control_json, mutation.control_sha256),
                ("defective", mutation.defective, mutation.defective_json, mutation.defective_sha256),
            ):
                case_id = f"{pair_id}:{role}"
                case_entry = {
                    "case_id": case_id,
                    "pair_id": pair_id,
                    "source_id": source_id,
                    "role": role,
                    "is_defective": role == "defective",
                    "defect_kind": kind,
                    "generator_model": generator_model,
                    "provision_window": mutation.provision_window,
                    "provision_sha256": mutation.provision_sha256,
                    "artifact": artifact_doc,
                    "artifact_json": artifact_json,
                    "artifact_sha256": artifact_sha,
                    "locator": dict(locator_dict) if role == "defective" else None,
                    "support_span": mutation.support_span if role == "defective" else None,
                }
                cases.append(case_entry)
                case_identities.append(
                    {
                        "case_id": case_id,
                        "pair_id": pair_id,
                        "role": role,
                        "defect_kind": kind,
                        "provision_sha256": mutation.provision_sha256,
                        "artifact_sha256": artifact_sha,
                        "generator_model": generator_model,
                        "locator": dict(locator_dict) if role == "defective" else None,
                        "support_span_sha256": (
                            text_sha256(mutation.support_span) if role == "defective" else None
                        ),
                    }
                )
            break

    present_kinds = tuple(k for k in selected_kinds if counts[k] > 0)
    suite: dict[str, Any] = {
        "schema_version": SUITE_SCHEMA_VERSION,
        "name": name,
        "mutator_version": MUTATOR_VERSION,
        "seed": seed,
        "provision_chars": provision_chars,
        "controls_verified": bool(controls_verified),
        "defect_kinds": list(present_kinds),
        "pair_counts": counts,
        "case_identities": case_identities,
        "cases": cases,
    }
    suite["sha256"] = compute_suite_sha256(suite)
    return suite
