//! Rulespec Layer 5 behavioral runtime.
//!
//! Implements the 5 behavioral contracts specified in `spec/rkaf-behavior.md`:
//! the UsageEligibility reducer, CascadeClosureV1, the 10 bridge contract
//! rules, PointInTimeException evaluation, and concept resolution with
//! RegistryConflict detection.
//!
//! The entry point is [`Runtime::evaluate`], which consumes a
//! `BehaviorTestCase` (JSON-LD wrapper with `behaviorContract`, `input`, and
//! `expectedOutput` fields) and returns a [`Verdict`] either matching the
//! declared expected output or carrying a diagnostic.
//!
//! This crate is the reference L4 conformance gate. Partner runtimes MUST
//! produce identical outputs on the corpus under `fixtures/behavior/`.

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]

pub mod admission;
pub mod bridge;
pub mod cascade;
pub mod citation_scope;
pub mod concept;
pub mod consumer;
pub mod errors;
pub mod graph;
pub mod pit;
pub mod reducer;
pub mod runtime;
pub mod stale;
pub mod temporal;
pub mod verdict;

#[doc(inline)]
pub use admission::{
    load_offline_bundle, parse_json, parse_test_case, runtime_identity, validate_json,
    verify_offline_bundle, RuntimeIdentity, VerifiedBundle,
};
#[doc(inline)]
pub use cascade::CascadeScope;
#[doc(inline)]
pub use citation_scope::{
    is_ancestor, normalize_citation, op_affects_citation, parse_citation, AmendmentOperation,
    ParsedCitation,
};
pub use errors::RuntimeError;
pub use graph::Graph;
pub use runtime::Runtime;
pub use verdict::Verdict;
