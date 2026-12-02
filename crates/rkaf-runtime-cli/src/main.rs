//! `rkaf-behavior-validate` — Rulespec Layer 5 conformance CLI.
//!
//! Validates `BehaviorTestCase` fixtures against the 5 behavioral contracts
//! in `spec/rkaf-behavior.md`. The conformance reporter shells out to this
//! binary; partner conformance suites can also invoke it directly.
//!
//! Exit codes:
//!   0  every fixture passed (computed output == declared expectedOutput)
//!   1  one or more fixtures failed
//!   2  setup error (file missing, parse failure, malformed test case)

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]
// Rust guideline compliant 2026-02-21

use clap::Parser;
use rkaf_runtime::{admission, Runtime, RuntimeError};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

#[derive(Parser, Debug)]
#[command(
    name = "rkaf-behavior-validate",
    version,
    about = "Validate Rulespec BehaviorTestCase fixtures against Layer 5 contracts",
    long_about = "Reads one or more JSON-LD BehaviorTestCase files and asserts that running each \
through the rkaf-runtime contract dispatcher produces output matching the declared \
rkaf:expectedOutput. Use --evaluate CASE to print the computed JSON verdict for one case.\n\
\n\
Exit codes:\n  \
0  all fixtures match expected output\n  \
1  at least one fixture diverged\n  \
2  setup/parse error"
)]
struct Cli {
    /// Emit a machine-readable JSON envelope on stdout. Default is human table.
    #[arg(long)]
    json: bool,

    /// Print the computed JSON verdict for one case, without an expected answer.
    #[arg(long, value_name = "CASE", conflicts_with_all = ["fixtures", "json"])]
    evaluate: Option<PathBuf>,

    /// Behavior fixture paths to validate.
    #[arg(required_unless_present = "evaluate")]
    fixtures: Vec<PathBuf>,
}

#[derive(Debug)]
struct FixtureVerdict {
    name: String,
    result: String,
    diagnostic: Option<String>,
}

fn read_case(path: &Path) -> Result<Value, String> {
    let bytes = std::fs::read(path).map_err(|e| format!("read {}: {e}", path.display()))?;
    admission::parse_test_case_bytes(&bytes).map_err(|e| format!("parse {}: {e}", path.display()))
}

fn check_expected_runtime_error(
    name: String,
    err: RuntimeError,
    expected_runtime_error: Option<&str>,
) -> FixtureVerdict {
    match expected_runtime_error {
        Some(expected_err) => {
            let actual_tag = err.iri_tag();
            if actual_tag == expected_err {
                FixtureVerdict {
                    name,
                    result: "pass".into(),
                    diagnostic: Some(format!("expected runtime error matched: {err}")),
                }
            } else {
                FixtureVerdict {
                    name,
                    result: "fail".into(),
                    diagnostic: Some(format!(
                        "expected runtime error {expected_err:?}, got {actual_tag:?}: {err}"
                    )),
                }
            }
        }
        None => FixtureVerdict {
            name,
            result: "error".into(),
            diagnostic: Some(format!("{err}")),
        },
    }
}

