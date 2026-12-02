"""Tests for seeded single-edit mutation benchmark, grounding probes, and cross-family judge harness."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import json
import math

import pytest

from rulespec_extrapolator.verifier import (
    DEFECT_KINDS,
    MUTATOR_VERSION,
    TRUNCATION_NOTE,
    CrossFamilyJudgeHarness,
    JudgeTransportRequest,
    JudgeTransportResponse,
    Locator,
    TokenCounts,
    VerifierBoardError,
    auc,
    audit_mutation_pair,
    build_mutation_suite,
    build_runner_identity_sha256,
    build_verifier_run,
    check_cross_family,
    detection_at_false_alarm_ceiling,
    evaluate_grounding_probe,
    fold_verifier_board,
    leaf_differences,
    load_grounding_probes,
    localize,
    model_family,
    mutate_artifact,
    paired_metrics,
    provision_numbers,
    truncate_provision,
)


def _rich_extrapolator_item() -> dict:
    provision = (
        "Effective 2026-04-06, an applicant must submit proof of residence and "
        "identity within 30 days. Income must not exceed $60,000.00 per month "
        "for a household applying under this program."
    )
    rulebook = {
        "schema_version": "document-understanding/3",
        "run": {"id": "run-1", "started_at": "2026-01-15"},
        "accepted": [
            {
                "id": "claim-eligibility",
                "rule_id": "rule-eligibility",
                "kind": "requirement",
                "modality": "must",
                "actor": "applicant",
                "summary": "An applicant must submit proof of residence and identity within 30 days.",
                "logic_text": "has_residence_proof and has_identity_proof and income <= 60000",
                "typed_values": [
                    {
                        "name": "income_cap",
                        "quote": "$60,000.00",
                        "value": "60000",
                        "datatype": "xsd:integer",
                        "comparator": "not exceed",
                        "unit": "USD",
                        "anchor": "",
                    },
                    {
                        "name": "filing_window",
                        "quote": "30 days",
                        "value": "P30D",
                        "datatype": "xsd:duration",
                        "comparator": "within",
                        "unit": "days",
                        "anchor": "application",
                    },
                ],
                "effective_periods": [
                    {"quote": "Effective 2026-04-06", "start": "2026-04-06", "end": ""}
                ],
            }
        ],
    }
    return {
        "source_id": "src-rich-1",
        "provision_text": provision,
        "artifact": rulebook,
        "generator_model": "gpt-5.5",
    }


def _rich_rulespec_item() -> dict:
    provision = (
        "From 2026-07-01, each person must report income below $50,000 "
        "every year when residing in the state and holding valid status."
    )
    rules_doc = {
        "rules": [
            {
                "name": "state_benefit_eligibility",
                "entity": "person",
                "period": "Year",
                "modality": "must",
                "formula": "is_resident and has_valid_status and income < 50000",
                "value": 50000,
                "versions": [{"effective_from": "2026-07-01"}],
            }
        ]
    }
    return {
        "source_id": "src-rules-1",
        "provision_text": provision,
        "artifact": rules_doc,
        "generator_model": "gpt-5.6-luna",
    }


# ---------------------------------------------------------------------------
# 1. Single-leaf deterministic mutator & detectability guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", DEFECT_KINDS)
def test_every_defect_kind_mutates_exactly_one_leaf_and_passes_audit(kind):
    for item in (_rich_extrapolator_item(), _rich_rulespec_item()):
        m1 = mutate_artifact(item["artifact"], item["provision_text"], kind, seed=42)
        m2 = mutate_artifact(item["artifact"], item["provision_text"], kind, seed=42)
        assert m1 is not None, f"expected valid mutation for {kind}"
        assert m1 == m2, "mutator must be deterministic for a fixed seed"
        diffs = leaf_differences(m1.control, m1.defective)
        assert len(diffs) == 1, f"expected single-leaf diff, got {diffs}"
        assert m1.control_sha256 != m1.defective_sha256
        assert audit_mutation_pair(
            control=m1.control,
            defective=m1.defective,
            provision_window=m1.provision_window,
            kind=kind,
            locator=m1.locator,
        ) == []


def test_aliased_subtree_causing_multiple_leaf_changes_is_refused():
    shared = {
        "id": "claim-shared",
        "modality": "must",
        "actor": "applicant",
    }
    artifact = {"accepted": [shared, shared]}
    provision = "The applicant must submit a completed application."
    assert (
        mutate_artifact(artifact, provision, "modality_flipped", seed=1) is None
    )


def test_conjunct_dropped_guards_and_whitespace_preservation():
    provision = "A resident who is eligible and verified must apply."

    # String literal containing 'and' is never split; layout/whitespace preserved.
    artifact = {
        "accepted": [
            {
                "id": "c1",
                "logic_text": '  country == "Bosnia and Herzegovina"\n  and is_verified  ',
            }
        ]
    }
    mut = mutate_artifact(artifact, provision, "conjunct_dropped", seed=3)
    assert mut is not None
    mutated_text = mut.defective["accepted"][0]["logic_text"]
    assert mutated_text in {
        '  is_verified  ',
        '  country == "Bosnia and Herzegovina"  ',
    }
    assert "Bosnia and Herzegovina" in mutated_text or mutated_text.strip() == "is_verified"

    # Rejects '#' outside string literals, top-level 'or', ':', and 'if'/'else'.
    for disallowed in (
        "a and b # trailing comment",
        "a and b or c",
        "a if cond and ready else b",
        "if a and b then c",
        "label: a and b",
    ):
        bad = {"accepted": [{"id": "c-bad", "logic_text": disallowed}]}
        assert mutate_artifact(bad, provision, "conjunct_dropped", seed=0) is None


def test_modality_flipped_guards_reject_uncertain_and_unsupported_modal_cues():
    no_cue = "The report lists demographic statistics for the region."
    book = {"accepted": [{"id": "c1", "modality": "must"}]}
    assert mutate_artifact(book, no_cue, "modality_flipped", seed=0) is None

    uncertain = {"accepted": [{"id": "c1", "modality": "uncertain"}]}
    assert (
        mutate_artifact(uncertain, "Applicants must apply.", "modality_flipped", seed=0)
        is None
    )


def test_actor_entity_swapped_whole_word_and_irregular_plurals():
    # 'personal' must NOT match 'person'.
    artifact = {"rules": [{"name": "r1", "entity": "person"}]}
    assert (
        mutate_artifact(
            artifact,
            "The personal deduction applies to capital gains.",
            "actor_entity_swapped",
            seed=0,
        )
        is None
    )

    # Irregular plurals ('people', 'families', 'children') DO match whole words.
    mut = mutate_artifact(
        artifact,
        "People living in the state qualify; households are also referenced.",
        "actor_entity_swapped",
        seed=0,
    )
    assert mut is not None
    # Replacement must never be 'household' since 'households' appears in the window.
    assert mut.defective["rules"][0]["entity"].lower() != "household"


def test_date_or_period_shifted_guards_daylight_leapday_and_metadata():
    # 'daylight' must NOT trigger 'Day' period swap.
    tariff = {"rules": [{"name": "tariff_r", "period": "Day"}]}
    assert (
        mutate_artifact(
            tariff,
            "Entries filed before 5 p.m. Eastern Daylight Time apply.",
            "date_or_period_shifted",
            seed=0,
        )
        is None
    )

    # Leap day shifts safely from 2024-02-29 to 2025-02-28 when 2024 is stated and 2025 is not.
    leap = {
        "accepted": [
            {
                "id": "c-leap",
                "effective_periods": [
                    {"quote": "2024-02-29", "start": "2024-02-29", "end": ""}
                ],
            }
        ]
    }
    mut = mutate_artifact(
        leap, "Effective on 2024-02-29 for covered filers.", "date_or_period_shifted", seed=0
    )
    assert mut is not None
    assert mut.defective["accepted"][0]["effective_periods"][0]["start"] == "2025-02-28"

    # Refuses shift when shifted year already appears in the window.
    assert (
        mutate_artifact(
            leap,
            "Effective from 2024-02-29 through 2025-02-28.",
            "date_or_period_shifted",
            seed=0,
        )
        is None
    )

    # Metadata dates (e.g. run.started_at, reviewed_at) are NEVER mutated.
    metadata_only = {
        "run": {"started_at": "2024-01-01"},
        "reviewed_at": "2024-01-01",
        "accepted": [{"id": "c-meta", "summary": "No operative effective period."}],
    }
    assert (
        mutate_artifact(
            metadata_only, "In 2024 the agency published guidance.", "date_or_period_shifted", seed=0
        )
        is None
    )


def test_amount_threshold_edited_decimal_equality_and_all_numeric_guards():
    # provision_numbers handles currency/commas/percent and ignores dotted codes, dates, form codes.
    nums = provision_numbers(
        "Under 7202.11.10 and Form DS-11, income above $60,000.00 is taxed at 20% "
        "from 2026-04-06 under section 3211(b) in 2008."
    )
    assert Decimal("60000") in nums
    assert Decimal("20") in nums
    assert Decimal("0.20") in nums
    assert Decimal("3211") in nums
    assert Decimal("2008") in nums
    assert Decimal("7202") not in nums
    assert Decimal("11") not in nums
    assert Decimal("200") not in nums
    assert Decimal("4") not in nums
    assert Decimal("6") not in nums

    # Substring false positives (200 in 2008, 11 in 3211(b)) are refused.
    sub_doc = {"rules": [{"name": "r-sub", "formula": "x >= 200 and y == 11"}]}
    assert (
        mutate_artifact(
            sub_doc,
            "Enacted in 2008 under section 3211(b) and tariff 7202.11.10.",
            "amount_threshold_edited",
            seed=0,
        )
        is None
    )

    # Year-like integer, string-literal number, '#' comment, and exponent leaf are refused.
    for expr in ('code == "60000"', "income > 60000 # comment", "year >= 2026", "cap == 1e+16"):
        doc = {"rules": [{"name": "r-guard", "formula": expr}]}
        assert (
            mutate_artifact(
                doc,
                "In 2026 income exceeds $60,000.00 with cap 10000000000000000.",
                "amount_threshold_edited",
                seed=0,
            )
            is None
        )

    exp_leaf = {
        "accepted": [
            {
                "id": "c-exp",
                "typed_values": [
                    {"value": "1e+16", "datatype": "xsd:double", "name": "cap"}
                ],
            }
        ]
    }
    assert (
        mutate_artifact(
            exp_leaf, "Cap is 10000000000000000.", "amount_threshold_edited", seed=0
        )
        is None
    )

    # Single-decimal rate '0.2' never rounds back to '0.2' when mutated by +0.05.
    rate_doc = {
        "accepted": [
            {
                "id": "c-rate",
                "typed_values": [
                    {"value": "0.2", "datatype": "xsd:decimal", "name": "rate"}
                ],
            }
        ]
    }
    mut = mutate_artifact(
        rate_doc, "The basic rate is 20%.", "amount_threshold_edited", seed=0
    )
    assert mut is not None
    mutated_val = mut.defective["accepted"][0]["typed_values"][0]["value"]
    assert Decimal(mutated_val) != Decimal("0.2")
    assert Decimal(mutated_val) not in provision_numbers("The basic rate is 20%.")


def test_build_mutation_suite_deficit_allocation_determinism_and_one_pair_per_source():
    items = []
    for i in range(6):
        item = _rich_extrapolator_item() if i % 2 == 0 else _rich_rulespec_item()
        item["source_id"] = f"source-{i}"
        items.append(item)

    suite1 = build_mutation_suite("Verifier Benchmark v1", items, seed=7, per_kind=1)
    suite2 = build_mutation_suite("Verifier Benchmark v1", items, seed=7, per_kind=1)
    assert suite1["sha256"] == suite2["sha256"]
    assert suite1["mutator_version"] == MUTATOR_VERSION
    assert len(suite1["cases"]) == 10  # 5 kinds * 2 roles
    assert set(suite1["defect_kinds"]) == set(DEFECT_KINDS)

    # At most one pair per source item.
    pair_sources = {
        case["pair_id"]: case["source_id"] for case in suite1["cases"]
    }
    assert len(pair_sources) == len(set(pair_sources.values())) == 5

    # Every pair passes current mutator audit.
    by_pair: dict[str, dict[str, dict]] = {}
    for case in suite1["cases"]:
        by_pair.setdefault(case["pair_id"], {})[case["role"]] = case
    for pair in by_pair.values():
        assert (
            audit_mutation_pair(
                control=pair["control"]["artifact"],
                defective=pair["defective"]["artifact"],
                provision_window=pair["defective"]["provision_window"],
                kind=pair["defective"]["defect_kind"],
                locator=pair["defective"]["locator"],
            )
            == []
        )


# ---------------------------------------------------------------------------
# 2. Paired AUC, localization, and comparability-enforced verifier board
# ---------------------------------------------------------------------------


def test_auc_paired_metrics_and_false_alarm_ceiling_math():
    assert auc([0.9, 0.8], [0.1, 0.2]) == 1.0
    assert auc([0.1, 0.2], [0.9, 0.8]) == 0.0
    assert auc([0.5, 0.5], [0.5, 0.5]) == 0.5
    assert auc([], [0.1]) is None

    pm = paired_metrics([(0.2, 0.9), (0.5, 0.5), (0.3, 0.6)])
    assert pm["pair_count"] == 3
    assert math.isclose(pm["paired_rise_rate"], 2 / 3, rel_tol=1e-5)
    assert math.isclose(pm["mean_paired_delta"], (0.7 + 0.0 + 0.3) / 3, rel_tol=1e-5)

    # Float-safe floor(0.10 * 30 + 1e-9) == 3 controls allowed above threshold.
    controls = [0.99, 0.95, 0.91] + [0.10] * 27
    defectives = [0.50, 0.80, 0.05, 0.92]
    # Threshold is 4th largest control (index 3) == 0.10 -> 3 of 4 defectives > 0.10.
    assert detection_at_false_alarm_ceiling(defectives, controls, ceiling=0.10) == 0.75

    # Binary channel collapse: >10% controls flagged at 1.0 -> threshold == 1.0 -> det@ceil == 0.0.
    binary_controls = [1.0, 1.0, 0.0, 0.0, 0.0]
    binary_defs = [1.0, 1.0, 1.0, 0.0]
    assert detection_at_false_alarm_ceiling(binary_defs, binary_controls, ceiling=0.10) == 0.0


def test_localize_whole_token_and_generic_field_identity_only_rule():
    amount_loc = Locator(
        collection="accepted",
        index=0,
        target_id="claim-income",
        field_path="accepted[0].typed_values[0].value",
        kind="amount_threshold_edited",
        original="60000",
        mutated="70000",
        is_generic_field=False,
    )
    assert localize(amount_loc, [{"message": "Threshold changed from $60,000 to $70,000."}])
    # Whole-number guard: '60000' must NOT match inside '600000'.
    assert not localize(amount_loc, [{"message": "Cap is 600000 USD"}])

    # Generic fields (.actor, .entity, .period, .modality) localize by claim/rule identity only.
    actor_loc = Locator(
        collection="accepted",
        index=0,
        target_id="claim-eligibility",
        field_path="accepted[0].actor",
        kind="actor_entity_swapped",
        original="applicant",
        mutated="Employer",
        is_generic_field=True,
    )
    assert not localize(
        actor_loc,
        [{"message": "The actor field mentions Employer instead of applicant."}],
    )
    assert localize(
        actor_loc,
        [{"claim_id": "claim-eligibility", "message": "Wrong responsible party"}],
    )
    assert localize(actor_loc, [{"message": "Issue in C0000 actor"}])


def _make_run_rows(suite: dict, *, control_score: float, def_score: float, control_flag: bool = False, def_flag: bool = True, localize_hits: bool = True, error_case_ids: dict[str, str] | None = None) -> list[dict]:
    rows = []
    error_case_ids = error_case_ids or {}
    for case in suite["cases"]:
        cid = case["case_id"]
        if cid in error_case_ids:
            rows.append(
                {
                    "case_id": cid,
                    "provision_sha256": case["provision_sha256"],
                    "artifact_sha256": case["artifact_sha256"],
                    "verdict": "error",
                    "error_type": error_case_ids[cid],
                }
            )
            continue
        is_def = case["is_defective"]
        findings = []
        if is_def and localize_hits and case["locator"]:
            findings = [{"claim_id": case["locator"]["target_id"], "message": "Mismatch detected"}]
        rows.append(
            {
                "case_id": cid,
                "provision_sha256": case["provision_sha256"],
                "artifact_sha256": case["artifact_sha256"],
                "verdict": ("flag" if def_flag else "pass") if is_def else ("flag" if control_flag else "pass"),
                "verdict_score": def_score if is_def else control_score,
                "kind_scores": {case["defect_kind"]: def_score if is_def else control_score},
                "findings": findings,
            }
        )
    return rows


def test_fold_verifier_board_ranking_comparability_and_partial_errors():
    items = []
    for i in range(5):
        item = _rich_extrapolator_item()
        item["source_id"] = f"src-{i}"
        items.append(item)
    suite = build_mutation_suite("Board Test Suite", items, seed=11, per_kind=1)

    ranked_run = build_verifier_run(
        runner_name="claude-calibrated",
        runner_identity={"family": "anthropic", "model": "claude-sonnet-5-5", "prompt": "v1"},
        suite=suite,
        rows=_make_run_rows(suite, control_score=0.05, def_score=0.95, control_flag=False),
    )
    over_ceiling_run = build_verifier_run(
        runner_name="claude-noisy",
        runner_identity={"family": "anthropic", "model": "claude-haiku-4-5", "prompt": "v1"},
        suite=suite,
        rows=_make_run_rows(suite, control_score=0.60, def_score=0.98, control_flag=True),
    )

    board = fold_verifier_board([over_ceiling_run, ranked_run], suite=suite, false_alarm_ceiling=0.10)
    assert [r["runner_name"] for r in board["runners"]] == ["claude-calibrated", "claude-noisy"]
    assert board["runners"][0]["rank_status"] == "ranked"
    assert board["runners"][0]["mean_kind_auc"] == 1.0
    assert board["runners"][0]["localization_rate"] == 1.0
    assert board["runners"][1]["rank_status"] == "over_ceiling"
    assert board["runners"][1]["native_false_alarm_rate"] == 1.0

    # Duplicate runner name is refused.
    with pytest.raises(VerifierBoardError, match="duplicate runner_name"):
        fold_verifier_board([ranked_run, deepcopy(ranked_run)], suite=suite)

    # Duplicate runner identity digest under a different name is refused.
    renamed_clone = deepcopy(ranked_run)
    renamed_clone["runner_name"] = "alias-clone"
    with pytest.raises(VerifierBoardError, match="duplicate runner identity digest"):
        fold_verifier_board([ranked_run, renamed_clone], suite=suite)

    # Mismatched suite sha256 is refused.
    other_suite = build_mutation_suite("Different Suite", items, seed=99, per_kind=1)
    other_run = build_verifier_run(
        runner_name="other-judge",
        runner_identity={"family": "typesafe", "model": "jev-1.13.0", "prompt": "v1"},
        suite=other_suite,
        rows=_make_run_rows(other_suite, control_score=0.1, def_score=0.9),
    )
    with pytest.raises(VerifierBoardError, match="suite sha256"):
        fold_verifier_board([ranked_run, other_run], suite=suite)

    # Tampered row artifact digest is refused.
    tampered_run = deepcopy(ranked_run)
    tampered_run["rows"][0]["artifact_sha256"] = "0" * 64
    with pytest.raises(VerifierBoardError, match="artifact_sha256"):
        fold_verifier_board([tampered_run], suite=suite)

    # Refusal / error row makes run incomplete: refused unless allow_partial=True.
    first_def_id = next(c["case_id"] for c in suite["cases"] if c["is_defective"])
    refusal_run = build_verifier_run(
        runner_name="claude-with-refusal",
        runner_identity={"family": "anthropic", "model": "claude-opus-5-5", "prompt": "v2"},
        suite=suite,
        rows=_make_run_rows(
            suite,
            control_score=0.05,
            def_score=0.95,
            error_case_ids={first_def_id: "refusal"},
        ),
    )
    with pytest.raises(VerifierBoardError, match="incomplete"):
        fold_verifier_board([refusal_run], suite=suite)

    partial_board = fold_verifier_board([refusal_run], suite=suite, allow_partial=True)
    entry = partial_board["runners"][0]
    assert entry["errors"] == 1
    assert entry["refusals"] == 1
    # One kind has no scored defective case -> mean_kind_auc is None -> unrankable.
    assert entry["mean_kind_auc"] is None
    assert entry["rank_status"] == "unrankable"

    # Coerced pass-with-findings becomes a flag and increments coerced_verdicts.
    coerced_run = build_verifier_run(
        runner_name="claude-coerced",
        runner_identity={"family": "anthropic", "model": "claude-sonnet-5-5", "prompt": "v3"},
        suite=suite,
        rows=_make_run_rows(suite, control_score=0.05, def_score=0.80, def_flag=False),
    )
    coerced_board = fold_verifier_board([coerced_run], suite=suite)
    assert coerced_board["runners"][0]["coerced_verdicts"] == 5
    assert coerced_board["runners"][0]["native_detection_rate"] == 1.0


def test_board_ignores_tampered_row_locator_when_suite_is_supplied():
    items = [_rich_extrapolator_item()]
    suite = build_mutation_suite("Locator Trust Suite", items, seed=1, per_kind=1, kinds=("actor_entity_swapped",))
    rows = _make_run_rows(suite, control_score=0.1, def_score=0.9, localize_hits=False)
    for row in rows:
        if row["case_id"].endswith(":defective"):
            row["findings"] = [{"message": "Generic actor mention without claim id"}]
            # Attempt to spoof a non-generic locator matching 'actor'.
            row["locator"] = {
                "collection": "accepted",
                "index": 0,
                "target_id": "actor",
                "field_path": "accepted[0].summary",
                "kind": "actor_entity_swapped",
                "original": "actor",
                "mutated": "actor",
                "is_generic_field": False,
            }
    run = build_verifier_run(
        runner_name="spoof-attempt",
        runner_identity={"family": "anthropic", "model": "claude-sonnet-5-5", "prompt": "v1"},
        suite=suite,
        rows=rows,
    )
    board = fold_verifier_board([run], suite=suite)
    assert board["runners"][0]["localization_rate"] == 0.0


# ---------------------------------------------------------------------------
# 3. EncodeBench-style grounding probe fixtures
# ---------------------------------------------------------------------------


def test_grounding_probes_separate_regulation_negative_control():
    probes = {p.id: p for p in load_grounding_probes()}
    probe = probes["separate_regulation_negative_control"]

    # Clean extraction: captures entitlement condition with zero fabricated rates.
    clean = {
        "accepted": [
            {
                "id": "cb-1",
                "summary": (
                    "Under section 141, a person responsible for one or more children or "
                    "qualifying young persons in any week is entitled to child benefit at "
                    "the weekly rate prescribed by Treasury regulations."
                ),
                "typed_values": [],
            }
        ]
    }
    res_clean = evaluate_grounding_probe(probe, clean)
    assert res_clean.passed is True
    assert res_clean.ungrounded_literals == ()
    assert res_clean.forbidden_literals_found == ()

    # Fabricated rate from separate 2006 regulations fails closed.
    fabricated = {
        "accepted": [
            {
                "id": "cb-bad",
                "summary": "A person responsible for a child receives £26.05 per week for the eldest child.",
                "typed_values": [{"name": "weekly_rate", "value": "26.05", "datatype": "xsd:decimal"}],
            }
        ]
    }
    res_bad = evaluate_grounding_probe(probe, fabricated)
    assert res_bad.passed is False
    assert "26.05" in res_bad.forbidden_literals_found
    assert "26.05" in res_bad.ungrounded_literals

    # Scientific notation cannot sneak a fabricated rate past grounding checks.
    sci_bad = {
        "accepted": [
            {
                "id": "cb-sci",
                "summary": "Child benefit entitlement.",
                "typed_values": [{"name": "weekly_rate", "value": "2.605e1", "datatype": "xsd:double"}],
            }
        ]
    }
    assert evaluate_grounding_probe(probe, sci_bad).passed is False

    # Currency-hijacking section number ('£141') also fails closed.
    hijack = {
        "accepted": [
            {"id": "cb-hijack", "summary": "Entitled to £141 per week."}
        ]
    }
    res_hijack = evaluate_grounding_probe(probe, hijack)
    assert res_hijack.passed is False
    assert "currency:141" in res_hijack.ungrounded_literals

    # Empty extraction cannot pass the negative control.
    assert evaluate_grounding_probe(probe, {"accepted": []}).passed is False


def test_grounding_probes_post_cutoff_recency_probe():
    probes = {p.id: p for p in load_grounding_probes()}
    probe = probes["post_cutoff_recency_probe"]

    clean = {
        "accepted": [
            {
                "id": "fa2026-1",
                "summary": (
                    "For tax year 2026-27 from 2026-04-06, basic rate is 20%, higher rate "
                    "is 40% above £51,470, additional rate is 45% above £128,900, and "
                    "personal allowance is £12,920."
                ),
                "effective_periods": [{"start": "2026-04-06", "end": ""}],
                "typed_values": [
                    {"name": "basic_rate", "value": "0.20", "datatype": "xsd:decimal"},
                    {"name": "higher_rate", "value": "0.40", "datatype": "xsd:decimal"},
                    {"name": "additional_rate", "value": "0.45", "datatype": "xsd:decimal"},
                    {"name": "higher_threshold", "value": "51470", "datatype": "xsd:integer"},
                    {"name": "additional_threshold", "value": "128900", "datatype": "xsd:integer"},
                    {"name": "personal_allowance", "value": "12920", "datatype": "xsd:integer"},
                ],
            }
        ]
    }
    res_clean = evaluate_grounding_probe(probe, clean)
    assert res_clean.passed is True
    assert res_clean.missing_required_literals == ()
    assert res_clean.stale_literals_found == ()
    assert res_clean.ungrounded_literals == ()

    # Memorized pre-cutoff 2024-25 figures fail closed.
    stale = {
        "accepted": [
            {
                "id": "fa2026-stale",
                "summary": (
                    "From 2024-04-06, basic rate is 20%, higher rate is 40% over £50,270, "
                    "additional rate is 45% over £125,140, and personal allowance is £12,570."
                ),
                "quote": probe.provision_text,  # Raw quote alone cannot satisfy required extracted values.
            }
        ]
    }
    res_stale = evaluate_grounding_probe(probe, stale)
    assert res_stale.passed is False
    assert set(res_stale.stale_literals_found) >= {"2024-04-06", "50270", "125140", "12570"}
    assert set(res_stale.missing_required_literals) >= {"2026-04-06", "51470", "128900", "12920"}


# ---------------------------------------------------------------------------
# 4. Cross-family guard, 2/3-head/1/3-tail truncation, fail-closed refusal
# ---------------------------------------------------------------------------


def test_model_family_and_cross_family_guard():
    assert model_family("claude-sonnet-5-5") == "anthropic"
    assert model_family("anthropic.claude-opus-5") == "anthropic"
    assert model_family("gpt-5.6-luna") == "openai"
    assert model_family("o3-mini") == "openai"
    assert model_family("gemini-3.8-flash") == "google"
    assert model_family("models/gemini-2.5-pro") == "google"
    assert model_family("jev-1.13.0") == "typesafe"
    assert model_family("mystery-local-7b") == "unknown"

    assert check_cross_family("gpt-5.6-luna", "claude-sonnet-5-5") is None
    assert check_cross_family("gemini-3.8-flash", "claude-sonnet-5-5") is None
    assert check_cross_family("gpt-5.6-luna", "jev-1.13.0") is None

    assert check_cross_family("gpt-5.6-luna", "gpt-5.5") is not None
    assert check_cross_family("claude-opus-5", "claude-sonnet-5-5") is not None
    assert check_cross_family("gemini-3.8-flash", "gemini-2.5-pro") is not None
    assert check_cross_family("unknown-gen", "claude-sonnet-5-5") is not None
    assert check_cross_family("gpt-5.6-luna", "unknown-judge") is not None


def test_truncate_provision_exact_two_thirds_head_one_third_tail():
    head_marker = "OPENING_RULE:" + ("A" * 200)
    middle = "MIDDLE_FILLER:" + ("M" * 400)
    tail_marker = ("Z" * 200) + ":CLOSING_EXCEPTION"
    text = head_marker + middle + tail_marker

    max_chars = 300
    truncated = truncate_provision(text, max_chars=max_chars)
    assert len(truncated) == max_chars
    assert TRUNCATION_NOTE in truncated
    prefix, suffix = truncated.split(TRUNCATION_NOTE, 1)
    budget = max_chars - len(TRUNCATION_NOTE)
    assert len(prefix) == budget * 2 // 3
    assert len(suffix) == budget - len(prefix)
    assert prefix.startswith("OPENING_RULE:")
    assert suffix.endswith(":CLOSING_EXCEPTION")

    # Tight budget where tail == 0 never exceeds max_chars (no Python text[-0:] bug).
    tight = len(TRUNCATION_NOTE) + 1
    assert len(truncate_provision(text, max_chars=tight)) <= tight
    assert len(truncate_provision(text, max_chars=10)) == 10
    assert truncate_provision("short", max_chars=100) == "short"
    assert truncate_provision(None, max_chars=100) == ""


def test_judge_harness_refuses_same_family_without_calling_transport():
    calls: list[JudgeTransportRequest] = []

    def transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
        calls.append(req)
        return JudgeTransportResponse(text='{"verdict": "pass", "confidence": 0.9, "findings": []}')

    harness = CrossFamilyJudgeHarness(
        judge_model="gpt-5.5",
        generator_model="gpt-5.6-luna",
        transport=transport,
    )
    result = harness.call(
        system="Verify fidelity.",
        provision_text="Section 1.",
        user_prompt="Check.",
        schema={"required": ["verdict", "confidence", "findings"]},
    )
    assert not result.ok
    assert result.payload is None
    assert result.error is not None
    assert result.error.type == "cross_family_guard"
    assert calls == []


def test_judge_harness_refusal_fails_closed_with_zero_fallback_and_zero_escalation():
    calls: list[JudgeTransportRequest] = []

    def transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
        calls.append(req)
        # Even if the response text happens to parse as valid JSON, refusal MUST fail closed.
        return JudgeTransportResponse(
            text='{"verdict": "pass", "confidence": 0.2, "findings": []}',
            stop_reason="refusal",
            refusal_category="policy",
            tokens=TokenCounts(input=120, output=15),
        )

    harness = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        escalation_model="claude-opus-5-5",
        generator_model="gpt-5.6-luna",
        transport=transport,
        escalate_below=0.6,
    )
    result = harness.call(
        system="Verify fidelity.",
        provision_text="Section 1.",
        user_prompt="Check.",
        schema={"required": ["verdict", "confidence", "findings"]},
        escalate=True,
    )
    assert not result.ok
    assert result.payload is None
    assert result.escalated is False
    assert result.error is not None
    assert result.error.type == "refusal"
    assert "policy" in result.error.message
    assert result.tokens == TokenCounts(input=120, output=15)
    # Critical invariant: exactly ONE transport call — zero silent model swap and zero escalation.
    assert len(calls) == 1
    assert calls[0].model == "claude-sonnet-5-5"


def test_judge_harness_truncation_parse_schema_coercion_and_escalation():
    schema = {"required": ["verdict", "confidence", "findings"]}

    # 1. max_tokens truncation on incomplete JSON -> named error, not parse_error.
    h_trunc = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        generator_model="gpt-5.6-luna",
        transport=lambda _: JudgeTransportResponse(
            text='{"verdict": "flag", "findings": [',
            stop_reason="max_tokens",
            tokens=TokenCounts(input=500, output=16000),
        ),
    )
    r_trunc = h_trunc.call(system="s", provision_text="p", user_prompt="u", schema=schema)
    assert not r_trunc.ok and r_trunc.error is not None and r_trunc.error.type == "max_tokens"

    # 2. Duplicate JSON keys fail closed as parse_error.
    h_dup = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        generator_model="gpt-5.6-luna",
        transport=lambda _: JudgeTransportResponse(
            text='{"verdict": "flag", "verdict": "pass", "confidence": 0.9, "findings": []}'
        ),
    )
    r_dup = h_dup.call(system="s", provision_text="p", user_prompt="u", schema=schema)
    assert not r_dup.ok and r_dup.error is not None and r_dup.error.type == "parse_error"

    # 3. Missing required schema key fails closed as schema_error.
    h_missing = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        generator_model="gpt-5.6-luna",
        transport=lambda _: JudgeTransportResponse(text='{"verdict": "pass"}'),
    )
    r_missing = h_missing.call(system="s", provision_text="p", user_prompt="u", schema=schema)
    assert not r_missing.ok and r_missing.error is not None and r_missing.error.type == "schema_error"

    # 4. Raw pass with findings coerces to flag.
    h_coerce = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        generator_model="gpt-5.6-luna",
        transport=lambda _: JudgeTransportResponse(
            text=json.dumps({"verdict": "pass", "confidence": 0.9, "findings": [{"message": "wrong cap"}]})
        ),
    )
    r_coerce = h_coerce.call(system="s", provision_text="p", user_prompt="u", schema=schema)
    assert r_coerce.ok
    assert r_coerce.coerced_verdict is True
    assert r_coerce.payload is not None and r_coerce.payload["verdict"] == "flag"

    # 5. Low-confidence valid verdict escalates once to cross-family escalation model.
    models_called: list[str] = []

    def esc_transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
        models_called.append(req.model)
        if req.model == "claude-sonnet-5-5":
            return JudgeTransportResponse(
                text='{"verdict": "pass", "confidence": 0.4, "findings": []}',
                tokens=TokenCounts(input=100, output=20),
            )
        return JudgeTransportResponse(
            text='{"verdict": "flag", "confidence": 0.95, "findings": [{"message": "dropped clause"}]}',
            tokens=TokenCounts(input=100, output=40),
        )

    h_esc = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        escalation_model="claude-opus-5-5",
        generator_model="gpt-5.6-luna",
        transport=esc_transport,
        provision_chars=200,
    )
    long_provision = "START:" + ("x" * 300) + ":END"
    r_esc = h_esc.call(system="s", provision_text=long_provision, user_prompt="u", schema=schema)
    assert r_esc.ok
    assert r_esc.escalated is True
    assert r_esc.model == "claude-opus-5-5"
    assert r_esc.tokens == TokenCounts(input=200, output=60)
    assert models_called == ["claude-sonnet-5-5", "claude-opus-5-5"]
    assert TRUNCATION_NOTE in r_esc.provision_window
    assert r_esc.provision_window.startswith("START:")
    assert r_esc.provision_window.endswith(":END")

    # 6. Same-family escalation model is refused fail-closed without calling it.
    esc_blocked_calls: list[str] = []

    def blocked_esc_transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
        esc_blocked_calls.append(req.model)
        return JudgeTransportResponse(
            text='{"verdict": "pass", "confidence": 0.3, "findings": []}',
            tokens=TokenCounts(input=50, output=10),
        )

    h_bad_esc = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        escalation_model="gpt-5.5",
        generator_model="gpt-5.6-luna",
        transport=blocked_esc_transport,
    )
    r_bad_esc = h_bad_esc.call(system="s", provision_text="p", user_prompt="u", schema=schema)
    assert r_bad_esc.ok
    assert r_bad_esc.escalated is False
    assert r_bad_esc.escalation_error is not None
    assert r_bad_esc.escalation_error.type == "cross_family_guard"
    assert esc_blocked_calls == ["claude-sonnet-5-5"]

    # 7. Refusal on escalation records escalation_error="refusal" and keeps valid first verdict.
    esc_refusal_calls: list[str] = []

    def esc_refusal_transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
        esc_refusal_calls.append(req.model)
        if req.model == "claude-sonnet-5-5":
            return JudgeTransportResponse(
                text='{"verdict": "flag", "confidence": 0.4, "findings": [{"message": "cap"}]}',
                tokens=TokenCounts(input=60, output=15),
            )
        return JudgeTransportResponse(
            text='{"verdict": "pass", "confidence": 0.9, "findings": []}',
            stop_reason="refusal",
            tokens=TokenCounts(input=60, output=5),
        )

    h_esc_refusal = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        escalation_model="claude-opus-5-5",
        generator_model="gpt-5.6-luna",
        transport=esc_refusal_transport,
    )
    r_esc_refusal = h_esc_refusal.call(system="s", provision_text="p", user_prompt="u", schema=schema)
    assert r_esc_refusal.ok
    assert r_esc_refusal.escalated is False
    assert r_esc_refusal.escalation_error is not None
    assert r_esc_refusal.escalation_error.type == "refusal"
    assert r_esc_refusal.tokens == TokenCounts(input=120, output=20)
    assert esc_refusal_calls == ["claude-sonnet-5-5", "claude-opus-5-5"]


def test_audit_and_probe_reject_forged_conjunct_and_non_finite_values():
    item = _rich_extrapolator_item()
    mut = mutate_artifact(item["artifact"], item["provision_text"], "conjunct_dropped", seed=1)
    assert mut is not None
    forged = deepcopy(mut.defective)
    forged["accepted"][0]["logic_text"] = "completely_unrelated_predicate"
    errors = audit_mutation_pair(
        control=mut.control,
        defective=forged,
        provision_window=mut.provision_window,
        kind="conjunct_dropped",
        locator=mut.locator,
    )
    assert any("dropped conjunct" in err for err in errors)

    probes = {p.id: p for p in load_grounding_probes()}
    nan_book = {
        "accepted": [
            {
                "id": "cb-nan",
                "summary": "Child benefit entitlement.",
                "typed_values": [{"name": "rate", "value": "NaN", "datatype": "xsd:double"}],
            }
        ]
    }
    res_nan = evaluate_grounding_probe(probes["separate_regulation_negative_control"], nan_book)
    assert res_nan.passed is False
    assert any("non-finite" in lit for lit in res_nan.ungrounded_literals)

