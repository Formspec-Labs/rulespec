"""Paired AUC, localization matching, and comparability-enforced verifier board.

Folds per-runner verifier results on a shared mutation benchmark suite into a
leaderboard with fail-closed comparability guarantees:

- Refuses runs whose ``suite.sha256`` or ordered ``case_identities`` differ, or
  whose recorded suite digest disagrees with its own metadata/case identities.
- Refuses duplicate runner names and duplicate runner identity digests under
  different names.
- Refuses incomplete runs (missing cases or error/refusal rows) unless
  ``allow_partial=True`` is explicitly passed.
- Never turns an error or refusal row into a pass or a numeric score; counts
  errors and refusals separately and excludes them from AUC and pairs.
- Ranks judges subject to a native false-alarm ceiling (default 10%): judges
  exceeding the ceiling are marked ``over_ceiling``; judges lacking controls or
  any suite kind AUC are marked ``unrankable``.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
import math
import re
from statistics import mean
from typing import Any

from .judge import JudgeCall, model_family
from .mutator import (
    GENERIC_LOCATOR_FIELDS,
    Locator,
    canonical_json_sha256,
    compute_suite_sha256,
    text_sha256,
)

VERIFIER_BOARD_SCHEMA = "rulespec-verifier-board/1"
VERIFIER_RUN_SCHEMA = "rulespec-verifier-run/1"
DEFAULT_FALSE_ALARM_CEILING = 0.10

_FINDING_TEXT_KEYS: tuple[str, ...] = (
    "claim_id",
    "rule",
    "rule_id",
    "target_id",
    "path",
    "field",
    "field_path",
    "clause",
    "message",
    "rationale",
    "detail",
    "summary",
    "token",
    "evidence",
)


class VerifierBoardError(ValueError):
    """Raised when verifier board inputs are malformed, incomplete, or not comparable."""


def _validate_unit_score(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VerifierBoardError(f"{label} must be a finite number in [0, 1], got {value!r}")
    try:
        numeric = float(value)
    except OverflowError:
        raise VerifierBoardError(f"{label} overflows finite float range") from None
    if not math.isfinite(numeric) or not (0.0 <= numeric <= 1.0):
        raise VerifierBoardError(f"{label} must lie in [0, 1], got {value!r}")
    return numeric


def auc(
    defective_scores: Sequence[float],
    control_scores: Sequence[float],
) -> float | None:
    """Compute pooled Mann-Whitney AUC (ties count 0.5). Returns ``None`` if empty."""
    if not defective_scores or not control_scores:
        return None
    defs = [_validate_unit_score(s, "defective score") for s in defective_scores]
    ctrls = [_validate_unit_score(s, "control score") for s in control_scores]
    wins = 0.0
    for d in defs:
        for c in ctrls:
            if d > c:
                wins += 1.0
            elif d == c:
                wins += 0.5
    return round(wins / (len(defs) * len(ctrls)), 6)


def paired_metrics(
    pairs: Sequence[tuple[float, float]],
) -> dict[str, Any]:
    """Compute paired rise rate (defective > control) and mean paired delta."""
    if not pairs:
        return {
            "pair_count": 0,
            "paired_rise_rate": None,
            "mean_paired_delta": None,
        }
    rises = 0
    deltas: list[float] = []
    for control_score, defective_score in pairs:
        c = _validate_unit_score(control_score, "control score")
        d = _validate_unit_score(defective_score, "defective score")
        if d > c:
            rises += 1
        deltas.append(d - c)
    return {
        "pair_count": len(pairs),
        "paired_rise_rate": round(rises / len(pairs), 6),
        "mean_paired_delta": round(mean(deltas), 6),
    }


def detection_at_false_alarm_ceiling(
    defective_scores: Sequence[float],
    control_scores: Sequence[float],
    *,
    ceiling: float = DEFAULT_FALSE_ALARM_CEILING,
) -> float | None:
    """Share of defective scores strictly above the control threshold admitting <= ceiling.

    Uses float-safe ``math.floor(ceiling * n + 1e-9)`` so exact rational
    budgets like ``0.10 * 30`` never underflow to 2 due to IEEE-754 rounding.
    """
    if isinstance(ceiling, bool) or not isinstance(ceiling, (int, float)):
        raise VerifierBoardError("false_alarm_ceiling must be a finite number in [0, 1]")
    ceil_val = float(ceiling)
    if not math.isfinite(ceil_val) or not (0.0 <= ceil_val <= 1.0):
        raise VerifierBoardError("false_alarm_ceiling must lie in [0, 1]")
    if not defective_scores or not control_scores:
        return None
    defs = [_validate_unit_score(s, "defective score") for s in defective_scores]
    ctrls = [_validate_unit_score(s, "control score") for s in control_scores]

    allowed = math.floor(ceil_val * len(ctrls) + 1e-9)
    if allowed >= len(ctrls):
        return 1.0
    threshold = sorted(ctrls, reverse=True)[allowed]
    detected = sum(1 for d in defs if d > threshold)
    return round(detected / len(defs), 6)


def _whole_token_match(text: str, token: str) -> bool:
    escaped = re.escape(token.strip())
    if not escaped:
        return False
    pattern = re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
    return pattern.search(text) is not None


def _whole_number_match(text: str, raw_number: Any) -> bool:
    cleaned = str(raw_number).strip().lstrip("$£€").rstrip("%").replace(",", "")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return False
    if not dec.is_finite():
        return False
    forms = {cleaned}
    if dec == dec.to_integral_value():
        int_val = int(dec)
        forms.add(str(int_val))
        forms.add(f"{int_val:,}")
    else:
        norm = format(dec.normalize(), "f")
        forms.add(norm)
        if "." in norm:
            int_part, frac_part = norm.split(".", 1)
            if int_part.isdigit():
                forms.add(f"{int(int_part):,}.{frac_part}")
    for form in forms:
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_.]){re.escape(form)}(?![A-Za-z0-9_]|\.\d)"
        )
        if pattern.search(text):
            return True
    return False


def _finding_corpus(findings: Sequence[Any]) -> str:
    chunks: list[str] = []
    for finding in findings:
        if isinstance(finding, str):
            chunks.append(finding)
        elif isinstance(finding, dict):
            for key in _FINDING_TEXT_KEYS:
                val = finding.get(key)
                if isinstance(val, str) and val.strip():
                    chunks.append(val)
                elif isinstance(val, (int, float)) and not isinstance(val, bool):
                    chunks.append(str(val))
    return "\n".join(chunks)


def _is_generic_locator(loc: dict[str, Any]) -> bool:
    if loc.get("is_generic_field") is True:
        return True
    field_path = str(loc.get("field_path") or "")
    leaf_name = field_path.rsplit(".", 1)[-1] if "." in field_path else field_path
    return leaf_name in GENERIC_LOCATOR_FIELDS


def localize(
    locator: Locator | dict[str, Any],
    findings: Sequence[Any],
) -> bool:
    """Return True iff ``findings`` localize the planted defect at ``locator``.

    Uses whole-identifier and whole-number boundaries. Generic fields
    (``.actor``, ``.entity``, ``.period``, ``.modality``) localize strictly by
    claim or rule identity so boilerplate prose mentioning a generic word never
    earns false localization credit.
    """
    if not findings:
        return False
    corpus = _finding_corpus(findings)
    if not corpus.strip():
        return False

    loc = asdict(locator) if isinstance(locator, Locator) else locator
    collection = str(loc.get("collection") or "")
    index = loc.get("index")
    target_id = str(loc.get("target_id") or "")

    # 1. Claim or rule identity match (valid for all kinds, including generic fields).
    identity_tokens: list[str] = []
    if target_id:
        identity_tokens.append(target_id)
    if isinstance(index, int) and not isinstance(index, bool):
        if collection:
            identity_tokens.append(f"{collection}[{index}]")
        if collection in {"accepted", "claims"}:
            identity_tokens.append(f"C{index:04d}")
    for token in identity_tokens:
        if _whole_token_match(corpus, token):
            return True

    # Generic fields localize by claim/rule identity only.
    if _is_generic_locator(loc):
        return False

    # 2. Specific edited-token match (amounts, dates, dropped conjuncts).
    kind = str(loc.get("kind") or "")
    original = loc.get("original")
    mutated = loc.get("mutated")

    if kind == "amount_threshold_edited":
        return _whole_number_match(corpus, original) or _whole_number_match(
            corpus, mutated
        )
    if kind == "date_or_period_shifted":
        for val in (original, mutated):
            if isinstance(val, str) and val.strip() and _whole_token_match(corpus, val):
                return True
        return False
    if kind == "conjunct_dropped":
        if isinstance(original, str) and original.strip():
            if _whole_token_match(corpus, original):
                return True
        return False
    return False


def build_runner_identity_sha256(identity: dict[str, Any]) -> str:
    """Compute a deterministic digest of score-affecting runner configuration."""
    if not isinstance(identity, dict) or not identity:
        raise VerifierBoardError("runner_identity must be a nonempty JSON object")
    return canonical_json_sha256(identity)


def judge_call_to_run_row(
    case: dict[str, Any],
    call: JudgeCall,
    *,
    kind_scores: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Convert a ``JudgeCall`` and suite case into a ``build_verifier_run`` row.

    Any failed ``JudgeCall`` — including both primary and escalation safety
    refusals — becomes a fail-closed ``verdict="error"`` row carrying
    ``error_type`` and no numeric score so refusals are always counted and
    never silently treated as passes.
    """
    if not isinstance(case, dict):
        raise VerifierBoardError("case must be a JSON object")
    case_id = case.get("case_id")
    provision_sha = case.get("provision_sha256")
    artifact_sha = case.get("artifact_sha256")
    if (
        not isinstance(case_id, str)
        or not case_id
        or not isinstance(provision_sha, str)
        or len(provision_sha) != 64
        or not isinstance(artifact_sha, str)
        or len(artifact_sha) != 64
    ):
        raise VerifierBoardError("case is missing valid case_id or content digests")

    if not call.artifact_sha256 or call.artifact_sha256 != artifact_sha:
        raise VerifierBoardError(
            f"judge call artifact_sha256 {call.artifact_sha256!r} is missing or disagrees with case {case_id!r} ({artifact_sha!r})"
        )
    if call.ok and not call.provision_window:
        raise VerifierBoardError(
            f"judge call for {case_id!r} is missing provision_window binding"
        )
    if call.provision_window and text_sha256(call.provision_window) != provision_sha:
        raise VerifierBoardError(
            f"judge call provision_window digest disagrees with case {case_id!r}"
        )

    if not call.ok or call.payload is None:
        return {
            "case_id": case_id,
            "provision_sha256": provision_sha,
            "artifact_sha256": artifact_sha,
            "verdict": "error",
            "error_type": call.error.type if call.error is not None else "unknown",
            "error_message": (
                call.error.message if call.error is not None else "judge call failed"
            ),
            "model": call.model,
            "escalated": bool(call.escalated),
        }

    payload = call.payload
    verdict = payload.get("verdict")
    if verdict not in {"pass", "flag"}:
        raise VerifierBoardError(
            f"judge call for {case_id!r} produced invalid verdict {verdict!r}"
        )
    findings = payload.get("findings") or []
    if not isinstance(findings, list):
        raise VerifierBoardError(
            f"judge call for {case_id!r} findings must be a list"
        )

    if "verdict_score" in payload and payload["verdict_score"] is not None:
        verdict_score = _validate_unit_score(
            payload["verdict_score"], f"judge call {case_id!r} verdict_score"
        )
    elif "confidence" in payload and payload["confidence"] is not None:
        conf = _validate_unit_score(
            payload["confidence"], f"judge call {case_id!r} confidence"
        )
        verdict_score = (
            round(0.5 + 0.5 * conf, 6)
            if verdict == "flag"
            else round(0.5 * (1.0 - conf), 6)
        )
    else:
        raise VerifierBoardError(
            f"judge call for {case_id!r} must include verdict_score or confidence"
        )

    row: dict[str, Any] = {
        "case_id": case_id,
        "provision_sha256": provision_sha,
        "artifact_sha256": artifact_sha,
        "verdict": verdict,
        "verdict_score": verdict_score,
        "findings": list(findings),
        "coerced_verdict": bool(call.coerced_verdict),
        "model": call.model,
        "escalated": bool(call.escalated),
    }
    resolved_kind_scores = (
        kind_scores
        if kind_scores is not None
        else payload.get("kind_scores")
        if isinstance(payload.get("kind_scores"), dict)
        else None
    )
    if resolved_kind_scores is not None:
        row["kind_scores"] = {
            str(k): _validate_unit_score(v, f"judge call {case_id!r} kind_scores[{k!r}]")
            for k, v in resolved_kind_scores.items()
        }
    return row


