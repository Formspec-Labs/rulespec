//! Integration tests for strict JSON admission, wire guards, and offline bundles.
// Rust guideline compliant 2026-02-21

use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use rkaf_runtime::admission::{
    build_offline_bundle, canonical_json_bytes, load_offline_bundle, parse_test_case_bytes,
    verify_offline_bundle,
};
use rkaf_runtime::{Graph, Runtime, RuntimeError};
use serde_json::{json, Value};

fn behavior_dir() -> PathBuf {
    let mut path = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    path.push("../../fixtures/behavior");
    path
}

#[test]
fn every_behavior_fixture_passes_strict_raw_json_admission() {
    let mut paths: Vec<PathBuf> = fs::read_dir(behavior_dir())
        .expect("read fixtures/behavior")
        .map(|entry| entry.expect("dir entry").path())
        .filter(|path| path.extension().and_then(|s| s.to_str()) == Some("jsonld"))
        .collect();
    paths.sort();
    assert!(!paths.is_empty(), "expected behavior fixtures");

    for path in paths {
        let raw = fs::read(&path).unwrap_or_else(|e| panic!("read {}: {e}", path.display()));
        let parsed = parse_test_case_bytes(&raw)
            .unwrap_or_else(|e| panic!("strict admission failed for {}: {e}", path.display()));
        let text = std::str::from_utf8(&raw).expect("fixture UTF-8");
        let expected_err = parsed
            .get("rkaf:expectedRuntimeError")
            .and_then(Value::as_str);
        match (Runtime::evaluate_and_check_json(text), expected_err) {
            (Ok(_), None) => {}
            (Err(err), Some(want)) => assert_eq!(
                err.iri_tag(),
                want,
                "fixture {} mismatch: {err}",
                path.display()
            ),
            (other, expected) => panic!(
                "fixture {} unexpected outcome: result={other:?}, expected_err={expected:?}",
                path.display()
            ),
        }
    }
}

#[test]
fn runtime_evaluate_json_rejects_duplicate_keys_before_value_parsing() {
    let duplicate_raw = r#"{
        "@type": "rkaf:BehaviorTestCase",
        "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
        "rkaf:cascadeSeed": "A",
        "rkaf:cascadeSeed": "B",
        "rkaf:input": { "@graph": [{ "@id": "A", "@type": "rkaf:Assertion" }] }
    }"#;
    let err = Runtime::evaluate_json(duplicate_raw).unwrap_err();
    assert!(
        matches!(err, RuntimeError::Parse(ref msg) if msg.contains("duplicate JSON key")),
        "expected duplicate key refusal, got {err:?}"
    );

    let nested_duplicate = r#"{
        "@type": "rkaf:BehaviorTestCase",
        "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
        "rkaf:cascadeSeed": "A",
        "rkaf:input": {
            "@graph": [{
                "@id": "A",
                "@type": "rkaf:Assertion",
                "rkaf:usageEligibility": "rkaf:officialUse",
                "rkaf:usageEligibility": "rkaf:notEligible"
            }]
        }
    }"#;
    let err = Runtime::evaluate_json(nested_duplicate).unwrap_err();
    assert!(
        matches!(err, RuntimeError::Parse(ref msg) if msg.contains("duplicate JSON key")),
        "expected nested duplicate key refusal, got {err:?}"
    );
}

#[test]
fn runtime_evaluate_value_fails_closed_on_reserved_unimplemented_fields_even_null() {
    let fixture = json!({
        "@type": "rkaf:BehaviorTestCase",
        "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
        "rkaf:cascadeSeed": "A",
        "assessment_date": Value::Null,
        "rkaf:input": { "@graph": [{ "@id": "A", "@type": "rkaf:Assertion" }] }
    });
    let err = Runtime::evaluate(&fixture).unwrap_err();
    assert!(
        matches!(err, RuntimeError::Parse(ref msg) if msg.contains("assessment_date")),
        "expected reserved wire field refusal, got {err:?}"
    );

    let nested_null = json!({
        "@type": "rkaf:BehaviorTestCase",
        "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
        "rkaf:cascadeSeed": "A",
        "rkaf:input": {
            "@graph": [{
                "@id": "A",
                "@type": "rkaf:Assertion",
                "rkaf:knowledgeTime": Value::Null
            }]
        }
    });
    let err = Runtime::evaluate(&nested_null).unwrap_err();
    assert!(
        matches!(err, RuntimeError::Parse(ref msg) if msg.contains("knowledgeTime")),
        "expected nested reserved wire field refusal, got {err:?}"
    );
}

#[test]
fn offline_bundle_verifies_real_policy_fixture_and_catches_tampering() {
    let fixture_raw = include_str!("../../../fixtures/behavior/point-in-time-filing-date.jsonld");
    let fixture_doc: Value = serde_json::from_str(fixture_raw).expect("parse fixture");
    let input_json = serde_json::to_string(&fixture_doc["rkaf:input"]).expect("serialize input");

    let sources = BTreeMap::from([("filing-date-policy".to_owned(), input_json)]);
    let bundle = build_offline_bundle("filing-date-policy", &sources).expect("build bundle");
    let bundle_json = String::from_utf8(canonical_json_bytes(&bundle).expect("canonical"))
        .expect("utf8 bundle");

    let verified = load_offline_bundle(&bundle_json, &bundle.manifest_sha256)
        .expect("verify real policy bundle offline");
    let graph = Graph::from_payload(verified.artifact()).expect("index verified artifact");
    assert!(graph.len() >= 5, "expected policy graph nodes");

    // Wrong external pin fails closed.
    assert!(verify_offline_bundle(&bundle, &"f".repeat(64)).is_err());

    // Duplicate key injected into bundle JSON fails closed before Value parsing.
    let dup_bundle = bundle_json.replacen(
        "\"manifest_sha256\":",
        "\"manifest_sha256\":\"0000\",\"manifest_sha256\":",
        1,
    );
    assert!(load_offline_bundle(&dup_bundle, &bundle.manifest_sha256).is_err());
}

