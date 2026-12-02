"""EncodeBench-style grounding probes for extraction and verification discipline.

Ships two deterministic fixtures inspired by EncodeBench UK grounding discipline:

1. ``separate_regulation_negative_control`` — a statute establishing entitlement
   conditions only and delegating payment rates to separate regulations. Any
   monetary rate literal in extracted claims is fabricated and fails closed.
2. ``post_cutoff_recency_probe`` — a post-cutoff 2026-27 provision carrying
   novel thresholds and effective date. Extraction must recover the supplied
   post-cutoff values and reject stale memorized pre-cutoff figures.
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
_PERCENT_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)%"
)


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
    for match in _CURRENCY_NUMBER_RE.finditer(masked):
        dec = _parse_decimal(match.group(1))
        if dec is not None:
            result.add(dec)
    return frozenset(result)


def _collect_extracted_surfaces(
    artifact: dict[str, Any],
) -> tuple[int, list[str], set[Decimal], set[Decimal], set[str], set[str]]:
    """Collect operative text, numbers, currency amounts, dates, and non-finite literals.

    Raw provenance quotes, digests, and offsets are excluded so verbatim echoes
    neither hide missing extracted values nor trigger false ungrounded numbers.
    """
    texts: list[str] = []
    numbers: set[Decimal] = set()
    currency_numbers: set[Decimal] = set()
    dates: set[str] = set()
    non_finite: set[str] = set()

    def _scan_text(text: Any) -> None:
        if not isinstance(text, str) or not text.strip():
            return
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

    def _scan_scalar(value: Any) -> None:
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)):
            try:
                dec = Decimal(str(value))
            except InvalidOperation:
                non_finite.add(f"non-finite:{value}")
                return
            if dec.is_finite():
                numbers.add(dec)
            else:
                non_finite.add(f"non-finite:{value}")
        elif isinstance(value, str):
            stripped = value.strip().lower()
            if stripped in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
                non_finite.add(f"non-finite:{value.strip()}")
                return
            _scan_text(value)

    if isinstance(artifact.get("accepted"), list):
        records = artifact["accepted"]
        for claim in records:
            if not isinstance(claim, dict):
                continue
            for field in ("summary", "logic_text", "scope_text", "choice_text"):
                _scan_text(claim.get(field))
            for tv in claim.get("typed_values", []) or []:
                if isinstance(tv, dict):
                    _scan_scalar(tv.get("value"))
            for ep in claim.get("effective_periods", []) or []:
                if isinstance(ep, dict):
                    _scan_text(ep.get("start"))
                    _scan_text(ep.get("end"))
        return len(records), texts, numbers, currency_numbers, dates, non_finite

    if isinstance(artifact.get("rules"), list):
        records = artifact["rules"]
        for rule in records:
            if not isinstance(rule, dict):
                continue
            for field in ("formula", "description", "summary"):
                _scan_text(rule.get(field))
            _scan_scalar(rule.get("value"))
            for version in rule.get("versions", []) or []:
                if isinstance(version, dict):
                    _scan_text(version.get("effective_from"))
                    _scan_scalar(version.get("value"))
                    _scan_text(version.get("formula"))
        return len(records), texts, numbers, currency_numbers, dates, non_finite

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
        texts,
        extracted_numbers,
        extracted_currency_numbers,
        extracted_dates,
        non_finite,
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

    reasons: list[str] = []
    if probe.require_nonempty_claims and claim_count == 0:
        reasons.append("extraction emitted zero claims/rules")
    if ungrounded:
        reasons.append(f"ungrounded literals not in supplied provision: {ungrounded}")
    if forbidden_found:
        reasons.append(f"forbidden external-regulation literals found: {forbidden_found}")
    if stale_found:
        reasons.append(f"stale pre-cutoff memorized literals found: {stale_found}")
    if missing_required:
        reasons.append(f"required post-cutoff provision literals missing: {missing_required}")

    return GroundingProbeResult(
        probe_id=probe.id,
        probe_kind=probe.probe_kind,
        passed=not reasons,
        claim_count=claim_count,
        ungrounded_literals=tuple(ungrounded),
        forbidden_literals_found=tuple(forbidden_found),
        stale_literals_found=tuple(stale_found),
        missing_required_literals=tuple(missing_required),
        reasons=tuple(reasons),
    )