def build_verifier_run(
    *,
    runner_name: str,
    runner_identity: dict[str, Any],
    suite: dict[str, Any],
    rows: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble a self-bound verifier run payload ready for ``fold_verifier_board``."""
    if not isinstance(runner_name, str) or not runner_name.strip():
        raise VerifierBoardError("runner_name must be a nonempty string")
    suite_meta = {
        "schema_version": suite["schema_version"],
        "name": suite["name"],
        "mutator_version": suite["mutator_version"],
        "seed": suite["seed"],
        "provision_chars": suite["provision_chars"],
        "controls_verified": suite["controls_verified"],
        "defect_kinds": list(suite["defect_kinds"]),
        "case_identities": list(suite["case_identities"]),
        "sha256": suite["sha256"],
    }
    return {
        "schema_version": VERIFIER_RUN_SCHEMA,
        "runner_name": runner_name.strip(),
        "runner_identity": dict(runner_identity),
        "runner_identity_sha256": build_runner_identity_sha256(runner_identity),
        "suite": suite_meta,
        "rows": list(rows),
    }


def _validate_suite_locator(
    loc: Any,
    *,
    role: str,
    defect_kind: str,
    label: str,
    pos: int,
) -> None:
    if role == "control":
        if loc is not None:
            raise VerifierBoardError(
                f"{label} control case_identities[{pos}] must have locator=None"
            )
        return
    if not isinstance(loc, dict):
        raise VerifierBoardError(
            f"{label} defective case_identities[{pos}] is missing a verified locator object"
        )
    index = loc.get("index")
    if (
        not isinstance(loc.get("collection"), str)
        or not loc["collection"]
        or isinstance(index, bool)
        or not isinstance(index, int)
        or index < 0
        or not isinstance(loc.get("target_id"), str)
        or not loc["target_id"]
        or not isinstance(loc.get("field_path"), str)
        or not loc["field_path"]
        or loc.get("kind") != defect_kind
        or "original" not in loc
        or "mutated" not in loc
        or not isinstance(loc.get("is_generic_field"), bool)
    ):
        raise VerifierBoardError(
            f"{label} defective case_identities[{pos}] has malformed locator"
        )


def _verify_suite_block(suite_block: Any, label: str) -> dict[str, Any]:
    if not isinstance(suite_block, dict):
        raise VerifierBoardError(f"{label} is missing a suite object")
    recorded_sha = suite_block.get("sha256")
    case_identities = suite_block.get("case_identities")
    if not isinstance(recorded_sha, str) or len(recorded_sha) != 64:
        raise VerifierBoardError(f"{label} has missing or malformed suite sha256")
    if not isinstance(case_identities, list) or not case_identities:
        raise VerifierBoardError(f"{label} has empty or missing case_identities")
    pair_roles: set[tuple[str, str]] = set()
    pair_kinds: dict[str, str] = {}
    for pos, ci in enumerate(case_identities):
        if (
            not isinstance(ci, dict)
            or not isinstance(ci.get("case_id"), str)
            or not ci["case_id"]
            or not isinstance(ci.get("pair_id"), str)
            or not ci["pair_id"]
            or ci.get("role") not in {"control", "defective"}
            or not isinstance(ci.get("defect_kind"), str)
            or not ci["defect_kind"]
            or not isinstance(ci.get("provision_sha256"), str)
            or len(ci["provision_sha256"]) != 64
            or not isinstance(ci.get("artifact_sha256"), str)
            or len(ci["artifact_sha256"]) != 64
        ):
            raise VerifierBoardError(
                f"{label} has malformed case_identities[{pos}]"
            )
        _validate_suite_locator(
            ci.get("locator"),
            role=ci["role"],
            defect_kind=ci["defect_kind"],
            label=label,
            pos=pos,
        )
        pair_key = (ci["pair_id"], ci["role"])
        if pair_key in pair_roles:
            raise VerifierBoardError(
                f"{label} has duplicate (pair_id, role)={pair_key!r}"
            )
        pair_roles.add(pair_key)
        prev_kind = pair_kinds.setdefault(ci["pair_id"], ci["defect_kind"])
        if prev_kind != ci["defect_kind"]:
            raise VerifierBoardError(
                f"{label} pair {ci['pair_id']!r} mixes defect kinds {prev_kind!r} and {ci['defect_kind']!r}"
            )
    expected_sha = compute_suite_sha256(suite_block)
    if recorded_sha != expected_sha:
        raise VerifierBoardError(
            f"{label} suite sha256 mismatch (recorded={recorded_sha}, computed={expected_sha})"
        )
    return suite_block


def _optional_rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 6)


def fold_verifier_board(
    runs: Sequence[dict[str, Any]],
    *,
    suite: dict[str, Any] | None = None,
    false_alarm_ceiling: float = DEFAULT_FALSE_ALARM_CEILING,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Fold one or more comparable verifier runs into a ranked leaderboard.

    When ``suite`` is supplied, all runs and locators are verified against that
    trusted reference suite and its digest. When ``suite`` is omitted
    (runs-only folding), all runs are verified for mutual consistency against
    ``runs[0]["suite"]``; across trust boundaries, pass the independently
    trusted ``suite`` or verify ``board["suite_sha256"]``.
    """
    if not runs:
        raise VerifierBoardError("at least one verifier run is required")
    if isinstance(false_alarm_ceiling, bool) or not isinstance(
        false_alarm_ceiling, (int, float)
    ):
        raise VerifierBoardError("false_alarm_ceiling must be a number in [0, 1]")
    ceil_val = float(false_alarm_ceiling)
    if not math.isfinite(ceil_val) or not (0.0 <= ceil_val <= 1.0):
        raise VerifierBoardError("false_alarm_ceiling must lie in [0, 1]")

    reference_suite = (
        _verify_suite_block(suite, "reference suite")
        if suite is not None
        else _verify_suite_block(runs[0].get("suite"), "runs[0]")
    )
    reference_sha = reference_suite["sha256"]
    reference_identities = reference_suite["case_identities"]
    controls_verified = bool(reference_suite.get("controls_verified", True))
    suite_kinds = tuple(reference_suite.get("defect_kinds") or ())
    if not suite_kinds:
        suite_kinds = tuple(
            dict.fromkeys(ci["defect_kind"] for ci in reference_identities)
        )

    case_by_id: dict[str, dict[str, Any]] = {}
    for ci in reference_identities:
        cid = ci.get("case_id")
        if not isinstance(cid, str) or not cid or cid in case_by_id:
            raise VerifierBoardError(f"malformed or duplicate case_id in suite: {cid!r}")
        case_by_id[cid] = ci

    if suite is not None and isinstance(suite.get("cases"), list):
        for case_obj in suite["cases"]:
            if not isinstance(case_obj, dict):
                raise VerifierBoardError("reference suite cases entry must be a JSON object")
            cid = case_obj.get("case_id")
            if cid not in case_by_id:
                raise VerifierBoardError(
                    f"reference suite cases contains unknown case_id {cid!r}"
                )
            if case_obj.get("locator") != case_by_id[cid]["locator"]:
                raise VerifierBoardError(
                    f"reference suite cases[{cid!r}] locator disagrees with verified case_identities"
                )

    seen_runner_names: set[str] = set()
    seen_identity_digests: dict[str, str] = {}
    runner_entries: list[dict[str, Any]] = []
    incomplete_runners: list[str] = []

    for run_idx, run in enumerate(runs):
        if not isinstance(run, dict):
            raise VerifierBoardError(f"runs[{run_idx}] must be a JSON object")
        if run.get("schema_version") != VERIFIER_RUN_SCHEMA:
            raise VerifierBoardError(
                f"runs[{run_idx}] schema_version {run.get('schema_version')!r} != {VERIFIER_RUN_SCHEMA!r}"
            )
        runner_name = run.get("runner_name")
        if not isinstance(runner_name, str) or not runner_name.strip():
            raise VerifierBoardError(f"runs[{run_idx}] missing runner_name")
        runner_name = runner_name.strip()
        if runner_name in seen_runner_names:
            raise VerifierBoardError(f"duplicate runner_name across board inputs: {runner_name!r}")
        seen_runner_names.add(runner_name)

        runner_identity = run.get("runner_identity")
        computed_id_sha = build_runner_identity_sha256(runner_identity)
        recorded_id_sha = run.get("runner_identity_sha256")
        if recorded_id_sha is not None and recorded_id_sha != computed_id_sha:
            raise VerifierBoardError(
                f"runner {runner_name!r} runner_identity_sha256 does not match runner_identity"
            )
        if computed_id_sha in seen_identity_digests:
            other = seen_identity_digests[computed_id_sha]
            raise VerifierBoardError(
                f"duplicate runner identity digest for {runner_name!r} and {other!r}"
            )
        seen_identity_digests[computed_id_sha] = runner_name

        run_suite = _verify_suite_block(run.get("suite"), f"runner {runner_name!r}")
        if run_suite["sha256"] != reference_sha:
            raise VerifierBoardError(
                f"runner {runner_name!r} suite sha256 {run_suite['sha256']} != {reference_sha}"
            )
        if run_suite["case_identities"] != reference_identities:
            raise VerifierBoardError(
                f"runner {runner_name!r} case_identities differ from reference suite"
            )

        rows = run.get("rows")
        if not isinstance(rows, list):
            raise VerifierBoardError(f"runner {runner_name!r} rows must be a list")

        rows_by_case: dict[str, dict[str, Any]] = {}
        for row_idx, row in enumerate(rows):
            if not isinstance(row, dict):
                raise VerifierBoardError(f"runner {runner_name!r} rows[{row_idx}] must be an object")
            cid = row.get("case_id")
            if cid not in case_by_id:
                raise VerifierBoardError(f"runner {runner_name!r} references unknown case_id {cid!r}")
            if cid in rows_by_case:
                raise VerifierBoardError(f"runner {runner_name!r} has duplicate row for {cid!r}")
            expected_ci = case_by_id[cid]
            if row.get("provision_sha256") != expected_ci["provision_sha256"]:
                raise VerifierBoardError(
                    f"runner {runner_name!r} row {cid!r} provision_sha256 missing or mismatch"
                )
            if row.get("artifact_sha256") != expected_ci["artifact_sha256"]:
                raise VerifierBoardError(
                    f"runner {runner_name!r} row {cid!r} artifact_sha256 missing or mismatch"
                )
            rows_by_case[cid] = row

        missing_cases = [cid for cid in case_by_id if cid not in rows_by_case]
        runner_model = str(runner_identity.get("model") or "")
        runner_family = model_family(runner_model)

        errors = 0
        refusals = 0
        coerced_verdicts = 0
        same_family_count = 0

        control_verdict_scores: list[float] = []
        defective_verdict_scores: list[float] = []
        control_flags = 0
        defective_flags = 0

        localized_hits = 0
        localized_total = 0

        per_kind_def_scores: dict[str, list[float]] = {k: [] for k in suite_kinds}
        per_kind_ctrl_scores: dict[str, list[float]] = {k: [] for k in suite_kinds}
        per_kind_verdict_def: dict[str, list[float]] = {k: [] for k in suite_kinds}
        per_kind_verdict_ctrl: dict[str, list[float]] = {k: [] for k in suite_kinds}
        per_kind_pairs: dict[str, dict[str, dict[str, float]]] = {
            k: {} for k in suite_kinds
        }
        per_kind_errors: dict[str, int] = {k: 0 for k in suite_kinds}
        per_kind_refusals: dict[str, int] = {k: 0 for k in suite_kinds}
        per_kind_loc_hits: dict[str, int] = {k: 0 for k in suite_kinds}
        per_kind_loc_total: dict[str, int] = {k: 0 for k in suite_kinds}

        for cid, ci in case_by_id.items():
            row = rows_by_case.get(cid)
            if row is None:
                continue
            kind = ci["defect_kind"]
            role = ci["role"]
            pair_id = ci["pair_id"]
            gen_model = ci.get("generator_model")
            if gen_model:
                gen_family = model_family(gen_model)
                if gen_family != "unknown" and runner_family != "unknown" and gen_family == runner_family:
                    same_family_count += 1

            verdict = row.get("verdict")
            if verdict not in {"pass", "flag", "error"}:
                raise VerifierBoardError(
                    f"runner {runner_name!r} row {cid!r} has invalid verdict {verdict!r}"
                )
            if verdict == "error":
                errors += 1
                per_kind_errors[kind] += 1
                if row.get("error_type") == "refusal":
                    refusals += 1
                    per_kind_refusals[kind] += 1
                continue

            findings = row.get("findings") or []
            if not isinstance(findings, list):
                raise VerifierBoardError(
                    f"runner {runner_name!r} row {cid!r} findings must be a list"
                )
            if verdict == "pass" and findings:
                verdict = "flag"
                coerced_verdicts += 1
            elif row.get("coerced_verdict") is True:
                coerced_verdicts += 1

            verdict_score = _validate_unit_score(
                row.get("verdict_score"),
                f"runner {runner_name!r} row {cid!r} verdict_score",
            )
            kind_scores = row.get("kind_scores")
            if isinstance(kind_scores, dict) and kind in kind_scores:
                kind_score = _validate_unit_score(
                    kind_scores[kind],
                    f"runner {runner_name!r} row {cid!r} kind_scores[{kind!r}]",
                )
            else:
                kind_score = verdict_score

            if role == "control":
                control_verdict_scores.append(verdict_score)
                per_kind_ctrl_scores[kind].append(kind_score)
                per_kind_verdict_ctrl[kind].append(verdict_score)
                if verdict == "flag":
                    control_flags += 1
            else:
                defective_verdict_scores.append(verdict_score)
                per_kind_def_scores[kind].append(kind_score)
                per_kind_verdict_def[kind].append(verdict_score)
                if verdict == "flag":
                    defective_flags += 1
                # Compute localization strictly from the digest-bound suite
                # identity locator; never trust a runner-supplied row locator.
                loc = ci["locator"]
                if loc is not None:
                    localized_total += 1
                    per_kind_loc_total[kind] += 1
                    if localize(loc, findings):
                        localized_hits += 1
                        per_kind_loc_hits[kind] += 1

            per_kind_pairs[kind].setdefault(pair_id, {})[role] = kind_score

        is_incomplete = bool(missing_cases) or errors > 0
        if is_incomplete:
            incomplete_runners.append(runner_name)
            if not allow_partial:
                raise VerifierBoardError(
                    f"runner {runner_name!r} is incomplete (missing={len(missing_cases)}, "
                    f"errors={errors}, refusals={refusals}); pass allow_partial=True to fold partial runs"
                )

        per_kind_summary: dict[str, dict[str, Any]] = {}
        kind_aucs: list[float] = []
        all_complete_pairs: list[tuple[float, float]] = []

        for kind in suite_kinds:
            complete_pairs = [
                (pair["control"], pair["defective"])
                for pair in per_kind_pairs[kind].values()
                if "control" in pair and "defective" in pair
            ]
            all_complete_pairs.extend(complete_pairs)
            k_auc = auc(per_kind_def_scores[kind], per_kind_ctrl_scores[kind])
            if k_auc is not None:
                kind_aucs.append(k_auc)
            v_auc = auc(per_kind_verdict_def[kind], per_kind_verdict_ctrl[kind])
            p_stats = paired_metrics(complete_pairs)
            det_ceil = detection_at_false_alarm_ceiling(
                per_kind_def_scores[kind],
                per_kind_ctrl_scores[kind],
                ceiling=ceil_val,
            )
            per_kind_summary[kind] = {
                "kind_auc": k_auc,
                "verdict_auc": v_auc,
                "detection_at_ceiling": det_ceil,
                "pair_count": p_stats["pair_count"],
                "paired_rise_rate": p_stats["paired_rise_rate"],
                "mean_paired_delta": p_stats["mean_paired_delta"],
                "localization_rate": _optional_rate(
                    per_kind_loc_hits[kind], per_kind_loc_total[kind]
                ),
                "errors": per_kind_errors[kind],
                "refusals": per_kind_refusals[kind],
            }

        has_all_kind_aucs = len(kind_aucs) == len(suite_kinds) and len(suite_kinds) > 0
        mean_kind_auc = round(mean(kind_aucs), 6) if has_all_kind_aucs else None
        overall_verdict_auc = auc(defective_verdict_scores, control_verdict_scores)
        overall_paired = paired_metrics(all_complete_pairs)
        native_far = _optional_rate(control_flags, len(control_verdict_scores))
        native_det = _optional_rate(defective_flags, len(defective_verdict_scores))
        overall_det_ceil = detection_at_false_alarm_ceiling(
            defective_verdict_scores,
            control_verdict_scores,
            ceiling=ceil_val,
        )

        if native_far is None or mean_kind_auc is None:
            rank_status = "unrankable"
        elif controls_verified and native_far > ceil_val + 1e-12:
            rank_status = "over_ceiling"
        else:
            rank_status = "ranked"

        runner_entries.append(
            {
                "runner_name": runner_name,
                "runner_identity": dict(runner_identity),
                "runner_identity_sha256": computed_id_sha,
                "rank_status": rank_status,
                "incomplete": is_incomplete,
                "cases_expected": len(case_by_id),
                "cases_present": len(rows_by_case),
                "missing_cases": len(missing_cases),
                "errors": errors,
                "refusals": refusals,
                "coerced_verdicts": coerced_verdicts,
                "same_family_count": same_family_count,
                "mean_kind_auc": mean_kind_auc,
                "verdict_auc": overall_verdict_auc,
                "detection_at_ceiling": overall_det_ceil,
                "native_detection_rate": native_det,
                "native_false_alarm_rate": native_far,
                "pair_count": overall_paired["pair_count"],
                "paired_rise_rate": overall_paired["paired_rise_rate"],
                "mean_paired_delta": overall_paired["mean_paired_delta"],
                "localization_rate": _optional_rate(localized_hits, localized_total),
                "per_kind": per_kind_summary,
            }
        )

    tier_order = {"ranked": 0, "over_ceiling": 1, "unrankable": 2}
    runner_entries.sort(
        key=lambda entry: (
            tier_order[entry["rank_status"]],
            -(entry["mean_kind_auc"] if entry["mean_kind_auc"] is not None else -1.0),
            -(entry["verdict_auc"] if entry["verdict_auc"] is not None else -1.0),
            entry["runner_name"],
        )
    )

    return {
        "schema_version": VERIFIER_BOARD_SCHEMA,
        "suite_name": reference_suite["name"],
        "suite_sha256": reference_sha,
        "mutator_version": reference_suite["mutator_version"],
        "controls_verified": controls_verified,
        "false_alarm_ceiling": ceil_val,
        "allow_partial": bool(allow_partial),
        "incomplete_runners": incomplete_runners,
        "defect_kinds": list(suite_kinds),
        "runners": runner_entries,
    }