#[test]
fn real_position_selector_fixture_passes_strict_raw_admission() {
    let pos_fixture_raw =
        include_str!("../../../fixtures/sourcefragment-position-selector-positive.jsonld");
    let pos_doc: Value = serde_json::from_str(pos_fixture_raw).expect("parse positive fixture");
    let wrapped = json!({
        "@type": "rkaf:BehaviorTestCase",
        "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
        "rkaf:cascadeSeed": "urn:rkaf:fixture:sf-pos:fragment",
        "rkaf:input": pos_doc
    });
    let wrapped_bytes = serde_json::to_vec(&wrapped).expect("serialize wrapped fixture");
    parse_test_case_bytes(&wrapped_bytes)
        .expect("schema-valid oa:TextPositionSelector with rkaf:coordinateSystem must pass");
}

#[test]
fn unknown_cascade_context_key_returns_malformed_test_case_across_raw_and_value_apis() {
    let fixture_val = json!({
        "@type": "rkaf:BehaviorTestCase",
        "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
        "rkaf:cascadeSeed": "A",
        "cascadeContext": {
            "operation": "add-end",
            "targetCitation": "40 CFR 60",
            "unexpectedContextKey": true
        },
        "rkaf:input": { "@graph": [{ "@id": "A", "@type": "rkaf:Assertion" }] }
    });
    let fixture_raw = serde_json::to_string(&fixture_val).expect("serialize fixture");

    let raw_parse_err = parse_test_case_bytes(fixture_raw.as_bytes()).unwrap_err();
    let raw_eval_err = Runtime::evaluate_json(&fixture_raw).unwrap_err();
    let value_eval_err = Runtime::evaluate(&fixture_val).unwrap_err();

    for (label, err) in [
        ("parse_test_case_bytes", raw_parse_err),
        ("Runtime::evaluate_json", raw_eval_err),
        ("Runtime::evaluate", value_eval_err),
    ] {
        assert!(
            matches!(err, RuntimeError::MalformedTestCase(ref m) if m.contains("unexpectedContextKey")),
            "{label} must emit MalformedTestCase for unknown cascadeContext key, got {err:?}"
        );
        assert_eq!(err.iri_tag(), "rkaf:MalformedTestCase", "{label} tag mismatch");
    }
}

#[test]
fn null_and_wrong_type_effective_period_references_fail_closed_across_raw_and_value_apis() {
    let null_ref_val = json!({
        "@type": "rkaf:BehaviorTestCase",
        "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
        "rkaf:cascadeSeed": "sec-2015",
        "rkaf:cascadeAsOf": "2026-06-01T00:00:00Z",
        "cascadeContext": { "operation": "add-end" },
        "rkaf:input": {
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Artifact",
                    "rkaf:hasRegulatoryIdentifier": "urn:rkaf:us:usc:7:2015"
                },
                {
                    "@id": "child-null-ref",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 U.S.C. § 2015(d)(2)(A)",
                    "rkaf:derivedFromFragment": "sec-2015",
                    "rkaf:hasEffectivePeriod": Value::Null
                }
            ]
        }
    });
    let wrong_type_val = json!({
        "@type": "rkaf:BehaviorTestCase",
        "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
        "rkaf:cascadeSeed": "sec-2015",
        "rkaf:cascadeAsOf": "2026-06-01T00:00:00Z",
        "cascadeContext": { "operation": "add-end" },
        "rkaf:input": {
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Artifact",
                    "rkaf:hasRegulatoryIdentifier": "urn:rkaf:us:usc:7:2015"
                },
                {
                    "@id": "child-wrong-target",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 U.S.C. § 2015(d)(2)(A)",
                    "rkaf:derivedFromFragment": "sec-2015",
                    "rkaf:hasEffectivePeriod": "assertion-carrying-dates"
                },
                {
                    "@id": "assertion-carrying-dates",
                    "@type": "rkaf:Assertion",
                    "rkaf:effectivePeriodStart": "2026-01-01T00:00:00Z",
                    "rkaf:effectivePeriodEnd": "2026-12-31T23:59:59Z"
                }
            ]
        }
    });

    for (label, fixture_val, expected_substr) in [
        ("null_ref", &null_ref_val, "hasEffectivePeriod"),
        ("wrong_target_type", &wrong_type_val, "rkaf:EffectivePeriod"),
    ] {
        let fixture_raw = serde_json::to_string(fixture_val).expect("serialize fixture");
        let raw_err = Runtime::evaluate_json(&fixture_raw).unwrap_err();
        let val_err = Runtime::evaluate(fixture_val).unwrap_err();
        for (entry, err) in [("evaluate_json", raw_err), ("evaluate", val_err)] {
            assert!(
                matches!(err, RuntimeError::MalformedTestCase(ref m) if m.contains(expected_substr)),
                "{label}/{entry}: expected MalformedTestCase containing {expected_substr:?}, got {err:?}"
            );
            assert_eq!(err.iri_tag(), "rkaf:MalformedTestCase", "{label}/{entry}");
        }
    }
}