fn evaluate_one(path: &PathBuf) -> FixtureVerdict {
    let name = path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("<unknown>")
        .to_owned();
    let bytes = match std::fs::read(path) {
        Ok(bytes) => bytes,
        Err(e) => {
            return FixtureVerdict {
                name,
                result: "error".into(),
                diagnostic: Some(format!("read {}: {e}", path.display())),
            };
        }
    };
    let tc = match admission::parse_test_case_bytes(&bytes) {
        Ok(value) => value,
        // Preserve structured MalformedTestCase errors (e.g., invalid cascadeContext)
        // so negative behavior fixtures declaring `rkaf:expectedRuntimeError` match
        // identically across library and CLI paths.
        Err(err @ RuntimeError::MalformedTestCase(_)) => {
            let expected_runtime_error = admission::parse_json_value_bytes(&bytes)
                .ok()
                .and_then(|val| {
                    val.get("rkaf:expectedRuntimeError")
                        .and_then(Value::as_str)
                        .map(str::to_owned)
                });
            return check_expected_runtime_error(name, err, expected_runtime_error.as_deref());
        }
        Err(err) => {
            return FixtureVerdict {
                name,
                result: "error".into(),
                diagnostic: Some(format!("parse {}: {err}", path.display())),
            };
        }
    };
    // Plan 7e.3 — a fixture MAY declare `rkaf:expectedRuntimeError` to assert
    // the runtime raises a specific structural error (e.g. MalformedTestCase
    // on a dangling IRI). Used for strict-error parity tests where the
    // contract refuses to compute a verdict at all.
    let expected_runtime_error: Option<&str> =
        tc.get("rkaf:expectedRuntimeError").and_then(Value::as_str);

    match (Runtime::evaluate_and_check(&tc), expected_runtime_error) {
        (Ok(_), None) => FixtureVerdict {
            name,
            result: "pass".into(),
            diagnostic: None,
        },
        (Ok(_), Some(expected_err)) => FixtureVerdict {
            name,
            result: "fail".into(),
            diagnostic: Some(format!(
                "expected runtime error {expected_err:?}, got Ok verdict"
            )),
        },
        // OutputMismatch precedence is deliberate: a fixture declaring
        // `rkaf:expectedRuntimeError = "rkaf:OutputMismatch"` is therefore
        // unreachable. OutputMismatch is always treated as an unexpected
        // runtime surprise — fixtures use `rkaf:expectedOutput` for the
        // success path; there is no use case for asserting a mismatch.
        (Err(RuntimeError::OutputMismatch { expected, actual }), _) => FixtureVerdict {
            name,
            result: "fail".into(),
            diagnostic: Some(format!(
                "OutputMismatch:\n  expected: {}\n  actual:   {}",
                serde_json::to_string(&expected).unwrap_or_default(),
                serde_json::to_string(&actual).unwrap_or_default()
            )),
        },
        (Err(other), expected) => check_expected_runtime_error(name, other, expected),
    }
}

