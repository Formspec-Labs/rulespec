"""EncodeBench-style grounding probes for extraction and verification discipline.

Ships two deterministic fixtures inspired by EncodeBench UK grounding discipline:

1. ``separate_regulation_negative_control`` — a statute establishing entitlement
   conditions only and delegating payment rates to separate regulations. Any
   monetary rate literal (in prose OR typed values carrying a monetary unit or
   rate role) fails closed, as do malformed or empty claim lists.
2. ``post_cutoff_recency_probe`` — a post-cutoff 2026-27 provision carrying
   novel thresholds and effective date. Extraction must recover the supplied
   post-cutoff values under their matching roles and reject stale memorized
   pre-cutoff figures or swapped thresholds.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from importlib import resources
import json
import re
from typing import Any

from .mutator import (
    _mask_non_amount_tokens,
    extract_iso_dates,
    provision_numbers,
    window_mentions_word,
)

_PROBES_SCHEMA_VERSION = "rulespec-grounding-probes/1"
_ISO_DATE_EXACT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?P<currency>[$£€])?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"(?P<pct>%)?"
    r"(?![A-Za-z0-9_]|\.\d)"
)
_CURRENCY_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])[$£€]"
    r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"(?![A-Za-z0-9_]|\.\d)"
)
_WORD_CURRENCY_AFTER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s*(?:GBP|USD|EUR|CAD|AUD|pounds?|sterling|dollars?|euros?|pence)\b",
    re.IGNORECASE,
)
_WORD_CURRENCY_BEFORE_RE = re.compile(
    r"\b(?:GBP|USD|EUR|CAD|AUD)\s*"
    r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?![A-Za-z0-9_]|\.\d)",
    re.IGNORECASE,
)
_PERCENT_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)%"
)
_MONETARY_UNIT_TOKENS: frozenset[str] = frozenset(
    {
        "usd",
        "gbp",
        "eur",
        "cad",
        "aud",
        "dollar",
        "dollars",
        "pound",
        "pounds",
        "sterling",
        "euro",
        "euros",
        "pence",
        "penny",
        "cent",
        "cents",
    }
)
_MONETARY_ROLE_TOKENS: frozenset[str] = frozenset(
    {"amount", "payment", "allowance", "threshold", "benefit", "fee", "cap", "grant"}
)
_PERIODIC_RATE_TOKENS: frozenset[str] = frozenset({"weekly", "daily", "monthly", "annual"})


@dataclass(frozen=True)
class GroundingProbe:
    """A pinned grounding discipline probe fixture."""

    id: str
    probe_kind: str
    title: str
    citation: str
    description: str
    provision_text: str
    required_literals: tuple[str, ...]
    forbidden_literals: tuple[str, ...]
    stale_memorized_literals: tuple[str, ...]
    required_role_bindings: tuple[tuple[str, str], ...] = ()
    forbid_all_ungrounded_numbers: bool = True
    require_nonempty_claims: bool = True


@dataclass(frozen=True)
class GroundingProbeResult:
    """Deterministic pass/fail outcome for a single grounding probe."""

    probe_id: str
    probe_kind: str
    passed: bool
    claim_count: int
    ungrounded_literals: tuple[str, ...]
    forbidden_literals_found: tuple[str, ...]
    stale_literals_found: tuple[str, ...]
    missing_required_literals: tuple[str, ...]
    role_binding_mismatches: tuple[str, ...]
    reasons: tuple[str, ...]


def load_grounding_probes() -> tuple[GroundingProbe, ...]:
    """Load the packaged grounding probe fixtures."""
    raw = (
        resources.files(__package__)
        .joinpath("fixtures", "grounding_probes.json")
        .read_text(encoding="utf-8")
    )
    payload = json.loads(raw)
    if payload.get("schema_version") != _PROBES_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported grounding probes schema: {payload.get('schema_version')!r}"
        )
    probes: list[GroundingProbe] = []
    for entry in payload["probes"]:
        raw_bindings = entry.get("required_role_bindings") or {}
        bindings = tuple(sorted((str(k), str(v)) for k, v in raw_bindings.items()))
        probes.append(
            GroundingProbe(
                id=entry["id"],
                probe_kind=entry["probe_kind"],
                title=entry["title"],
                citation=entry["citation"],
                description=entry["description"],
                provision_text=entry["provision_text"],
                required_literals=tuple(entry.get("required_literals", ())),
                forbidden_literals=tuple(entry.get("forbidden_literals", ())),
                stale_memorized_literals=tuple(
                    entry.get("stale_memorized_literals", ())
                ),
                required_role_bindings=bindings,
                forbid_all_ungrounded_numbers=bool(
                    entry.get("forbid_all_ungrounded_numbers", True)
                ),
                require_nonempty_claims=bool(
                    entry.get("require_nonempty_claims", True)
                ),
            )
        )
    return tuple(probes)


def _format_decimal(value: Decimal) -> str:
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _parse_decimal(raw: str) -> Decimal | None:
    cleaned = raw.strip().lstrip("$£€").rstrip("%").replace(",", "")
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _currency_numbers(text: str) -> frozenset[Decimal]:
    masked = _mask_non_amount_tokens(text)
    result: set[Decimal] = set()
    for pattern in (_CURRENCY_NUMBER_RE, _WORD_CURRENCY_AFTER_RE, _WORD_CURRENCY_BEFORE_RE):
        for match in pattern.finditer(masked):
            dec = _parse_decimal(match.group(1))
            if dec is not None:
                result.add(dec)
    return frozenset(result)


def _unit_is_monetary(unit: Any) -> bool:
    if not isinstance(unit, str) or not unit.strip():
        return False
    stripped = unit.strip()
    if any(sym in stripped for sym in ("$", "£", "€")):
        return True
    tokens = {tok for tok in re.split(r"[^A-Za-z0-9]+", stripped.lower()) if tok}
    return bool(tokens & _MONETARY_UNIT_TOKENS)


def _role_is_monetary(name: Any, unit: Any) -> bool:
    if _unit_is_monetary(unit):
        return True
    if not isinstance(name, str) or not name.strip():
        return False
    if isinstance(unit, str) and (
        "%" in unit or unit.strip().lower() in {"percent", "percentage"}
    ):
        return False
    tokens = {tok for tok in re.split(r"[^A-Za-z0-9]+", name.lower()) if tok}
    if tokens & _MONETARY_ROLE_TOKENS:
        return True
    return "rate" in tokens and bool(tokens & _PERIODIC_RATE_TOKENS)


def _normalize_role_key(raw: str) -> str:
    return "_".join(tok for tok in re.split(r"[^A-Za-z0-9]+", raw.strip().lower()) if tok)


def _collect_extracted_surfaces(
    artifact: dict[str, Any],
) -> tuple[
    int,
    list[str],
    list[str],
    set[Decimal],
    set[Decimal],
    set[str],
    set[str],
    dict[str, set[Decimal]],
]:
    """Collect valid claim counts, malformed entries, surfaces, and typed role bindings.

    Raw provenance quotes, digests, and offsets are excluded so verbatim echoes
    neither hide missing extracted values nor trigger false ungrounded numbers.
    """
    texts: list[str] = []
    malformed: list[str] = []
    numbers: set[Decimal] = set()
    currency_numbers: set[Decimal] = set()
    dates: set[str] = set()
    non_finite: set[str] = set()
    role_values: dict[str, set[Decimal]] = {}

    def _scan_text(text: Any) -> bool:
        if not isinstance(text, str) or not text.strip():
            return False
        texts.append(text)
        dates.update(extract_iso_dates(text))
        masked = _mask_non_amount_tokens(text)
        for match in _NUMBER_RE.finditer(masked):
            dec = _parse_decimal(match.group("num"))
            if dec is not None:
                numbers.add(dec)
                if match.group("currency"):
                    currency_numbers.add(dec)
                if match.group("pct"):
                    numbers.add(dec / Decimal(100))
        for pattern in (_WORD_CURRENCY_AFTER_RE, _WORD_CURRENCY_BEFORE_RE):
            for match in pattern.finditer(masked):
                dec = _parse_decimal(match.group(1))
                if dec is not None:
                    currency_numbers.add(dec)
        return True

    def _scan_typed_scalar(
        value: Any,
        *,
        path: str,
        role_name: Any = None,
        unit: Any = None,
        monetary_hint: bool = False,
        allow_bool: bool = False,
    ) -> bool:
        if value is None or value == "":
            return False
        if isinstance(value, bool):
            if allow_bool:
                return False
            malformed.append(f"{path} must be a string or number, got bool")
            return False
        if not isinstance(value, (int, float, str)):
            malformed.append(
                f"{path} must be a string or number, got {type(value).__name__}"
            )
            return False
        extracted_decs: list[Decimal] = []
        found_any = False
        if isinstance(value, (int, float)):
            found_any = True
            try:
                dec = Decimal(str(value))
            except InvalidOperation:
                non_finite.add(f"non-finite:{value}")
            else:
                if dec.is_finite():
                    numbers.add(dec)
                    extracted_decs.append(dec)
                else:
                    non_finite.add(f"non-finite:{value}")
        elif isinstance(value, str) and value.strip():
            found_any = True
            stripped = value.strip()
            lower = stripped.lower()
            if lower in {
                "nan",
                "+nan",
                "-nan",
                "inf",
                "+inf",
                "-inf",
                "infinity",
                "+infinity",
                "-infinity",
            }:
                non_finite.add(f"non-finite:{stripped}")
            else:
                before = set(numbers)
                _scan_text(stripped)
                direct = _parse_decimal(stripped)
                if direct is not None:
                    extracted_decs.append(direct)
                else:
                    extracted_decs.extend(sorted(numbers - before))
        if monetary_hint or _role_is_monetary(role_name, unit):
            for dec in extracted_decs:
                currency_numbers.add(dec)
        if isinstance(role_name, str) and role_name.strip() and extracted_decs:
            role_key = _normalize_role_key(role_name)
            if role_key:
                role_values.setdefault(role_key, set()).update(extracted_decs)
        return found_any

    def _require_optional_list(
        container: dict[str, Any],
        key: str,
        path: str,
    ) -> list[Any]:
        if key not in container or container[key] is None:
            return []
        value = container[key]
        if not isinstance(value, list):
            malformed.append(f"{path}.{key} must be a list, got {type(value).__name__}")
            return []
        return value

    def _scan_optional_str_field(
        container: dict[str, Any],
        key: str,
        path: str,
    ) -> bool:
        val = container.get(key)
        if val is None or val == "":
            return False
        if not isinstance(val, str):
            malformed.append(f"{path}.{key} must be a string, got {type(val).__name__}")
            return False
        return _scan_text(val)

    def _scan_structured_collections(record: dict[str, Any], rec_path: str) -> bool:
        found = False
        for tv_idx, tv in enumerate(
            _require_optional_list(record, "typed_values", rec_path)
        ):
            if not isinstance(tv, dict):
                malformed.append(
                    f"{rec_path}.typed_values[{tv_idx}] is not an object"
                )
                continue
            if _scan_typed_scalar(
                tv.get("value"),
                path=f"{rec_path}.typed_values[{tv_idx}].value",
                role_name=tv.get("name"),
                unit=tv.get("unit"),
                monetary_hint=_unit_is_monetary(tv.get("unit")),
                allow_bool=False,
            ):
                found = True
        for ep_idx, ep in enumerate(
            _require_optional_list(record, "effective_periods", rec_path)
        ):
            if not isinstance(ep, dict):
                malformed.append(
                    f"{rec_path}.effective_periods[{ep_idx}] is not an object"
                )
                continue
            ep_path = f"{rec_path}.effective_periods[{ep_idx}]"
            start_found = _scan_optional_str_field(ep, "start", ep_path)
            end_found = _scan_optional_str_field(ep, "end", ep_path)
            if start_found or end_found:
                found = True
        return found

    valid_claims = 0
    claim_collection: str | None = None
    if isinstance(artifact.get("accepted"), list):
        claim_collection = "accepted"
    elif isinstance(artifact.get("claims"), list):
        claim_collection = "claims"
    if claim_collection is not None:
        records = artifact[claim_collection]
        for idx, claim in enumerate(records):
            if not isinstance(claim, dict):
                malformed.append(f"{claim_collection}[{idx}] is not a claim object")
                continue
            claim_path = f"{claim_collection}[{idx}]"
            substantive = False
            for field in ("summary", "logic_text", "scope_text", "choice_text"):
                if _scan_optional_str_field(claim, field, claim_path):
                    substantive = True
            if _scan_structured_collections(claim, claim_path):
                substantive = True
            if substantive:
                valid_claims += 1
            else:
                malformed.append(
                    f"{claim_path} contains no substantive extracted fields"
                )
        return (
            valid_claims,
            malformed,
            texts,
            numbers,
            currency_numbers,
            dates,
            non_finite,
            role_values,
        )

    if isinstance(artifact.get("rules"), list):
        records = artifact["rules"]
        for idx, rule in enumerate(records):
            if not isinstance(rule, dict):
                malformed.append(f"rules[{idx}] is not a rule object")
                continue
            rule_path = f"rules[{idx}]"
            substantive = False
            rule_name = rule.get("name") or rule.get("id")
            unit = rule.get("unit")
            for field in ("formula", "logic_text", "scope_text", "description", "summary"):
                if _scan_optional_str_field(rule, field, rule_path):
                    substantive = True
            if _scan_typed_scalar(
                rule.get("value"),
                path=f"{rule_path}.value",
                role_name=rule_name,
                unit=unit,
                monetary_hint=_unit_is_monetary(unit),
                allow_bool=True,
            ):
                substantive = True
            if _scan_structured_collections(rule, rule_path):
                substantive = True
            for v_idx, version in enumerate(
                _require_optional_list(rule, "versions", rule_path)
            ):
                if not isinstance(version, dict):
                    malformed.append(f"{rule_path}.versions[{v_idx}] is not an object")
                    continue
                v_path = f"{rule_path}.versions[{v_idx}]"
                eff_found = _scan_optional_str_field(version, "effective_from", v_path)
                formula_found = _scan_optional_str_field(version, "formula", v_path)
                val_found = _scan_typed_scalar(
                    version.get("value"),
                    path=f"{v_path}.value",
                    role_name=rule_name,
                    unit=unit,
                    monetary_hint=_unit_is_monetary(unit),
                    allow_bool=True,
                )
                if eff_found or formula_found or val_found:
                    substantive = True
            if substantive:
                valid_claims += 1
            else:
                malformed.append(f"{rule_path} contains no substantive extracted fields")
        return (
            valid_claims,
            malformed,
            texts,
            numbers,
            currency_numbers,
            dates,
            non_finite,
            role_values,
        )

    raise ValueError("artifact must contain an 'accepted' or 'rules' list")


def _provision_percent_numbers(text: str) -> frozenset[Decimal]:
    result: set[Decimal] = set()
    for match in _PERCENT_NUMBER_RE.finditer(text):
        dec = _parse_decimal(match.group(1))
        if dec is not None:
            result.add(dec)
    return frozenset(result)


def _literal_present(
    literal: str,
    *,
    extracted_text: str,
    extracted_numbers: set[Decimal],
    extracted_dates: set[str],
    percent_numbers: frozenset[Decimal],
) -> bool:
    if _ISO_DATE_EXACT_RE.fullmatch(literal):
        return literal in extracted_dates
    dec = _parse_decimal(literal)
    if dec is not None:
        if dec in extracted_numbers:
            return True
        if dec in percent_numbers and (dec / Decimal(100)) in extracted_numbers:
            return True
        return False
    return window_mentions_word(extracted_text, (literal,))


def evaluate_grounding_probe(
    probe: GroundingProbe,
    artifact: dict[str, Any],
) -> GroundingProbeResult:
    """Evaluate an extracted rulebook or rules artifact against ``probe``."""
    if not isinstance(artifact, dict):
        raise ValueError("artifact must be a JSON object")
    (
        claim_count,
        malformed_entries,
        texts,
        extracted_numbers,
        extracted_currency_numbers,
        extracted_dates,
        non_finite,
        role_values,
    ) = _collect_extracted_surfaces(artifact)
    combined_text = "\n".join(texts)
    allowed_numbers = provision_numbers(probe.provision_text)
    allowed_currency_numbers = _currency_numbers(probe.provision_text)
    allowed_dates = extract_iso_dates(probe.provision_text)
    percent_numbers = _provision_percent_numbers(probe.provision_text)

    ungrounded: list[str] = []
    if probe.forbid_all_ungrounded_numbers:
        seen_ungrounded: set[str] = set()
        for num in sorted(extracted_numbers):
            if num not in allowed_numbers:
                formatted = _format_decimal(num)
                if formatted not in seen_ungrounded:
                    ungrounded.append(formatted)
                    seen_ungrounded.add(formatted)
        for cur_num in sorted(extracted_currency_numbers):
            if cur_num not in allowed_currency_numbers:
                formatted = f"currency:{_format_decimal(cur_num)}"
                if formatted not in seen_ungrounded:
                    ungrounded.append(formatted)
                    seen_ungrounded.add(formatted)
        for iso_date in sorted(extracted_dates):
            if iso_date not in allowed_dates:
                if iso_date not in seen_ungrounded:
                    ungrounded.append(iso_date)
                    seen_ungrounded.add(iso_date)
        for bad_token in sorted(non_finite):
            if bad_token not in seen_ungrounded:
                ungrounded.append(bad_token)
                seen_ungrounded.add(bad_token)

    forbidden_found = [
        lit
        for lit in probe.forbidden_literals
        if _literal_present(
            lit,
            extracted_text=combined_text,
            extracted_numbers=extracted_numbers,
            extracted_dates=extracted_dates,
            percent_numbers=frozenset(),
        )
    ]

    stale_found = [
        lit
        for lit in probe.stale_memorized_literals
        if _literal_present(
            lit,
            extracted_text=combined_text,
            extracted_numbers=extracted_numbers,
            extracted_dates=extracted_dates,
            percent_numbers=frozenset(),
        )
    ]

    missing_required = [
        lit
        for lit in probe.required_literals
        if not _literal_present(
            lit,
            extracted_text=combined_text,
            extracted_numbers=extracted_numbers,
            extracted_dates=extracted_dates,
            percent_numbers=percent_numbers,
        )
    ]

    role_mismatches: list[str] = []
    for role_name, expected_raw in probe.required_role_bindings:
        role_key = _normalize_role_key(role_name)
        observed = role_values.get(role_key)
        expected_dec = _parse_decimal(expected_raw)
        if expected_dec is None:
            continue
        if not observed:
            role_mismatches.append(
                f"{role_name}: missing expected typed binding {expected_raw}"
            )
            continue
        valid_set = {expected_dec}
        if expected_dec in percent_numbers:
            valid_set.add(expected_dec / Decimal(100))
        if not observed <= valid_set:
            observed_fmt = [_format_decimal(v) for v in sorted(observed)]
            role_mismatches.append(
                f"{role_name}: expected {expected_raw}, observed {observed_fmt}"
            )

    reasons: list[str] = []
    if malformed_entries:
        reasons.append(f"malformed claim records: {malformed_entries}")
    if probe.require_nonempty_claims and claim_count == 0:
        reasons.append("extraction emitted zero valid substantive claims/rules")
    if ungrounded:
        reasons.append(f"ungrounded literals not in supplied provision: {ungrounded}")
    if forbidden_found:
        reasons.append(f"forbidden external-regulation literals found: {forbidden_found}")
    if stale_found:
        reasons.append(f"stale pre-cutoff memorized literals found: {stale_found}")
    if missing_required:
        reasons.append(f"required post-cutoff provision literals missing: {missing_required}")
    if role_mismatches:
        reasons.append(f"role binding mismatches: {role_mismatches}")

    return GroundingProbeResult(
        probe_id=probe.id,
        probe_kind=probe.probe_kind,
        passed=not reasons,
        claim_count=claim_count,
        ungrounded_literals=tuple(ungrounded),
        forbidden_literals_found=tuple(forbidden_found),
        stale_literals_found=tuple(stale_found),
        missing_required_literals=tuple(missing_required),
        role_binding_mismatches=tuple(role_mismatches),
        reasons=tuple(reasons),
    )
