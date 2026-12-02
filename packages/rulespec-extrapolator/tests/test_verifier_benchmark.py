"""Tests for seeded single-edit mutation benchmark, grounding probes, and cross-family judge harness."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from decimal import Decimal
import json
import math

import pytest

from rulespec_extrapolator.core import compile_candidates, validate_graph
from rulespec_extrapolator.documents import prepare_document
from rulespec_extrapolator.verifier import (
    DEFECT_KINDS,
    JUDGE_VIEW_SCHEMA_VERSION,
    MAX_JUDGE_JSON_DEPTH,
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
    extract_json_object,
    fold_verifier_board,
    judge_call_to_run_row,
    leaf_differences,
    load_grounding_probes,
    localize,
    model_family,
    mutate_artifact,
    paired_metrics,
    project_judge_artifact,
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
                "logic_text": "has_residence_proof and has_identity_proof",
                "typed_values": [
                    {
                        "name": "income_cap",
                        "quote": "not exceed $60,000.00",
                        "value": "60000",
                        "datatype": "xsd:integer",
                        "comparator": "not exceed",
                        "unit": "$",
                        "anchor": "",
                    },
                    {
                        "name": "filing_window",
                        "quote": "within 30 days",
                        "value": "P30D",
                        "datatype": "xsd:duration",
                        "comparator": "within",
                        "unit": "days",
                        "anchor": "",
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
                "versions": [{"effective_from": "2026-07-01"}],
            },
            {
                "name": "state_income_cap",
                "entity": "person",
                "value": 50000,
            },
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
    mutated_text = mut.defective["claims"][0]["logic_text"]
    assert mutated_text == '  country == "Bosnia and Herzegovina"  '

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
    assert mut.defective["claims"][0]["effective_periods"][0]["start"] == "2025-02-28"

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
    mutated_val = mut.defective["claims"][0]["typed_values"][0]["value"]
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

    # Boundary budgets around TRUNCATION_NOTE:
    # 1. Exact note length leaves budget == 0 -> head-only prefix (marker omitted).
    at_note = len(TRUNCATION_NOTE)
    assert truncate_provision(text, max_chars=at_note) == text[:at_note]
    # 2. Minimum positive budget (budget == 1) -> head == 0, tail == 1 (tail preserved).
    min_pos = len(TRUNCATION_NOTE) + 1
    assert truncate_provision(text, max_chars=min_pos) == TRUNCATION_NOTE + text[-1:]
    # 3. Small positive budget (budget == 3) -> exact 2/3 head (2) and 1/3 tail (1).
    small_pos = len(TRUNCATION_NOTE) + 3
    assert truncate_provision(text, max_chars=small_pos) == text[:2] + TRUNCATION_NOTE + text[-1:]
    assert truncate_provision(text, max_chars=10) == text[:10]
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

    # 7. Refusal on escalation is TERMINAL for the judged case (ok=False, payload=None),
    # preserving both attempts and combined tokens for diagnostics.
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
            refusal_category="safety",
            tokens=TokenCounts(input=60, output=5),
        )

    h_esc_refusal = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        escalation_model="claude-opus-5-5",
        generator_model="gpt-5.6-luna",
        transport=esc_refusal_transport,
    )
    r_esc_refusal = h_esc_refusal.call(system="s", provision_text="p", user_prompt="u", schema=schema)
    assert r_esc_refusal.ok is False
    assert r_esc_refusal.payload is None
    assert r_esc_refusal.escalated is True
    assert r_esc_refusal.error is not None and r_esc_refusal.error.type == "refusal"
    assert r_esc_refusal.escalation_error is not None and r_esc_refusal.escalation_error.type == "refusal"
    assert r_esc_refusal.tokens == TokenCounts(input=120, output=20)
    assert len(r_esc_refusal.attempts) == 2
    assert r_esc_refusal.attempts[0].ok is True
    assert r_esc_refusal.attempts[0].tokens == TokenCounts(input=60, output=15)
    assert r_esc_refusal.attempts[1].ok is False
    assert r_esc_refusal.attempts[1].error is not None and r_esc_refusal.attempts[1].error.type == "refusal"
    # Diagnostics must be acyclic and serializable via asdict/deepcopy.
    assert asdict(r_esc_refusal)["error"]["type"] == "refusal"
    assert esc_refusal_calls == ["claude-sonnet-5-5", "claude-opus-5-5"]


def test_audit_and_probe_reject_forged_conjunct_and_non_finite_values():
    item = _rich_extrapolator_item()
    mut = mutate_artifact(item["artifact"], item["provision_text"], "conjunct_dropped", seed=1)
    assert mut is not None
    forged = deepcopy(mut.defective)
    forged["claims"][0]["logic_text"] = "completely_unrelated_predicate"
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


# ---------------------------------------------------------------------------
# 5. Review remediation regressions (F4, F5, F6, F7, F8, F10)
# ---------------------------------------------------------------------------


def _all_keys_recursive(value: object) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for k, v in value.items():
            found.add(str(k))
            found.update(_all_keys_recursive(v))
    elif isinstance(value, list):
        for item in value:
            found.update(_all_keys_recursive(item))
    return found


@pytest.mark.parametrize("kind", DEFECT_KINDS)
def test_real_compiled_rulebook_projects_blind_judge_view_without_shortcuts(kind):
    provision = (
        "Effective 2026-04-06, an applicant must submit proof of residence and "
        "identity within 30 days of application. Income cannot exceed $60,000.00 per year."
    )
    document = prepare_document(provision)
    candidate = {
        "kind": "requirement",
        "summary": "An applicant must submit proof of residence and identity within 30 days of application.",
        "quote": provision,
        "actor": "applicant",
        "actor_quote": "applicant",
        "action": "submit",
        "action_quote": "submit",
        "object": "proof of residence and identity",
        "object_quote": "proof of residence and identity",
        "modality": "must",
        "modality_quote": "must",
        "logic_text": "proof of residence and identity",
        "typed_values": [
            {
                "name": "income_cap",
                "quote": "cannot exceed $60,000.00",
                "value": "60000",
                "datatype": "xsd:integer",
                "comparator": "cannot exceed",
                "unit": "$",
                "anchor": "",
            },
            {
                "name": "filing_window",
                "quote": "within 30 days of application",
                "value": "P30D",
                "datatype": "xsd:duration",
                "comparator": "within",
                "unit": "days",
                "anchor": "application",
            },
        ],
        "effective_periods": [
            {
                "quote": "Effective 2026-04-06",
                "start": "2026-04-06T00:00:00Z",
                "end": "",
            }
        ],
    }
    compiled = compile_candidates(document, [candidate], {"id": "urn:test:compile", "model": "gpt-5.6"})
    assert compiled["rejected"] == []
    assert compiled["unresolved"] == []
    # Qualify the control strictly through compiler component checks + SHACL graph validation.
    blocking_issues = [
        issue
        for claim in compiled["accepted"]
        for issue in claim["issues"]
        if issue["code"] != "logic_requires_review"
    ]
    assert blocking_issues == [], f"compiled control has blocking issues: {blocking_issues}"
    assert validate_graph(compiled["graph"])["shacl_conforms"] is True

    mut = mutate_artifact(compiled, provision, kind, seed=7)
    assert mut is not None, f"expected valid mutation on compiled rulebook for {kind}"
    assert mut.control["schema_version"] == JUDGE_VIEW_SCHEMA_VERSION
    assert mut.defective["schema_version"] == JUDGE_VIEW_SCHEMA_VERSION
    assert set(mut.control.keys()) == {"schema_version", "claims"}
    assert set(mut.defective.keys()) == {"schema_version", "claims"}

    forbidden_keys = {
        "kind",
        "summary",
        "quote",
        "actor_quote",
        "action_quote",
        "object_quote",
        "modality_quote",
        "choice_quote",
        "jurisdiction_quote",
        "evidence",
        "issues",
        "assertion_ids",
        "meaning_assertion_id",
        "graph",
        "document",
        "run",
        "accepted",
    }
    # Inspect the actual transport requests sent to the judge for BOTH control and defective.
    captured_requests: list[JudgeTransportRequest] = []

    def capture_transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
        captured_requests.append(req)
        return JudgeTransportResponse(
            text='{"verdict": "pass", "confidence": 0.9, "findings": []}'
        )

    harness = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        generator_model="gpt-5.6",
        transport=capture_transport,
    )
    schema = {"type": "object", "required": ["verdict", "confidence", "findings"]}
    for artifact_json, expected_sha in (
        (mut.control_json, mut.control_sha256),
        (mut.defective_json, mut.defective_sha256),
    ):
        call = harness.call(
            system="Verify fidelity.",
            provision_text=mut.provision_window,
            user_prompt="Verify the artifact against the provision.",
            artifact_json=artifact_json,
            schema=schema,
        )
        assert call.ok
        assert call.artifact_sha256 == expected_sha

    assert len(captured_requests) == 2
    for req in captured_requests:
        sent_view = json.loads(req.artifact_json)
        keys = _all_keys_recursive(sent_view)
        assert not (keys & forbidden_keys), f"shortcut keys leaked into transport input: {keys & forbidden_keys}"
        assert not any(k.endswith("_quote") or k.endswith("_quotes") for k in keys)
        claim_view = sent_view["claims"][0]
        # No redundant 'object' duplicating 'logic_text'.
        assert "logic_text" in claim_view and "object" not in claim_view
        # No redundant 'unit' on xsd:duration typed values.
        for tv in claim_view["typed_values"]:
            if tv.get("datatype") == "xsd:duration":
                assert "unit" not in tv

    diffs = leaf_differences(mut.control, mut.defective)
    assert len(diffs) == 1
    assert audit_mutation_pair(
        control=mut.control,
        defective=mut.defective,
        provision_window=mut.provision_window,
        kind=kind,
        locator=mut.locator,
    ) == []

    # A compiled rulebook carrying blocking compiler component issues is refused as a control.
    unqualified_candidate = deepcopy(candidate)
    unqualified_candidate["typed_values"][0]["unit"] = "USD"  # absent from quote "$60,000.00"
    unqualified_compiled = compile_candidates(
        document, [unqualified_candidate], {"id": "urn:test:unqualified", "model": "gpt-5.6"}
    )
    assert any(
        i["code"] == "structured_component_unresolved"
        for i in unqualified_compiled["accepted"][0]["issues"]
    )
    assert mutate_artifact(unqualified_compiled, provision, kind, seed=7) is None

    # Verify idempotence of project_judge_artifact on already-projected views.
    assert project_judge_artifact(mut.control) == mut.control


def test_harness_to_board_end_to_end_preserves_escalation_refusal_and_coercion():
    items = []
    for i in range(2):
        item = _rich_extrapolator_item()
        item["source_id"] = f"e2e-{i}"
        items.append(item)
    suite = build_mutation_suite(
        "E2E Judge Harness Suite",
        items,
        seed=5,
        per_kind=1,
        kinds=("modality_flipped", "amount_threshold_edited"),
    )
    schema = {
        "type": "object",
        "required": ["verdict", "confidence", "findings"],
        "properties": {
            "verdict": {"type": "string", "enum": ["pass", "flag"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "findings": {"type": "array"},
        },
        "additionalProperties": False,
    }

    # Case 0 (control): normal pass
    # Case 1 (defective): low-confidence primary -> escalation REFUSAL (must be terminal error+refusal)
    # Case 2 (control): primary pass with findings -> coerced to flag
    # Case 3 (defective): normal flag with localized target_id
    def make_transport(case: dict, idx: int):
        def _transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
            assert req.artifact_json == case["artifact_json"]
            assert req.artifact_sha256 == case["artifact_sha256"]
            if idx == 0:
                return JudgeTransportResponse(
                    text='{"verdict": "pass", "confidence": 0.9, "findings": []}',
                    tokens=TokenCounts(input=50, output=10),
                )
            if idx == 1:
                if req.model == "claude-sonnet-5-5":
                    return JudgeTransportResponse(
                        text='{"verdict": "flag", "confidence": 0.3, "findings": [{"message": "maybe"}]}',
                        tokens=TokenCounts(input=50, output=15),
                    )
                return JudgeTransportResponse(
                    text='{"verdict": "pass", "confidence": 0.95, "findings": []}',
                    stop_reason="refusal",
                    refusal_category="policy",
                    tokens=TokenCounts(input=50, output=5),
                )
            if idx == 2:
                return JudgeTransportResponse(
                    text='{"verdict": "pass", "confidence": 0.8, "findings": [{"message": "minor note"}]}',
                    tokens=TokenCounts(input=50, output=12),
                )
            return JudgeTransportResponse(
                text=json.dumps(
                    {
                        "verdict": "flag",
                        "confidence": 0.95,
                        "findings": [{"claim_id": case["locator"]["target_id"], "message": "mismatch"}],
                    }
                ),
                tokens=TokenCounts(input=50, output=18),
            )

        return _transport

    rows = []
    calls_by_idx = []
    for idx, case in enumerate(suite["cases"]):
        harness = CrossFamilyJudgeHarness(
            judge_model="claude-sonnet-5-5",
            escalation_model="claude-opus-5-5",
            generator_model=case["generator_model"],
            transport=make_transport(case, idx),
        )
        call = harness.call(
            system="Verify fidelity.",
            provision_text=case["provision_window"],
            user_prompt="Verify artifact.",
            artifact_json=case["artifact_json"],
            schema=schema,
        )
        assert call.artifact_sha256 == case["artifact_sha256"]
        calls_by_idx.append(call)
        row = judge_call_to_run_row(case, call)
        rows.append(row)

    # F3: Exchanging control and defective JudgeCalls sharing the exact same provision
    # MUST fail closed in judge_call_to_run_row!
    ctrl_case, def_case = suite["cases"][2], suite["cases"][3]
    ctrl_call, def_call = calls_by_idx[2], calls_by_idx[3]
    assert ctrl_case["provision_sha256"] == def_case["provision_sha256"]
    assert ctrl_case["artifact_sha256"] != def_case["artifact_sha256"]
    with pytest.raises(VerifierBoardError, match="artifact_sha256"):
        judge_call_to_run_row(def_case, ctrl_call)
    with pytest.raises(VerifierBoardError, match="artifact_sha256"):
        judge_call_to_run_row(ctrl_case, def_call)

    # Unbound JudgeCall (omitting artifact_json) is also refused by judge_call_to_run_row.
    unbound_harness = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        generator_model=ctrl_case["generator_model"],
        transport=lambda _: JudgeTransportResponse(
            text='{"verdict": "pass", "confidence": 0.9, "findings": []}'
        ),
    )
    unbound_call = unbound_harness.call(
        system="Verify fidelity.",
        provision_text=ctrl_case["provision_window"],
        user_prompt="Verify artifact.",
        schema=schema,
    )
    assert unbound_call.ok and unbound_call.artifact_sha256 == ""
    with pytest.raises(VerifierBoardError, match="artifact_sha256"):
        judge_call_to_run_row(ctrl_case, unbound_call)

    assert rows[1]["verdict"] == "error"
    assert rows[1]["error_type"] == "refusal"
    assert "verdict_score" not in rows[1]
    assert rows[2]["verdict"] == "flag"
    assert rows[2]["coerced_verdict"] is True

    run = build_verifier_run(
        runner_name="claude-harness-e2e",
        runner_identity={"family": "anthropic", "model": "claude-sonnet-5-5", "escalation": "claude-opus-5-5"},
        suite=suite,
        rows=rows,
    )
    # Escalation refusal makes run incomplete -> refused unless allow_partial=True.
    with pytest.raises(VerifierBoardError, match="incomplete"):
        fold_verifier_board([run], suite=suite)

    board = fold_verifier_board([run], allow_partial=True)
    entry = board["runners"][0]
    assert entry["errors"] == 1
    assert entry["refusals"] == 1
    assert entry["coerced_verdicts"] == 1
    assert entry["localization_rate"] == 1.0


def test_judge_rejects_deep_json_bad_schema_types_unknown_stop_and_truncated_complete_json(monkeypatch):
    import rulespec_extrapolator.verifier.judge as judge_mod

    schema = {
        "type": "object",
        "required": ["verdict", "confidence", "findings"],
        "properties": {
            "verdict": {"type": "string", "enum": ["pass", "flag"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "findings": {
                "type": "array",
                "items": {"type": "object", "required": ["message"]},
            },
        },
        "additionalProperties": False,
    }

    def run_once(resp: JudgeTransportResponse, use_schema: dict | None = None):
        harness = CrossFamilyJudgeHarness(
            judge_model="claude-sonnet-5-5",
            generator_model="gpt-5.6-luna",
            transport=lambda _: resp,
        )
        return harness.call(
            system="s",
            provision_text="p",
            user_prompt="u",
            schema=schema if use_schema is None else use_schema,
        )

    # 1. Deep response JSON (both 65+ and 5000-level) fails closed in linear time without RecursionError.
    deep = "[" * (MAX_JUDGE_JSON_DEPTH + 5) + "1" + "]" * (MAX_JUDGE_JSON_DEPTH + 5)
    payload, err = extract_json_object(deep)
    assert payload is None and err is not None and "depth" in err
    extreme = '{"a":' * 5000 + "1" + "}" * 5000
    r_deep = run_once(JudgeTransportResponse(text=extreme))
    assert not r_deep.ok and r_deep.error is not None and r_deep.error.type == "parse_error"

    # 2. Defense-in-depth: RecursionError raised by json.loads is caught cleanly and never escapes.
    def _raise_recursion(*_args, **_kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(judge_mod.json, "loads", _raise_recursion)
    r_rec = run_once(JudgeTransportResponse(text='{"verdict": "pass"}'))
    assert not r_rec.ok and r_rec.error is not None and r_rec.error.type == "parse_error"
    assert "recursion" in r_rec.error.message.lower()
    monkeypatch.undo()

    # 3. Non-object wrapper and trailing prose fail closed as parse_error.
    for bad_json in (
        '[1, {"verdict": "pass", "confidence": 0.9, "findings": []}]',
        '{"verdict": "pass", "confidence": 0.9, "findings": []} trailing explanation',
        'Prefix text {"verdict": "pass", "confidence": 0.9, "findings": []}',
    ):
        r_bad = run_once(JudgeTransportResponse(text=bad_json))
        assert not r_bad.ok and r_bad.error is not None and r_bad.error.type == "parse_error"

    # 4. Schema and core verdict/confidence/findings type checks fail closed as schema_error.
    for bad_payload in (
        {"verdict": "maybe", "confidence": 0.9, "findings": []},
        {"verdict": "pass", "confidence": "high", "findings": []},
        {"verdict": "pass", "confidence": True, "findings": []},
        {"verdict": "pass", "confidence": 1.5, "findings": []},
        {"verdict": "pass", "confidence": 0.9, "findings": "none"},
        {"verdict": "pass", "confidence": 0.9, "findings": [{}]},
        {"verdict": "pass", "confidence": 0.9, "findings": [], "unexpected": 1},
    ):
        r_schema = run_once(JudgeTransportResponse(text=json.dumps(bad_payload)))
        assert not r_schema.ok and r_schema.error is not None and r_schema.error.type == "schema_error"

    # Core verdict/confidence/findings checks still enforce even with minimal schema {}.
    r_min = run_once(
        JudgeTransportResponse(text='{"verdict": "maybe", "confidence": 0.5, "findings": []}'),
        use_schema={},
    )
    assert not r_min.ok and r_min.error is not None and r_min.error.type == "schema_error"

    # 5. Truncation stop_reason fails closed EVEN when body is complete valid JSON.
    for stop_reason, expected_err in (
        ("max_tokens", "max_tokens"),
        ("model_context_window_exceeded", "context_window_exceeded"),
    ):
        r_trunc_complete = run_once(
            JudgeTransportResponse(
                text='{"verdict": "pass", "confidence": 0.95, "findings": []}',
                stop_reason=stop_reason,
                tokens=TokenCounts(input=200, output=16000),
            )
        )
        assert not r_trunc_complete.ok
        assert r_trunc_complete.payload is None
        assert r_trunc_complete.error is not None and r_trunc_complete.error.type == expected_err

    # 6. Unknown / missing stop_reason fails closed as unexpected_stop_reason.
    for unknown_stop in ("pause_turn", "tool_use", "content_filter", None, ""):
        r_unknown = run_once(
            JudgeTransportResponse(
                text='{"verdict": "pass", "confidence": 0.95, "findings": []}',
                stop_reason=unknown_stop,
            )
        )
        assert not r_unknown.ok
        assert r_unknown.error is not None and r_unknown.error.type == "unexpected_stop_reason"


def test_mutator_window_guards_for_exponents_truncated_conjuncts_and_truncated_dates():
    # 1. Exponent leaf '1e+16' is refused EVEN when standalone '16' appears in the provision window.
    exp_doc = {"rules": [{"name": "r-exp", "formula": "cap == 1e+16"}]}
    provision_with_16 = "Under clause 16, the cap is 16 units and max value is 10000000000000000."
    assert mutate_artifact(exp_doc, provision_with_16, "amount_threshold_edited", seed=0) is None
    assert mutate_artifact(
        {"rules": [{"name": "r-exp2", "formula": "cap == 1.5e-16"}]},
        provision_with_16,
        "amount_threshold_edited",
        seed=0,
    ) is None

    # 2. Conjunct whose evidence was truncated out of the judge window is refused.
    long_prov = (
        "Eligibility Rules: Applicant must be verified. "
        + ("Filler sentence about administrative records. " * 20)
        + "Applicant must hold a secret maritime waiver and income must not exceed $60,000. "
        + ("Additional filler about filing venues. " * 20)
        + "Closing certification required."
    )
    conj_doc = {
        "accepted": [
            {
                "id": "c-trunc-conj",
                "logic_text": "has_maritime_waiver and income <= 60000",
            }
        ]
    }
    # At provision_chars=240, the middle clause containing 'maritime waiver' and '$60,000' is truncated out.
    assert mutate_artifact(conj_doc, long_prov, "conjunct_dropped", seed=0, provision_chars=240) is None
    # At full window, mutation succeeds and passes audit.
    mut_full = mutate_artifact(conj_doc, long_prov, "conjunct_dropped", seed=0, provision_chars=5000)
    assert mut_full is not None
    # Auditing the full mutation against the truncated window fails closed.
    truncated_win = truncate_provision(long_prov, 240)
    audit_errs = audit_mutation_pair(
        control=mut_full.control,
        defective=mut_full.defective,
        provision_window=truncated_win,
        kind="conjunct_dropped",
        locator=mut_full.locator,
    )
    assert any("lacks evidence" in e for e in audit_errs)

    # 3. ISO date whose operative clause was truncated out (only heading year 2026 survives) is refused
    # for BOTH effective_periods[*].start AND versions[*].effective_from.
    long_date_prov = (
        "Tax Year 2026 Guidance: General administration overview. "
        + ("Administrative filing note. " * 20)
        + "This schedule takes effect on 2026-04-06 for covered filers. "
        + ("Subsequent administrative note. " * 20)
        + "End of guidance."
    )
    ep_doc = {
        "accepted": [
            {"id": "c-date", "effective_periods": [{"start": "2026-04-06", "end": ""}]}
        ]
    }
    ver_doc = {
        "rules": [
            {"name": "r-date", "versions": [{"effective_from": "2026-04-06"}]}
        ]
    }
    for doc in (ep_doc, ver_doc):
        assert mutate_artifact(doc, long_date_prov, "date_or_period_shifted", seed=0, provision_chars=220) is None
        mut_ok = mutate_artifact(doc, long_date_prov, "date_or_period_shifted", seed=0, provision_chars=5000)
        assert mut_ok is not None
        assert any(
            "lacks operative evidence" in e
            for e in audit_mutation_pair(
                control=mut_ok.control,
                defective=mut_ok.defective,
                provision_window=truncate_provision(long_date_prov, 220),
                kind="date_or_period_shifted",
                locator=mut_ok.locator,
            )
        )
    # Month-day-year prose ('April 6, 2026') DOES satisfy operative date evidence.
    assert (
        mutate_artifact(
            ep_doc,
            "This schedule takes effect on April 6, 2026 for covered filers.",
            "date_or_period_shifted",
            seed=0,
        )
        is not None
    )


def test_grounding_probes_reject_malformed_claims_typed_monetary_rates_and_swapped_roles():
    probes = {p.id: p for p in load_grounding_probes()}
    neg = probes["separate_regulation_negative_control"]
    rec = probes["post_cutoff_recency_probe"]

    # 1. Malformed or non-substantive claim entries fail closed.
    for bad_artifact in (
        {"accepted": [None]},
        {"accepted": [{}]},
        {"accepted": [{"id": "cb-empty-fields"}]},
        {"rules": [None]},
    ):
        res = evaluate_grounding_probe(neg, bad_artifact)
        assert res.passed is False
        assert res.claim_count == 0

    # 2. Typed monetary rate reusing section number '141' with unit='GBP' fails closed.
    typed_hijack = {
        "accepted": [
            {
                "id": "cb-typed-hijack",
                "summary": "Entitlement under section 141.",
                "typed_values": [
                    {
                        "name": "weekly_rate",
                        "value": "141",
                        "unit": "GBP",
                        "datatype": "xsd:integer",
                    }
                ],
            }
        ]
    }
    res_typed = evaluate_grounding_probe(neg, typed_hijack)
    assert res_typed.passed is False
    assert "currency:141" in res_typed.ungrounded_literals

    # Word-form currency in prose also fails closed.
    prose_gbp = {
        "accepted": [{"id": "cb-gbp", "summary": "Payable at 141 pounds per week."}]
    }
    res_gbp = evaluate_grounding_probe(neg, prose_gbp)
    assert res_gbp.passed is False
    assert "currency:141" in res_gbp.ungrounded_literals

    # 3. Exchanging source-supported thresholds across roles fails the recency probe.
    swapped = {
        "accepted": [
            {
                "id": "fa2026-swapped",
                "summary": (
                    "For tax year 2026-27 from 2026-04-06, basic rate is 20%, higher rate "
                    "is 40% above £128,900, additional rate is 45% above £51,470, and "
                    "personal allowance is £12,920."
                ),
                "effective_periods": [{"start": "2026-04-06", "end": ""}],
                "typed_values": [
                    {"name": "basic_rate", "value": "0.20", "datatype": "xsd:decimal"},
                    {"name": "higher_rate", "value": "0.40", "datatype": "xsd:decimal"},
                    {"name": "additional_rate", "value": "0.45", "datatype": "xsd:decimal"},
                    {"name": "higher_threshold", "value": "128900", "datatype": "xsd:integer"},
                    {"name": "additional_threshold", "value": "51470", "datatype": "xsd:integer"},
                    {"name": "personal_allowance", "value": "12920", "datatype": "xsd:integer"},
                ],
            }
        ]
    }
    res_swapped = evaluate_grounding_probe(rec, swapped)
    assert res_swapped.passed is False
    assert any("higher_threshold" in m for m in res_swapped.role_binding_mismatches)
    assert any("additional_threshold" in m for m in res_swapped.role_binding_mismatches)

    # Unstructured bag of numbers without typed role bindings also fails closed.
    unstructured = {
        "accepted": [
            {
                "id": "fa2026-bag",
                "summary": "2026-04-06 20% 40% 45% £51,470 £128,900 £12,920",
            }
        ]
    }
    res_bag = evaluate_grounding_probe(rec, unstructured)
    assert res_bag.passed is False
    assert len(res_bag.role_binding_mismatches) == 6


def test_locator_binding_in_suite_identity_runs_only_fold_and_strict_audit():
    items = [_rich_extrapolator_item()]
    suite = build_mutation_suite(
        "Signed Locator Suite", items, seed=1, per_kind=1, kinds=("actor_entity_swapped",)
    )
    rows = _make_run_rows(suite, control_score=0.1, def_score=0.9, localize_hits=False)
    for row in rows:
        if row["case_id"].endswith(":defective"):
            row["findings"] = [{"message": "Generic actor mention without claim id"}]
            row["locator"] = {
                "collection": "claims",
                "index": 0,
                "target_id": "actor",
                "field_path": "claims[0].summary",
                "kind": "actor_entity_swapped",
                "original": "actor",
                "mutated": "actor",
                "is_generic_field": False,
            }
    run = build_verifier_run(
        runner_name="spoof-runs-only",
        runner_identity={"family": "anthropic", "model": "claude-sonnet-5-5", "prompt": "v1"},
        suite=suite,
        rows=rows,
    )
    # Runs-only fold (suite=None) STILL ignores row["locator"] and uses signed case_identities.
    board_runs_only = fold_verifier_board([run])
    assert board_runs_only["runners"][0]["localization_rate"] == 0.0

    # Tampering with case_identities[*].locator breaks suite sha256.
    tampered_suite_run = deepcopy(run)
    for ci in tampered_suite_run["suite"]["case_identities"]:
        if ci["role"] == "defective":
            ci["locator"]["target_id"] = "actor"
            ci["locator"]["is_generic_field"] = False
    with pytest.raises(VerifierBoardError, match="suite sha256 mismatch"):
        fold_verifier_board([tampered_suite_run])

    # Tampering with suite["cases"][*]["locator"] relative to signed case_identities is refused.
    tampered_suite = deepcopy(suite)
    for c in tampered_suite["cases"]:
        if c["role"] == "defective":
            c["locator"]["target_id"] = "spoofed"
    with pytest.raises(VerifierBoardError, match="disagrees with verified case_identities"):
        fold_verifier_board([run], suite=tampered_suite)

    # audit_mutation_pair rejects a valid single-leaf amount edit paired with wrong locator path or tokens.
    item = _rich_extrapolator_item()
    mut = mutate_artifact(item["artifact"], item["provision_text"], "amount_threshold_edited", seed=0)
    assert mut is not None
    wrong_path_loc = {**asdict(mut.locator), "field_path": "claims[0].wrong_field"}
    assert any(
        "field_path" in e
        for e in audit_mutation_pair(
            control=mut.control,
            defective=mut.defective,
            provision_window=mut.provision_window,
            kind="amount_threshold_edited",
            locator=wrong_path_loc,
        )
    )
    wrong_tokens_loc = {**asdict(mut.locator), "original": "30", "mutated": "999"}
    assert any(
        "disagrees" in e or "does not match" in e
        for e in audit_mutation_pair(
            control=mut.control,
            defective=mut.defective,
            provision_window=mut.provision_window,
            kind="amount_threshold_edited",
            locator=wrong_tokens_loc,
        )
    )

    # F8: audit_mutation_pair verifies derived collection, index, and target_id.
    for field_name, bad_val in (
        ("target_id", "wrong-claim-id"),
        ("collection", "rules"),
        ("index", 99),
    ):
        forged_id_loc = {**asdict(mut.locator), field_name: bad_val}
        errs = audit_mutation_pair(
            control=mut.control,
            defective=mut.defective,
            provision_window=mut.provision_window,
            kind="amount_threshold_edited",
            locator=forged_id_loc,
        )
        assert any(field_name in e for e in errs), f"expected {field_name} mismatch error, got {errs}"


def test_r2_judge_unhashable_overflow_minimal_schema_and_unsupported_keywords():
    def run_once(text: str, use_schema: dict):
        calls = []

        def transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
            calls.append(req)
            return JudgeTransportResponse(text=text)

        harness = CrossFamilyJudgeHarness(
            judge_model="claude-sonnet-5-5",
            generator_model="gpt-5.6-luna",
            transport=transport,
        )
        return harness.call(system="s", provision_text="p", user_prompt="u", schema=use_schema), calls

    # Unhashable verdict ([] / {}) under minimal schema {} fails closed cleanly (never TypeError).
    for bad_verdict in ('{"verdict": [], "confidence": 0.9, "findings": []}', '{"verdict": {}, "confidence": 0.9, "findings": []}'):
        res, _ = run_once(bad_verdict, {})
        assert not res.ok and res.error is not None and res.error.type == "schema_error"

    # Huge integer outside IEEE-754 float range (10**400) fails closed cleanly (never OverflowError).
    huge_int = "1" + ("0" * 400)
    typed_schema = {
        "type": "object",
        "required": ["verdict", "confidence", "findings"],
        "properties": {
            "verdict": {"type": "string", "enum": ["pass", "flag"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "findings": {"type": "array"},
        },
    }
    for payload_txt, use_schema in (
        (f'{{"verdict": "pass", "confidence": {huge_int}, "findings": []}}', typed_schema),
        (f'{{"verdict": "pass", "confidence": {huge_int}, "findings": []}}', {}),
        (f'{{"verdict": "pass", "verdict_score": {huge_int}, "findings": []}}', {}),
    ):
        res, _ = run_once(payload_txt, use_schema)
        assert not res.ok and res.error is not None and res.error.type == "schema_error"

    # Board unit-score validation also catches OverflowError cleanly.
    with pytest.raises(VerifierBoardError, match="overflows"):
        auc([10**400], [0.1])

    # Minimal schema {} still requires verdict, findings list, and numeric confidence or verdict_score.
    for incomplete in (
        '{"verdict": "pass", "findings": []}',
        '{"confidence": 0.9, "findings": []}',
        '{"verdict": "pass", "confidence": 0.9}',
        '{"verdict": "pass", "confidence": "0.5", "findings": []}',
    ):
        res, _ = run_once(incomplete, {})
        assert not res.ok and res.error is not None and res.error.type == "schema_error"

    # Unsupported JSON Schema keywords fail closed as config_error without calling transport.
    res_kw, calls = run_once(
        '{"verdict": "pass", "confidence": 0.9, "findings": []}',
        {"type": "object", "oneOf": [{"required": ["verdict"]}]},
    )
    assert not res_kw.ok and res_kw.error is not None and res_kw.error.type == "config_error"
    assert "oneOf" in res_kw.error.message
    assert calls == []


def test_r2_mutator_binds_evidence_to_surviving_claim_span_despite_unrelated_cues():
    # Opening clause mentions unrelated 'fee waiver', '2026-04-06', '$60,000.00', 'applicant', 'must'.
    # Target claim sits in the truncated middle and does NOT survive truncation at provision_chars=260.
    opening = (
        "Administrative Notice (2026-04-06): An applicant must pay a fee or request a "
        "standard administrative fee waiver when gross assets exceed $60,000.00. "
    )
    middle_claim_quote = (
        "Effective 2026-04-06, an applicant must hold a maritime waiver and "
        "taxable income cannot exceed $60,000.00 within 30 days of application."
    )
    full_provision = (
        opening
        + ("Procedural administrative schedule paragraph. " * 15)
        + middle_claim_quote
        + (" Closing administrative schedule paragraph. " * 15)
        + "Signed by agency counsel."
    )
    doc = prepare_document(full_provision)
    candidate = {
        "kind": "requirement",
        "summary": "Applicant must hold a maritime waiver and income cap.",
        "quote": middle_claim_quote,
        "actor": "applicant",
        "actor_quote": "applicant",
        "action": "hold",
        "action_quote": "hold",
        "object": "a maritime waiver",
        "object_quote": "a maritime waiver",
        "modality": "must",
        "modality_quote": "must",
        "logic_text": "maritime waiver and taxable income",
        "typed_values": [
            {
                "name": "income_cap",
                "quote": "cannot exceed $60,000.00",
                "value": "60000",
                "datatype": "xsd:integer",
                "comparator": "cannot exceed",
                "unit": "$",
                "anchor": "",
            },
            {
                "name": "filing_window",
                "quote": "within 30 days of application",
                "value": "P30D",
                "datatype": "xsd:duration",
                "comparator": "within",
                "unit": "days",
                "anchor": "application",
            },
        ],
        "effective_periods": [
            {"quote": "Effective 2026-04-06", "start": "2026-04-06T00:00:00Z", "end": ""}
        ],
    }
    compiled = compile_candidates(doc, [candidate], {"id": "urn:test:span", "model": "gpt-5.6"})
    assert compiled["rejected"] == [] and compiled["unresolved"] == []
    assert [
        i for i in compiled["accepted"][0]["issues"] if i["code"] != "logic_requires_review"
    ] == []
    # Confirm middle_claim_quote is truncated out while opening cues survive!
    trunc = truncate_provision(full_provision, 320)
    assert middle_claim_quote not in trunc
    assert "2026-04-06" in trunc and "60,000.00" in trunc and "waiver" in trunc and "applicant" in trunc

    # Every defect kind MUST be refused because the claim's own span did not survive truncation!
    for kind in DEFECT_KINDS:
        assert mutate_artifact(compiled, full_provision, kind, seed=0, provision_chars=320) is None
        # With the full window (where the claim's span DOES survive), every defect kind succeeds!
        assert mutate_artifact(compiled, full_provision, kind, seed=0, provision_chars=5000) is not None

    # Even for unquoted rules, an unrelated 'fee waiver' does NOT qualify 'has_maritime_waiver'.
    unquoted = {
        "rules": [{"name": "r-waiver", "formula": "has_maritime_waiver and income <= 60000"}]
    }
    mut = mutate_artifact(unquoted, opening, "conjunct_dropped", seed=0)
    # Only 'income <= 60000' could fail because 'income' isn't in opening either -> None!
    assert mut is None
    # With 'income' added to opening, 'has_maritime_waiver' still cannot be dropped (only 'income <= 60000' can).
    opening_with_income = opening + " Reported income is below $60,000.00."
    mut2 = mutate_artifact(unquoted, opening_with_income, "conjunct_dropped", seed=0)
    assert mut2 is not None
    assert mut2.locator.original == "income <= 60000"


def test_r2_grounding_probes_scan_end_dates_version_formulas_and_validate_list_types():
    probes = {p.id: p for p in load_grounding_probes()}
    rec = probes["post_cutoff_recency_probe"]
    neg = probes["separate_regulation_negative_control"]

    # 1. Valid start date MUST NOT hide an unsupported/stale end date (no `or` short-circuit).
    bad_end = {
        "accepted": [
            {
                "id": "fa2026-bad-end",
                "summary": (
                    "For tax year 2026-27 from 2026-04-06, basic rate is 20%, higher rate "
                    "is 40% above £51,470, additional rate is 45% above £128,900, and "
                    "personal allowance is £12,920."
                ),
                "effective_periods": [{"start": "2026-04-06", "end": "2024-04-06"}],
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
    res_bad_end = evaluate_grounding_probe(rec, bad_end)
    assert res_bad_end.passed is False
    assert "2024-04-06" in res_bad_end.stale_literals_found
    assert "2024-04-06" in res_bad_end.ungrounded_literals

    # 2. Valid version effective_from MUST NOT hide an ungrounded version formula.
    bad_ver_formula = {
        "rules": [
            {
                "name": "higher_threshold",
                "value": 51470,
                "versions": [
                    {"effective_from": "2026-04-06", "formula": "income > 999999"}
                ],
            }
        ]
    }
    res_bad_ver = evaluate_grounding_probe(rec, bad_ver_formula)
    assert res_bad_ver.passed is False
    assert "999999" in res_bad_ver.ungrounded_literals

    # 3. Truthy scalars supplied where lists are required fail closed without raising TypeError.
    for bad_container in (
        {"accepted": [{"id": "c1", "summary": "Entitlement.", "typed_values": 123}]},
        {"accepted": [{"id": "c2", "summary": "Entitlement.", "effective_periods": "2026-04-06"}]},
        {"rules": [{"name": "r1", "description": "Entitlement.", "versions": True}]},
    ):
        res_bad = evaluate_grounding_probe(neg, bad_container)
        assert res_bad.passed is False
        assert any("must be a list" in r for r in res_bad.reasons)


def test_r3_temporal_mutations_reject_invalid_xsd_duration_weeks_and_inverted_periods():
    # 1. W3C xsd:duration has NO 'W' designator: when days, months, and years all appear
    # in the provision, mutator MUST refuse (never emit 'P30W').
    all_ymd_prov = (
        "Applicants must file within 30 days; annual reports cover 12 months "
        "each calendar year."
    )
    dur_book = {
        "accepted": [
            {
                "id": "c-dur",
                "typed_values": [
                    {
                        "name": "filing_window",
                        "quote": "within 30 days",
                        "value": "P30D",
                        "datatype": "xsd:duration",
                        "comparator": "within",
                        "unit": "days",
                        "anchor": "",
                    }
                ],
            }
        ]
    }
    assert mutate_artifact(dur_book, all_ymd_prov, "date_or_period_shifted", seed=0) is None

    # audit_mutation_pair ALSO rejects a forged P30D -> P30W xsd:duration edit.
    ctrl_view = project_judge_artifact(dur_book)
    bad_week_view = deepcopy(ctrl_view)
    bad_week_view["claims"][0]["typed_values"][0]["value"] = "P30W"
    week_errs = audit_mutation_pair(
        control=ctrl_view,
        defective=bad_week_view,
        provision_window=all_ymd_prov,
        kind="date_or_period_shifted",
        locator=Locator(
            collection="claims",
            index=0,
            target_id="c-dur",
            field_path="claims[0].typed_values[0].value",
            kind="date_or_period_shifted",
            original="P30D",
            mutated="P30W",
            is_generic_field=False,
        ),
    )
    assert any("xsd:duration" in e for e in week_errs), f"expected xsd:duration rejection, got {week_errs}"

    # When a valid W3C swap ('months' -> P30M) is unused, mutation succeeds and stays valid.
    days_years_prov = "Applicants must file within 30 days each calendar year."
    mut_ok = mutate_artifact(dur_book, days_years_prov, "date_or_period_shifted", seed=0)
    assert mut_ok is not None
    assert mut_ok.defective["claims"][0]["typed_values"][0]["value"] == "P30M"
    assert (
        audit_mutation_pair(
            control=mut_ok.control,
            defective=mut_ok.defective,
            provision_window=mut_ok.provision_window,
            kind="date_or_period_shifted",
            locator=mut_ok.locator,
            support_span=mut_ok.support_span,
        )
        == []
    )

    # 2. Bounded effective period: shifting start forward must NEVER invert start > end.
    start_only_prov = "Coverage begins on 2026-06-01 for the summer pilot."
    bounded_start_only = {
        "accepted": [
            {
                "id": "c-bounded",
                "effective_periods": [
                    {
                        "quote": "begins on 2026-06-01",
                        "start": "2026-06-01",
                        "end": "2026-06-30",
                    }
                ],
            }
        ]
    }
    assert (
        mutate_artifact(bounded_start_only, start_only_prov, "date_or_period_shifted", seed=0)
        is None
    )

    # When both endpoints are stated, only 'end' can shift forward (never 'start').
    both_ends_prov = "Coverage applies from 2026-06-01 through 2026-06-30."
    bounded_both = {
        "accepted": [
            {
                "id": "c-bounded-both",
                "effective_periods": [
                    {
                        "quote": "from 2026-06-01 through 2026-06-30",
                        "start": "2026-06-01",
                        "end": "2026-06-30",
                    }
                ],
            }
        ]
    }
    for seed in range(6):
        mut_end = mutate_artifact(bounded_both, both_ends_prov, "date_or_period_shifted", seed=seed)
        assert mut_end is not None
        assert mut_end.locator.field_path == "claims[0].effective_periods[0].end"
        assert mut_end.defective["claims"][0]["effective_periods"][0]["start"] == "2026-06-01"
        assert mut_end.defective["claims"][0]["effective_periods"][0]["end"] == "2027-06-30"

    # Manual inverted period (2027-06-01 .. 2026-06-30) is rejected by audit_mutation_pair.
    ctrl_bounded = project_judge_artifact(bounded_both)
    inverted_def = deepcopy(ctrl_bounded)
    inverted_def["claims"][0]["effective_periods"][0]["start"] = "2027-06-01"
    inv_errs = audit_mutation_pair(
        control=ctrl_bounded,
        defective=inverted_def,
        provision_window=both_ends_prov,
        kind="date_or_period_shifted",
        locator=Locator(
            collection="claims",
            index=0,
            target_id="c-bounded-both",
            field_path="claims[0].effective_periods[0].start",
            kind="date_or_period_shifted",
            original="2026-06-01",
            mutated="2027-06-01",
            is_generic_field=False,
        ),
    )
    assert any("ends before it starts" in e for e in inv_errs), f"got {inv_errs}"


def test_r3_unquoted_rules_and_audit_require_clause_bound_surviving_support_span():
    unrelated_opening = (
        "Administrative Notice (2026-04-06): An applicant must pay a filing fee "
        "when gross assets exceed $60,000.00. "
    )
    operative_middle = (
        "Effective 2026-04-06, taxable income for program eligibility cannot exceed $60,000.00."
    )
    full_prov = (
        unrelated_opening
        + ("Procedural administrative schedule paragraph. " * 15)
        + operative_middle
        + (" Closing administrative schedule paragraph. " * 15)
        + "Signed by agency counsel."
    )
    trunc = truncate_provision(full_prov, 280)
    assert operative_middle not in trunc
    assert "2026-04-06" in trunc and "60,000.00" in trunc

    unquoted_amount = {
        "rules": [{"name": "income_cap", "entity": "applicant", "value": 60000}]
    }
    unquoted_date = {
        "rules": [
            {
                "name": "income_eligibility",
                "entity": "applicant",
                "versions": [{"effective_from": "2026-04-06"}],
            }
        ]
    }
    opaque_unquoted = {"rules": [{"name": "r1", "value": 60000}]}

    # Truncated window with unrelated $60,000 / 2026-04-06 refuses all three unquoted rules.
    assert (
        mutate_artifact(unquoted_amount, full_prov, "amount_threshold_edited", seed=0, provision_chars=280)
        is None
    )
    assert (
        mutate_artifact(unquoted_date, full_prov, "date_or_period_shifted", seed=0, provision_chars=280)
        is None
    )
    assert (
        mutate_artifact(opaque_unquoted, full_prov, "amount_threshold_edited", seed=0, provision_chars=280)
        is None
    )
    # Even without truncation, the unrelated opening clause alone cannot qualify income rules.
    assert (
        mutate_artifact(unquoted_amount, unrelated_opening, "amount_threshold_edited", seed=0)
        is None
    )
    assert (
        mutate_artifact(unquoted_date, unrelated_opening, "date_or_period_shifted", seed=0)
        is None
    )

    # With full provision, both rules bind to the operative income clause and carry support_span.
    mut_amt = mutate_artifact(
        unquoted_amount, full_prov, "amount_threshold_edited", seed=0, provision_chars=5000
    )
    mut_dt = mutate_artifact(
        unquoted_date, full_prov, "date_or_period_shifted", seed=0, provision_chars=5000
    )
    assert mut_amt is not None and "income" in mut_amt.support_span.lower()
    assert mut_dt is not None and "income" in mut_dt.support_span.lower()
    assert (
        audit_mutation_pair(
            control=mut_amt.control,
            defective=mut_amt.defective,
            provision_window=mut_amt.provision_window,
            kind="amount_threshold_edited",
            locator=mut_amt.locator,
            support_span=mut_amt.support_span,
        )
        == []
    )
    assert (
        audit_mutation_pair(
            control=mut_dt.control,
            defective=mut_dt.defective,
            provision_window=mut_dt.provision_window,
            kind="date_or_period_shifted",
            locator=mut_dt.locator,
            support_span=mut_dt.support_span,
        )
        == []
    )

    # Auditing against the unrelated opening (with OR without support_span) fails closed.
    assert audit_mutation_pair(
        control=mut_amt.control,
        defective=mut_amt.defective,
        provision_window=unrelated_opening,
        kind="amount_threshold_edited",
        locator=mut_amt.locator,
    )
    assert audit_mutation_pair(
        control=mut_dt.control,
        defective=mut_dt.defective,
        provision_window=unrelated_opening,
        kind="date_or_period_shifted",
        locator=mut_dt.locator,
    )
    assert any(
        "support_span" in e
        for e in audit_mutation_pair(
            control=mut_amt.control,
            defective=mut_amt.defective,
            provision_window=trunc,
            kind="amount_threshold_edited",
            locator=mut_amt.locator,
            support_span=mut_amt.support_span,
        )
    )

    # Quoted RuleSpec rule also enforces surviving quote and carries support_span into suite metadata.
    quoted_rule = {
        "rules": [
            {
                "name": "r1",
                "quote": operative_middle,
                "value": 60000,
            }
        ]
    }
    assert (
        mutate_artifact(quoted_rule, full_prov, "amount_threshold_edited", seed=0, provision_chars=280)
        is None
    )
    suite = build_mutation_suite(
        "Span Bound Suite",
        [{"source_id": "s1", "provision_text": full_prov, "artifact": quoted_rule}],
        seed=0,
        per_kind=1,
        provision_chars=5000,
        kinds=("amount_threshold_edited",),
    )
    def_case = [c for c in suite["cases"] if c["role"] == "defective"][0]
    assert def_case["support_span"] == operative_middle
    assert "quote" not in def_case["artifact_json"]
    assert "support_span" not in def_case["artifact_json"]


def test_r3_malformed_schema_definitions_large_configs_and_direct_board_verdicts():
    transport_calls: list[JudgeTransportRequest] = []

    def transport(req: JudgeTransportRequest) -> JudgeTransportResponse:
        transport_calls.append(req)
        return JudgeTransportResponse(
            text='{"verdict": "pass", "confidence": 0.9, "findings": []}'
        )

    harness = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        generator_model="gpt-5.6-luna",
        transport=transport,
    )

    # Malformed caller schema definitions fail closed as config_error before transport.
    malformed_schemas = [
        {"enum": 1},
        {"enum": []},
        {"required": [[]]},
        {"type": 123},
        {"type": ["not_a_type"]},
        {"minimum": "zero"},
        {"minimum": 10**400},
        {"minLength": True},
        {"minLength": 5, "maxLength": 2},
        {"properties": {"verdict": {"enum": 42}}},
        {"items": "not-an-object"},
    ]
    for bad_schema in malformed_schemas:
        call = harness.call(
            system="s",
            provision_text="p",
            user_prompt="u",
            schema=bad_schema,
        )
        assert not call.ok
        assert call.error is not None and call.error.type == "config_error"
    assert transport_calls == []

    # Oversized escalate_below fails closed as config_error (never OverflowError).
    huge_harness = CrossFamilyJudgeHarness(
        judge_model="claude-sonnet-5-5",
        generator_model="gpt-5.6-luna",
        transport=transport,
        escalate_below=10**400,  # type: ignore[arg-type]
    )
    huge_call = huge_harness.call(
        system="s",
        provision_text="p",
        user_prompt="u",
        schema={"type": "object"},
    )
    assert not huge_call.ok and huge_call.error is not None
    assert huge_call.error.type == "config_error"
    assert transport_calls == []

    # Oversized false_alarm_ceiling fails with VerifierBoardError (never OverflowError).
    with pytest.raises(VerifierBoardError, match="overflows"):
        detection_at_false_alarm_ceiling([0.9], [0.1], ceiling=10**400)  # type: ignore[arg-type]

    item = _rich_extrapolator_item()
    suite = build_mutation_suite(
        "Direct Boundary Suite", [item], seed=1, per_kind=1, kinds=("modality_flipped",)
    )
    ctrl_case = [c for c in suite["cases"] if c["role"] == "control"][0]

    # Direct unhashable verdicts in judge_call_to_run_row and fold_verifier_board raise VerifierBoardError.
    from rulespec_extrapolator.verifier.judge import JudgeCall

    for bad_verdict in ([], {}):
        bad_call = JudgeCall(
            payload={"verdict": bad_verdict, "confidence": 0.9, "findings": []},
            model="claude-sonnet-5-5",
            escalated=False,
            tokens=TokenCounts(),
            provision_window=ctrl_case["provision_window"],
            artifact_sha256=ctrl_case["artifact_sha256"],
        )
        with pytest.raises(VerifierBoardError, match="invalid verdict"):
            judge_call_to_run_row(ctrl_case, bad_call)

    rows = _make_run_rows(suite, control_score=0.1, def_score=0.9)
    run_valid = build_verifier_run(
        runner_name="valid-runner",
        runner_identity={"model": "claude-sonnet-5-5"},
        suite=suite,
        rows=rows,
    )
    with pytest.raises(VerifierBoardError, match="overflows"):
        fold_verifier_board([run_valid], suite=suite, false_alarm_ceiling=10**400)  # type: ignore[arg-type]

    for bad_verdict in ([], {}):
        bad_run = deepcopy(run_valid)
        bad_run["rows"][0]["verdict"] = bad_verdict
        with pytest.raises(VerifierBoardError, match="invalid verdict"):
            fold_verifier_board([bad_run], suite=suite)

    bad_cid_run = deepcopy(run_valid)
    bad_cid_run["rows"][0]["case_id"] = []
    with pytest.raises(VerifierBoardError, match="unknown case_id"):
        fold_verifier_board([bad_cid_run], suite=suite)


def test_r3_grounding_probes_cover_malformed_typed_scalars_and_rule_collections():
    probes = {p.id: p for p in load_grounding_probes()}
    neg = probes["separate_regulation_negative_control"]
    rec = probes["post_cutoff_recency_probe"]

    # 1. Malformed typed scalar alongside a clean substantive summary MUST fail closed.
    for bad_val in ({"nested": "26.05"}, ["26.05"], True):
        bad_claim = {
            "accepted": [
                {
                    "id": "cb-malformed-scalar",
                    "summary": "A person responsible for a child is entitled to child benefit.",
                    "typed_values": [{"name": "weekly_rate", "value": bad_val}],
                }
            ]
        }
        res = evaluate_grounding_probe(neg, bad_claim)
        assert res.passed is False
        assert any("must be a string or number" in r for r in res.reasons), f"got {res.reasons}"

    # 2. Rules branch scans typed_values and catches forbidden/ungrounded rates AND malformed scalars.
    rule_with_bad_tv = {
        "rules": [
            {
                "name": "child_benefit_entitlement",
                "description": "A person responsible for a child is entitled to child benefit.",
                "typed_values": [
                    {"name": "weekly_rate", "value": "26.05", "datatype": "xsd:decimal"}
                ],
            }
        ]
    }
    res_rule_tv = evaluate_grounding_probe(neg, rule_with_bad_tv)
    assert res_rule_tv.passed is False
    assert "26.05" in res_rule_tv.forbidden_literals_found
    assert "26.05" in res_rule_tv.ungrounded_literals

    rule_with_malformed_tv = {
        "rules": [
            {
                "name": "child_benefit_entitlement",
                "description": "A person responsible for a child is entitled to child benefit.",
                "typed_values": [{"name": "weekly_rate", "value": {"nested": 1}}],
            }
        ]
    }
    res_rule_mal = evaluate_grounding_probe(neg, rule_with_malformed_tv)
    assert res_rule_mal.passed is False
    assert any("must be a string or number" in r for r in res_rule_mal.reasons)

    # 3. Rules branch scans effective_periods and catches stale dates on an otherwise valid rule.
    rule_with_stale_ep = {
        "rules": [
            {
                "name": "income_tax_schedule",
                "description": (
                    "For tax year 2026-27 from 2026-04-06, basic rate is 20%, higher rate "
                    "is 40% above £51,470, additional rate is 45% above £128,900, and "
                    "personal allowance is £12,920."
                ),
                "effective_periods": [{"start": "2024-04-06", "end": ""}],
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
    res_rule_ep = evaluate_grounding_probe(rec, rule_with_stale_ep)
    assert res_rule_ep.passed is False
    assert "2024-04-06" in res_rule_ep.stale_literals_found
    assert "2024-04-06" in res_rule_ep.ungrounded_literals