fn main() -> ExitCode {
    let cli = Cli::parse();
    if let Some(path) = cli.evaluate {
        return match read_case(&path)
            .and_then(|case| Runtime::evaluate(&case).map_err(|err| err.to_string()))
        {
            Ok(verdict) => {
                println!("{}", verdict.output);
                ExitCode::SUCCESS
            }
            Err(diagnostic) => {
                eprintln!("{diagnostic}");
                ExitCode::from(2)
            }
        };
    }
    let verdicts: Vec<FixtureVerdict> = cli.fixtures.iter().map(evaluate_one).collect();

    if cli.json {
        let payload = json!({
            "fixtures": verdicts.iter().map(|v| {
                json!({
                    "name": v.name,
                    "result": v.result,
                    "diagnostic": v.diagnostic,
                })
            }).collect::<Vec<_>>(),
        });
        println!("{}", serde_json::to_string(&payload).unwrap());
    } else {
        for v in &verdicts {
            print!("  [{}] {}", v.result.to_uppercase(), v.name);
            if let Some(d) = &v.diagnostic {
                print!("\n    {d}");
            }
            println!();
        }
        let pass = verdicts.iter().filter(|v| v.result == "pass").count();
        println!("\n{pass}/{} fixtures pass", verdicts.len());
    }

    let any_error = verdicts.iter().any(|v| v.result == "error");
    let any_fail = verdicts.iter().any(|v| v.result == "fail");
    if any_error {
        ExitCode::from(2)
    } else if any_fail {
        ExitCode::from(1)
    } else {
        ExitCode::SUCCESS
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn write_temp(name: &str, body: &[u8]) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let path = std::env::temp_dir().join(format!(
            "rkaf-behavior-validate-{name}-{}-{nanos}.jsonld",
            std::process::id()
        ));
        std::fs::write(&path, body).expect("write temp fixture");
        path
    }

    #[test]
    fn cli_admission_rejects_duplicate_unknown_and_reserved_fields() {
        for (label, body, expected_substr) in [
            (
                "dup",
                br#"{"@type":"rkaf:BehaviorTestCase","rkaf:behaviorContract":"rkaf:CascadeClosureV1","rkaf:cascadeSeed":"A","rkaf:cascadeSeed":"B","rkaf:input":{"@graph":[]}}"#.as_slice(),
                "duplicate JSON key",
            ),
            (
                "unknown",
                br#"{"@type":"rkaf:BehaviorTestCase","rkaf:behaviorContract":"rkaf:CascadeClosureV1","rkaf:cascadeSeed":"A","rkaf:input":{"@graph":[]},"unknownField":1}"#.as_slice(),
                "unknownField",
            ),
            (
                "reserved-null",
                br#"{"@type":"rkaf:BehaviorTestCase","rkaf:behaviorContract":"rkaf:CascadeClosureV1","rkaf:cascadeSeed":"A","assessment_date":null,"rkaf:input":{"@graph":[]}}"#.as_slice(),
                "assessment_date",
            ),
        ] {
            let path = write_temp(label, body);
            let verdict = evaluate_one(&path);
            let _ = std::fs::remove_file(&path);
            assert_eq!(verdict.result, "error", "case={label}");
            let diag = verdict.diagnostic.unwrap_or_default();
            assert!(
                diag.contains(expected_substr),
                "case={label} expected {expected_substr:?} in {diag:?}"
            );
        }
    }

    #[test]
    fn cli_matches_expected_runtime_error_for_malformed_cascade_context() {
        let with_expected = br#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
            "rkaf:cascadeSeed": "A",
            "cascadeContext": { "operation": "add-end", "unexpectedContextKey": true },
            "rkaf:expectedRuntimeError": "rkaf:MalformedTestCase",
            "rkaf:input": { "@graph": [{ "@id": "A", "@type": "rkaf:Assertion" }] }
        }"#;
        let path_match = write_temp("ctx-expected-match", with_expected);
        let verdict_match = evaluate_one(&path_match);
        let _ = std::fs::remove_file(&path_match);
        assert_eq!(verdict_match.result, "pass", "verdict={verdict_match:?}");
        assert!(
            verdict_match
                .diagnostic
                .as_deref()
                .unwrap_or("")
                .contains("unexpectedContextKey"),
            "diagnostic={:?}",
            verdict_match.diagnostic
        );

        let wrong_expected = br#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
            "rkaf:cascadeSeed": "A",
            "cascadeContext": { "operation": "add-end", "unexpectedContextKey": true },
            "rkaf:expectedRuntimeError": "rkaf:MissingNode",
            "rkaf:input": { "@graph": [{ "@id": "A", "@type": "rkaf:Assertion" }] }
        }"#;
        let path_mismatch = write_temp("ctx-expected-mismatch", wrong_expected);
        let verdict_mismatch = evaluate_one(&path_mismatch);
        let _ = std::fs::remove_file(&path_mismatch);
        assert_eq!(
            verdict_mismatch.result, "fail",
            "verdict={verdict_mismatch:?}"
        );

        let without_expected = br#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
            "rkaf:cascadeSeed": "A",
            "cascadeContext": { "operation": "add-end", "unexpectedContextKey": true },
            "rkaf:input": { "@graph": [{ "@id": "A", "@type": "rkaf:Assertion" }] }
        }"#;
        let path_err = write_temp("ctx-no-expected", without_expected);
        let verdict_err = evaluate_one(&path_err);
        let _ = std::fs::remove_file(&path_err);
        assert_eq!(verdict_err.result, "error", "verdict={verdict_err:?}");
    }
}
