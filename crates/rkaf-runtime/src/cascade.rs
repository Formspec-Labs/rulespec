//! CascadeClosureV1 — spec/rkaf-behavior.md §2.
//!
//! Inverse-edge BFS over the 10 cascade-edge predicates from a seed `@id`.
//! The seed itself is included in `affectedSet`. Trigger edges
//! (`supersedesAssertion`, `supersedesWorkProduct`, `LifecycleEvent.appliesTo`)
//! identify the seed but are NOT traversed by the closure.

use chrono::{DateTime, FixedOffset};
use serde_json::{json, Value};

use crate::{
    citation_scope::{is_ancestor, op_affects_citation, AmendmentOperation},
    errors::RuntimeError,
    graph::Graph,
    verdict::Verdict,
};

/// Citation-scope pruning parameters for an amendment-triggered cascade.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CascadeScope<'a> {
    /// Statutory or regulatory citation targeted by the amendment operation.
    pub target_citation: &'a str,
    /// Amendment operation kind (additive vs. modifying).
    pub operation: AmendmentOperation,
}

fn nonempty_str(value: &Value) -> Option<&str> {
    value
        .as_str()
        .map(str::trim)
        .filter(|text| !text.is_empty())
}

fn collect_nonempty_strs<'a>(value: &'a Value, out: &mut Vec<&'a str>) {
    match value {
        Value::String(s) => {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                out.push(trimmed);
            }
        }
        Value::Array(items) => {
            for item in items {
                collect_nonempty_strs(item, out);
            }
        }
        _ => {}
    }
}

/// Extract statutory or regulatory citations declared on a node.
///
/// Explicit citation fields (`citation`, `rkaf:hasRegulatoryIdentifier`) take
/// precedence over `dcterms:identifier`, which in turn takes precedence over
/// `rkaf:hasArtifactIdentifier` so opaque artifact identifiers do not mask a
/// node's statutory citation during additive-cascade pruning.
pub fn node_citations(node: &Value) -> Vec<&str> {
    let mut explicit = Vec::new();
    for field in ["citation", "rkaf:hasRegulatoryIdentifier"] {
        if let Some(value) = node.get(field) {
            collect_nonempty_strs(value, &mut explicit);
        }
    }
    if !explicit.is_empty() {
        return explicit;
    }
    for field in ["dcterms:identifier", "rkaf:hasArtifactIdentifier"] {
        let mut fallback = Vec::new();
        if let Some(value) = node.get(field) {
            collect_nonempty_strs(value, &mut fallback);
        }
        if !fallback.is_empty() {
            return fallback;
        }
    }
    Vec::new()
}

/// Extract the first statutory or regulatory citation declared on a node.
pub fn node_citation(node: &Value) -> Option<&str> {
    node_citations(node).into_iter().next()
}

fn parse_cascade_scope<'a>(
    test_case: &'a Value,
    seed: &str,
    graph: &'a Graph<'a>,
) -> Result<Option<CascadeScope<'a>>, RuntimeError> {
    let Some(raw) = test_case.get("cascadeContext") else {
        return Ok(None);
    };
    if raw.is_null() {
        return Ok(None);
    }
    let Some(obj) = raw.as_object() else {
        return Err(RuntimeError::MalformedTestCase(
            "cascadeContext must be a JSON object".into(),
        ));
    };
    for key in obj.keys() {
        if !matches!(key.as_str(), "operation" | "targetCitation") {
            return Err(RuntimeError::MalformedTestCase(format!(
                "cascadeContext contains unknown field {key:?}"
            )));
        }
    }
    let op_raw = obj
        .get("operation")
        .and_then(Value::as_str)
        .ok_or_else(|| {
            RuntimeError::MalformedTestCase(
                "cascadeContext requires a string `operation` field".into(),
            )
        })?;
    let operation = AmendmentOperation::parse(op_raw)?;
    let target_citation = match obj.get("targetCitation") {
        Some(value) => nonempty_str(value).ok_or_else(|| {
            RuntimeError::MalformedTestCase(
                "cascadeContext.targetCitation must be a nonempty string".into(),
            )
        })?,
        None => graph
            .find(seed)
            .and_then(node_citation)
            .ok_or_else(|| {
                RuntimeError::MalformedTestCase(format!(
                    "cascadeContext requires targetCitation or a citation on seed node {seed:?}"
                ))
            })?,
    };
    Ok(Some(CascadeScope {
        target_citation,
        operation,
    }))
}

/// Parse an RFC-3339 timestamp into a timezone-aware `DateTime`. We use
/// the timezone-preserving parser (`parse_from_rfc3339`) so semantic
/// comparison works across any RFC-3339 offset spelling, not just
/// `Z`-suffixed UTC.
fn parse_rfc3339(s: &str) -> Result<DateTime<FixedOffset>, chrono::ParseError> {
    DateTime::parse_from_rfc3339(s)
}

/// The cascade-edge predicates traversed BACKWARD by the closure.
/// Per spec/rkaf-behavior.md §2.1 — these are the "dependency" edges; the
/// trigger edges (supersedesAssertion etc.) are out of scope here.
///
/// The 5 SKOS mapping edges (exactMatch / closeMatch / broadMatch /
/// narrowMatch / relatedMatch) propagate concept-lifecycle cascades
/// (§2.1 row C10): when a concept is superseded, every mapping pointing
/// at it transitively pulls in dependents.
const CASCADE_EDGES: &[&str] = &[
    "rkaf:derivedFromFragment",
    "rkaf:justifiedByAssertion",
    "rkaf:hasAuthority",
    "rkaf:derivesAuthorityFrom",
    "rkaf:implements",
    "rkaf:requiresEvidenceType",
    "rkaf:collectsEvidenceType",
    "rkaf:operationallyDependsOn",
    "rkaf:targetAssertion", // LocalAdoption → Assertion
    "rkaf:assertsObject",   // concept-typed assertions
    // §2.1 C10: 5 SKOS mapping edges for concept-lifecycle cascade.
    "skos:exactMatch",
    "skos:closeMatch",
    "skos:broadMatch",
    "skos:narrowMatch",
    "skos:relatedMatch",
    // ConceptMapping uses the canonical RelationshipAssertion proposition;
    // inverse from either endpoint reaches the mapping.
    "rkaf:assertsSubject",
];

fn parse_cascade_as_of(
    test_case: &Value,
) -> Result<Option<DateTime<FixedOffset>>, RuntimeError> {
    match test_case.get("rkaf:cascadeAsOf") {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(parse_rfc3339(s).map_err(|e| {
            RuntimeError::MalformedTestCase(format!(
                "rkaf:cascadeAsOf value {s:?} is not valid RFC-3339: {e}"
            ))
        })?)),
        Some(other) => Err(RuntimeError::MalformedTestCase(format!(
            "rkaf:cascadeAsOf must be an RFC-3339 string, got {other}"
        ))),
    }
}

fn cascade_seed(test_case: &Value) -> Result<&str, RuntimeError> {
    test_case
        .get("rkaf:cascadeSeed")
        .and_then(Value::as_str)
        .ok_or_else(|| {
            RuntimeError::MalformedTestCase(
                "CascadeClosure fixture missing rkaf:cascadeSeed".into(),
            )
        })
}

/// Evaluate unscoped `rkaf:CascadeClosureV1` (`spec/rkaf-behavior.md` §2.2–§2.6).
///
/// Refuses `cascadeContext` on unscoped `rkaf:CascadeClosureV1` fixtures so
/// partner runtimes implementing §2.2 always obtain identical affected sets.
pub fn evaluate(test_case: &Value, graph: &Graph) -> Result<Verdict, RuntimeError> {
    if let Some(ctx) = test_case.get("cascadeContext") {
        if !ctx.is_null() {
            return Err(RuntimeError::MalformedTestCase(
                "cascadeContext requires rkaf:behaviorContract \"rkaf:CascadeClosureScopedV1\""
                    .into(),
            ));
        }
    }
    let seed = cascade_seed(test_case)?;
    let as_of = parse_cascade_as_of(test_case)?;
    let affected = closure(seed, as_of.as_ref(), graph)?;

    let mut affected_vec: Vec<Value> = affected.into_iter().map(Value::String).collect();
    affected_vec.sort_by(|a, b| a.as_str().unwrap_or("").cmp(b.as_str().unwrap_or("")));

    Ok(Verdict::new(json!({
        "affectedSet": affected_vec,
        "algorithm": "rkaf:CascadeClosureV1"
    })))
}

/// Evaluate amendment-scoped `rkaf:CascadeClosureScopedV1` (`spec/rkaf-behavior.md` §2.7).
///
/// Requires `cascadeContext` specifying the amendment operation (and optional
/// `targetCitation`, defaulting to the seed node's citation). Temporal active
/// validation runs before additive citation pruning so malformed effective
/// periods never fail open.
pub fn evaluate_scoped(test_case: &Value, graph: &Graph) -> Result<Verdict, RuntimeError> {
    let seed = cascade_seed(test_case)?;
    let as_of = parse_cascade_as_of(test_case)?;
    let scope = parse_cascade_scope(test_case, seed, graph)?.ok_or_else(|| {
        RuntimeError::MalformedTestCase(
            "rkaf:CascadeClosureScopedV1 requires a non-null cascadeContext".into(),
        )
    })?;
    let affected = closure_with_scope(seed, as_of.as_ref(), Some(scope), graph)?;

    let mut affected_vec: Vec<Value> = affected.into_iter().map(Value::String).collect();
    affected_vec.sort_by(|a, b| a.as_str().unwrap_or("").cmp(b.as_str().unwrap_or("")));

    Ok(Verdict::new(json!({
        "affectedSet": affected_vec,
        "algorithm": "rkaf:CascadeClosureScopedV1"
    })))
}

/// The closure algorithm itself. Public for unit testing.
///
/// Returns `Err` if any node's EffectivePeriod carries an unparseable
/// `xsd:dateTime`; the runtime refuses to silently include or exclude a
/// node whose temporal scope it cannot evaluate.
pub fn closure(
    seed: &str,
    as_of: Option<&DateTime<FixedOffset>>,
    graph: &Graph,
) -> Result<Vec<String>, RuntimeError> {
    closure_with_scope(seed, as_of, None, graph)
}

/// Compute CascadeClosureV1 with optional additive-vs-modifying citation pruning.
///
/// When `scope` carries an additive operation (`add-end`, `insert-after`,
/// `insert-before`) targeting a parent citation, existing descendant rules
/// strictly nested under that citation are pruned from the blast radius and
/// their private downstream dependents are not traversed. Modifying operations
/// (`strike`, `strike-insert`, `amend-to-read`, `repeal`, `redesignate`)
/// propagate to descendants as usual.
///
/// # Errors
///
/// Returns [`RuntimeError::MalformedTestCase`] if any reached node has a
/// dangling or malformed `rkaf:hasEffectivePeriod` when `as_of` is set.
pub fn closure_with_scope(
    seed: &str,
    as_of: Option<&DateTime<FixedOffset>>,
    scope: Option<CascadeScope<'_>>,
    graph: &Graph,
) -> Result<Vec<String>, RuntimeError> {
    use std::collections::HashSet;
    use std::collections::VecDeque;

    let mut visited: HashSet<String> = HashSet::new();
    visited.insert(seed.to_string());
    let mut queue: VecDeque<String> = VecDeque::new();
    queue.push_back(seed.to_string());

    while let Some(current) = queue.pop_front() {
        for predicate in CASCADE_EDGES {
            for incoming in graph.incoming(&current, predicate) {
                // Validate temporal/lifecycle state BEFORE additive citation
                // pruning so malformed or dangling EffectivePeriod references
                // always yield MalformedTestCase (spec/rkaf-behavior.md §2.7).
                if !is_active(incoming, as_of, graph)? {
                    continue;
                }
                if let Some(cascade_scope) = scope {
                    if cascade_scope.operation.is_additive() {
                        let citations = node_citations(incoming);
                        // Prune only when every declared citation on the node is
                        // strictly nested under the amended parent; a node that
                        // also covers the target or an ancestor stays impacted.
                        if !citations.is_empty()
                            && citations.iter().all(|citation| {
                                is_ancestor(cascade_scope.target_citation, citation)
                            })
                        {
                            continue;
                        }
                    }
                }
                if let Some(id) = incoming.get("@id").and_then(Value::as_str) {
                    if visited.insert(id.to_string()) {
                        queue.push_back(id.to_string());
                    }
                }
            }
        }
    }

    Ok(visited.into_iter().collect())
}

/// Filter nodes carrying citations impacted by an amendment operation.
///
/// Matches exact target citations, ancestor container citations, and (only for
/// modifying operations) descendant citations via [`op_affects_citation`].
pub fn affected_nodes_by_citation<'a>(
    nodes: impl IntoIterator<Item = &'a Value>,
    target_citation: &str,
    operation: AmendmentOperation,
) -> Vec<&'a Value> {
    nodes
        .into_iter()
        .filter(|node| {
            node_citations(node)
                .into_iter()
                .any(|citation| op_affects_citation(citation, target_citation, operation))
        })
        .collect()
}

/// Per spec §2.2 active filter. Two exclusions:
///   (a) `consumerLifecycleState ∈ {staleForCurrentUse, retired,
///       withdrawn}` — terminal / stale.
///   (b) When `as_of` is provided, the node's attached EffectivePeriod
///       (via `rkaf:hasEffectivePeriod` → EffectivePeriod with
///       effectivePeriodStart/effectivePeriodEnd) must contain the
///       `as_of` instant. Comparison is semantic — `as_of`,
///       `effectivePeriodStart`, and `effectivePeriodEnd` are parsed as
///       timezone-aware RFC-3339 and compared as instants, so any valid
///       offset spelling (Z, +00:00, +05:00, …) works without lex
///       foot-guns.
fn is_active(
    node: &Value,
    as_of: Option<&DateTime<FixedOffset>>,
    graph: &Graph,
) -> Result<bool, RuntimeError> {
    let node_id = node
        .get("@id")
        .and_then(Value::as_str)
        .unwrap_or("<unknown>");
    // (a) lifecycle-state exclusion precedes effective-period validation (spec §2.4, §2.7).
    match node.get("rkaf:consumerLifecycleState") {
        None | Some(Value::Null) => {}
        Some(Value::String(s)) => {
            if matches!(
                s.as_str(),
                "rkaf:staleForCurrentUse" | "rkaf:retired" | "rkaf:withdrawn"
            ) {
                return Ok(false);
            }
        }
        Some(other) => {
            return Err(RuntimeError::MalformedTestCase(format!(
                "node {node_id} declares non-string rkaf:consumerLifecycleState {other}"
            )));
        }
    }
    // (b) effective-period validation and interval exclusion (when as_of is set).
    let Some(as_of_ts) = as_of else {
        return Ok(true);
    };
    let period_iri = match node.get("rkaf:hasEffectivePeriod") {
        None => return Ok(true),
        Some(Value::String(s)) if !s.trim().is_empty() => s.as_str(),
        Some(other) => {
            return Err(RuntimeError::MalformedTestCase(format!(
                "node {node_id} declares non-string or blank rkaf:hasEffectivePeriod {other}"
            )));
        }
    };
    let Some(period) = graph.find(period_iri) else {
        return Err(RuntimeError::MalformedTestCase(format!(
            "node {node_id} declares rkaf:hasEffectivePeriod {period_iri:?} but no such EffectivePeriod node exists in the graph"
        )));
    };
    if !crate::graph::has_type(period, "rkaf:EffectivePeriod") {
        return Err(RuntimeError::MalformedTestCase(format!(
            "node {node_id} declares rkaf:hasEffectivePeriod {period_iri:?} which is not typed rkaf:EffectivePeriod"
        )));
    }
    let parse_field = |field: &str, raw: &str| -> Result<DateTime<FixedOffset>, RuntimeError> {
        parse_rfc3339(raw).map_err(|e| {
            RuntimeError::MalformedTestCase(format!(
                "node {node_id} EffectivePeriod.{field} value {raw:?} is not valid RFC-3339: {e}"
            ))
        })
    };
    // Validate BOTH declared bounds (and reject non-string or missing required start)
    // BEFORE interval comparison so a future start cannot mask a malformed end.
    let start = match period.get("rkaf:effectivePeriodStart") {
        Some(Value::String(s)) => parse_field("effectivePeriodStart", s)?,
        Some(other) => {
            return Err(RuntimeError::MalformedTestCase(format!(
                "node {node_id} EffectivePeriod.effectivePeriodStart must be an RFC-3339 string, got {other}"
            )));
        }
        None => {
            return Err(RuntimeError::MalformedTestCase(format!(
                "node {node_id} EffectivePeriod {period_iri:?} is missing required rkaf:effectivePeriodStart"
            )));
        }
    };
    let end = match period.get("rkaf:effectivePeriodEnd") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(parse_field("effectivePeriodEnd", s)?),
        Some(other) => {
            return Err(RuntimeError::MalformedTestCase(format!(
                "node {node_id} EffectivePeriod.effectivePeriodEnd must be an RFC-3339 string, got {other}"
            )));
        }
    };
    if *as_of_ts < start {
        return Ok(false);
    }
    if let Some(end_ts) = end {
        if *as_of_ts > end_ts {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn supersession_fanout_reaches_work_products_not_superseder() {
        let payload = json!({
            "@graph": [
                {"@id": "A", "@type": "rkaf:Assertion"},
                {"@id": "B", "@type": "rkaf:Assertion", "rkaf:supersedesAssertion": "A"},
                {"@id": "W1", "@type": "rkaf:GeneratedWorkProduct", "rkaf:justifiedByAssertion": "A"},
                {"@id": "W2", "@type": "rkaf:GeneratedWorkProduct", "rkaf:justifiedByAssertion": "A"}
            ]
        });
        let g = Graph::from_payload(&payload).unwrap();
        let mut affected = closure("A", None, &g).unwrap();
        affected.sort();
        assert_eq!(affected, vec!["A", "W1", "W2"]);
    }

    #[test]
    fn cycle_safe_via_visited_set() {
        let payload = json!({
            "@graph": [
                {"@id": "X", "@type": "rkaf:Assertion", "rkaf:operationallyDependsOn": "X"}
            ]
        });
        let g = Graph::from_payload(&payload).unwrap();
        let affected = closure("X", None, &g).unwrap();
        assert_eq!(affected, vec!["X".to_string()]);
    }

    #[test]
    fn as_of_semantic_compare_handles_non_z_offsets() {
        // EffectivePeriod uses -05:00; cascadeAsOf uses Z. Lex compare
        // would mis-order these; semantic compare must treat them as
        // equivalent instants.
        let payload = json!({
            "@graph": [
                {"@id": "A", "@type": "rkaf:Assertion"},
                {
                    "@id": "W",
                    "@type": "rkaf:GeneratedWorkProduct",
                    "rkaf:justifiedByAssertion": "A",
                    "rkaf:hasEffectivePeriod": "ep1"
                },
                {
                    "@id": "ep1",
                    "@type": "rkaf:EffectivePeriod",
                    "rkaf:effectivePeriodStart": "2026-01-01T00:00:00-05:00",
                    "rkaf:effectivePeriodEnd": "2026-12-31T23:59:59-05:00"
                }
            ]
        });
        let g = Graph::from_payload(&payload).unwrap();
        // 2026-06-01T05:00:00Z == 2026-06-01T00:00:00-05:00 — inside range.
        let as_of = parse_rfc3339("2026-06-01T05:00:00Z").unwrap();
        let mut affected = closure("A", Some(&as_of), &g).unwrap();
        affected.sort();
        assert_eq!(affected, vec!["A", "W"]);
    }

    #[test]
    fn as_of_outside_period_excludes_node() {
        let payload = json!({
            "@graph": [
                {"@id": "A", "@type": "rkaf:Assertion"},
                {
                    "@id": "W",
                    "@type": "rkaf:GeneratedWorkProduct",
                    "rkaf:justifiedByAssertion": "A",
                    "rkaf:hasEffectivePeriod": "ep1"
                },
                {
                    "@id": "ep1",
                    "@type": "rkaf:EffectivePeriod",
                    "rkaf:effectivePeriodStart": "2024-01-01T00:00:00Z",
                    "rkaf:effectivePeriodEnd": "2024-12-31T23:59:59Z"
                }
            ]
        });
        let g = Graph::from_payload(&payload).unwrap();
        let as_of = parse_rfc3339("2026-06-01T00:00:00Z").unwrap();
        let affected = closure("A", Some(&as_of), &g).unwrap();
        assert_eq!(affected, vec!["A".to_string()]);
    }

    #[test]
    fn malformed_effective_period_errors_loudly() {
        let payload = json!({
            "@graph": [
                {"@id": "A", "@type": "rkaf:Assertion"},
                {
                    "@id": "W",
                    "@type": "rkaf:GeneratedWorkProduct",
                    "rkaf:justifiedByAssertion": "A",
                    "rkaf:hasEffectivePeriod": "ep1"
                },
                {
                    "@id": "ep1",
                    "@type": "rkaf:EffectivePeriod",
                    "rkaf:effectivePeriodStart": "not-a-date"
                }
            ]
        });
        let g = Graph::from_payload(&payload).unwrap();
        let as_of = parse_rfc3339("2026-06-01T00:00:00Z").unwrap();
        let err = closure("A", Some(&as_of), &g).unwrap_err();
        match err {
            RuntimeError::MalformedTestCase(msg) => {
                assert!(msg.contains("effectivePeriodStart"), "msg={msg}");
            }
            other => panic!("unexpected error: {other:?}"),
        }
    }

    #[test]
    fn dangling_effective_period_iri_errors_loudly() {
        // Strictness parity with malformed_effective_period_errors_loudly:
        // a node declaring hasEffectivePeriod that points at a missing
        // node MUST yield MalformedTestCase rather than silently passing
        // the as_of filter. Closes Plan 7c follow-up FINDING 6 (cascade
        // asymmetry).
        let payload = json!({
            "@graph": [
                {"@id": "A", "@type": "rkaf:Assertion"},
                {
                    "@id": "W",
                    "@type": "rkaf:GeneratedWorkProduct",
                    "rkaf:justifiedByAssertion": "A",
                    "rkaf:hasEffectivePeriod": "ep-missing"
                }
                // No EffectivePeriod node with @id "ep-missing" exists.
            ]
        });
        let g = Graph::from_payload(&payload).unwrap();
        let as_of = parse_rfc3339("2026-06-01T00:00:00Z").unwrap();
        let err = closure("A", Some(&as_of), &g).unwrap_err();
        match err {
            RuntimeError::MalformedTestCase(msg) => {
                assert!(
                    msg.contains("ep-missing") && msg.contains("hasEffectivePeriod"),
                    "expected dangling-IRI error, got: {msg}"
                );
            }
            other => panic!("unexpected error: {other:?}"),
        }
    }

    fn hierarchical_citation_graph() -> Value {
        json!({
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 U.S.C. § 2015"
                },
                {
                    "@id": "rule-exact",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 USC 2015",
                    "rkaf:derivedFromFragment": "sec-2015"
                },
                {
                    "@id": "wp-exact",
                    "@type": "rkaf:GeneratedWorkProduct",
                    "rkaf:justifiedByAssertion": "rule-exact"
                },
                {
                    "@id": "rule-child-d2a",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 USC 2015(d)(2)(A)",
                    "rkaf:derivedFromFragment": "sec-2015"
                },
                {
                    "@id": "wp-child-d2a",
                    "@type": "rkaf:GeneratedWorkProduct",
                    "rkaf:justifiedByAssertion": "rule-child-d2a"
                },
                {
                    "@id": "rule-child-e",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 U. S. C. 2015(e)",
                    "rkaf:hasAuthority": "sec-2015"
                }
            ]
        })
    }

    #[test]
    fn additive_ops_prune_descendants_and_their_private_dependents() {
        use crate::citation_scope::ADDITIVE_OPERATIONS;

        let payload = hierarchical_citation_graph();
        let graph = Graph::from_payload(&payload).unwrap();

        for op in ADDITIVE_OPERATIONS {
            let scope = CascadeScope {
                target_citation: "7 USC 2015",
                operation: *op,
            };
            let mut affected = closure_with_scope("sec-2015", None, Some(scope), &graph).unwrap();
            affected.sort();
            assert_eq!(
                affected,
                vec!["rule-exact", "sec-2015", "wp-exact"],
                "additive op {} must prune descendant rules and their work products",
                op.as_str()
            );
        }
    }

    #[test]
    fn modifying_ops_propagate_to_all_descendants_and_dependents() {
        use crate::citation_scope::MODIFYING_OPERATIONS;

        let payload = hierarchical_citation_graph();
        let graph = Graph::from_payload(&payload).unwrap();

        for op in MODIFYING_OPERATIONS {
            let scope = CascadeScope {
                target_citation: "7 USC 2015",
                operation: *op,
            };
            let mut affected = closure_with_scope("sec-2015", None, Some(scope), &graph).unwrap();
            affected.sort();
            assert_eq!(
                affected,
                vec![
                    "rule-child-d2a",
                    "rule-child-e",
                    "rule-exact",
                    "sec-2015",
                    "wp-child-d2a",
                    "wp-exact",
                ],
                "modifying op {} must propagate to descendants",
                op.as_str()
            );
        }
    }

    #[test]
    fn additive_op_on_child_still_impacts_ancestor_scope_rule() {
        let payload = json!({
            "@graph": [
                {
                    "@id": "sub-d",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 USC 2015(d)"
                },
                {
                    "@id": "rule-parent",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 USC 2015",
                    "rkaf:operationallyDependsOn": "sub-d"
                },
                {
                    "@id": "rule-grandchild",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 USC 2015(d)(2)(A)",
                    "rkaf:derivedFromFragment": "sub-d"
                }
            ]
        });
        let graph = Graph::from_payload(&payload).unwrap();
        let scope = CascadeScope {
            target_citation: "7 U.S.C. § 2015(d)",
            operation: AmendmentOperation::AddEnd,
        };
        let mut affected = closure_with_scope("sub-d", None, Some(scope), &graph).unwrap();
        affected.sort();
        assert_eq!(affected, vec!["rule-parent", "sub-d"]);
    }

    #[test]
    fn evaluate_derives_target_citation_from_seed_and_rejects_unknown_op() {
        let payload = hierarchical_citation_graph();
        let graph = Graph::from_payload(&payload).unwrap();
        let case = json!({
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
            "rkaf:cascadeSeed": "sec-2015",
            "cascadeContext": { "operation": "insert-after" },
            "rkaf:input": payload
        });
        let verdict = evaluate_scoped(&case, &graph).unwrap();
        assert_eq!(verdict.output["algorithm"], json!("rkaf:CascadeClosureScopedV1"));
        assert_eq!(
            verdict.output["affectedSet"],
            json!(["rule-exact", "sec-2015", "wp-exact"])
        );

        // Unscoped CascadeClosureV1 refuses cascadeContext so partner parity is preserved.
        assert!(matches!(
            evaluate(&case, &graph),
            Err(RuntimeError::MalformedTestCase(_))
        ));

        let bad = json!({
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
            "rkaf:cascadeSeed": "sec-2015",
            "cascadeContext": { "operation": "unknown-op" },
            "rkaf:input": payload
        });
        assert!(matches!(
            evaluate_scoped(&bad, &graph),
            Err(RuntimeError::MalformedTestCase(_))
        ));
    }

    #[test]
    fn affected_nodes_by_citation_handles_irc_format_drift() {
        let nodes = vec![
            json!({"@id": "p", "dcterms:identifier": "IRC section 63"}),
            json!({"@id": "c", "dcterms:identifier": "26 U.S.C. § 63(c)(5)"}),
            json!({"@id": "other", "dcterms:identifier": "26 USC 630"}),
        ];
        let additive: Vec<_> =
            affected_nodes_by_citation(&nodes, "26 USC 63", AmendmentOperation::InsertBefore)
                .into_iter()
                .filter_map(|n| n["@id"].as_str())
                .collect();
        assert_eq!(additive, vec!["p"]);

        let modifying: Vec<_> =
            affected_nodes_by_citation(&nodes, "26 USC 63", AmendmentOperation::Redesignate)
                .into_iter()
                .filter_map(|n| n["@id"].as_str())
                .collect();
        assert_eq!(modifying, vec!["p", "c"]);
    }

    #[test]
    fn multi_citation_node_covering_parent_and_child_stays_impacted_on_additive_op() {
        let payload = json!({
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 USC 2015"
                },
                {
                    "@id": "rule-mixed",
                    "@type": "rkaf:Assertion",
                    "rkaf:hasArtifactIdentifier": ["7 USC 2015(d)(2)(A)", "7 USC 2015"],
                    "rkaf:derivedFromFragment": "sec-2015"
                },
                {
                    "@id": "rule-only-children",
                    "@type": "rkaf:Assertion",
                    "rkaf:hasArtifactIdentifier": ["7 USC 2015(d)(2)(A)", "7 USC 2015(e)"],
                    "rkaf:derivedFromFragment": "sec-2015"
                }
            ]
        });
        let graph = Graph::from_payload(&payload).unwrap();
        let scope = CascadeScope {
            target_citation: "7 USC 2015",
            operation: AmendmentOperation::AddEnd,
        };
        let mut affected = closure_with_scope("sec-2015", None, Some(scope), &graph).unwrap();
        affected.sort();
        assert_eq!(affected, vec!["rule-mixed", "sec-2015"]);
    }

    #[test]
    fn opaque_artifact_identifier_does_not_block_explicit_citation_pruning() {
        let payload = json!({
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Artifact",
                    "dcterms:identifier": "7 USC 2015",
                    "rkaf:hasArtifactIdentifier": "urn:rulespec:artifact:sec-2015"
                },
                {
                    "@id": "child-artifact",
                    "@type": "rkaf:Artifact",
                    "dcterms:identifier": "7 USC 2015(d)(2)(A)",
                    "rkaf:hasArtifactIdentifier": "urn:rulespec:artifact:opaque-child",
                    "rkaf:derivedFromFragment": "sec-2015"
                }
            ]
        });
        let graph = Graph::from_payload(&payload).unwrap();
        let scope = CascadeScope {
            target_citation: "7 USC 2015",
            operation: AmendmentOperation::InsertAfter,
        };
        let affected = closure_with_scope("sec-2015", None, Some(scope), &graph).unwrap();
        assert_eq!(affected, vec!["sec-2015"]);
    }

    #[test]
    fn future_start_does_not_mask_malformed_end_or_wrong_type_bounds() {
        // 1. Valid future start paired with malformed effectivePeriodEnd MUST yield MalformedTestCase.
        let payload_bad_end = json!({
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Artifact",
                    "rkaf:hasRegulatoryIdentifier": "urn:rkaf:us:usc:7:2015"
                },
                {
                    "@id": "child-future-bad-end",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 U.S.C. § 2015(d)(2)(A)",
                    "rkaf:derivedFromFragment": "sec-2015",
                    "rkaf:hasEffectivePeriod": "ep-bad-end"
                },
                {
                    "@id": "ep-bad-end",
                    "@type": "rkaf:EffectivePeriod",
                    "rkaf:effectivePeriodStart": "2030-01-01T00:00:00Z",
                    "rkaf:effectivePeriodEnd": "not-an-end-date"
                }
            ]
        });
        let graph = Graph::from_payload(&payload_bad_end).unwrap();
        let as_of = DateTime::parse_from_rfc3339("2026-06-01T00:00:00Z").unwrap();
        let scope = CascadeScope {
            target_citation: "urn:rkaf:us:usc:7:2015",
            operation: AmendmentOperation::AddEnd,
        };
        let err = closure_with_scope("sec-2015", Some(&as_of), Some(scope), &graph).unwrap_err();
        assert!(
            matches!(err, RuntimeError::MalformedTestCase(ref m) if m.contains("effectivePeriodEnd")),
            "expected MalformedTestCase for malformed end despite future start, got {err:?}"
        );

        // 2. Non-string effectivePeriodStart MUST yield MalformedTestCase (not silently skipped).
        let payload_int_start = json!({
            "@graph": [
                { "@id": "A", "@type": "rkaf:Assertion" },
                {
                    "@id": "B",
                    "@type": "rkaf:Assertion",
                    "rkaf:justifiedByAssertion": "A",
                    "rkaf:hasEffectivePeriod": "ep-int"
                },
                {
                    "@id": "ep-int",
                    "@type": "rkaf:EffectivePeriod",
                    "rkaf:effectivePeriodStart": 20260101
                }
            ]
        });
        let graph_int = Graph::from_payload(&payload_int_start).unwrap();
        let err_int = closure("A", Some(&as_of), &graph_int).unwrap_err();
        assert!(
            matches!(err_int, RuntimeError::MalformedTestCase(ref m) if m.contains("effectivePeriodStart")),
            "expected MalformedTestCase for non-string start, got {err_int:?}"
        );

        // 3. Non-string hasEffectivePeriod and non-string cascadeAsOf MUST yield MalformedTestCase.
        let payload_int_ref = json!({
            "@graph": [
                { "@id": "A", "@type": "rkaf:Assertion" },
                {
                    "@id": "B",
                    "@type": "rkaf:Assertion",
                    "rkaf:justifiedByAssertion": "A",
                    "rkaf:hasEffectivePeriod": 42
                }
            ]
        });
        let graph_ref = Graph::from_payload(&payload_int_ref).unwrap();
        let err_ref = closure("A", Some(&as_of), &graph_ref).unwrap_err();
        assert!(
            matches!(err_ref, RuntimeError::MalformedTestCase(ref m) if m.contains("hasEffectivePeriod")),
            "expected MalformedTestCase for non-string period reference, got {err_ref:?}"
        );

        let tc_bad_as_of = json!({
            "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
            "rkaf:cascadeSeed": "A",
            "rkaf:cascadeAsOf": 20260601,
            "rkaf:input": { "@graph": [{ "@id": "A", "@type": "rkaf:Assertion" }] }
        });
        let graph_a = Graph::from_payload(&tc_bad_as_of["rkaf:input"]).unwrap();
        let err_as_of = evaluate(&tc_bad_as_of, &graph_a).unwrap_err();
        assert!(
            matches!(err_as_of, RuntimeError::MalformedTestCase(ref m) if m.contains("cascadeAsOf")),
            "expected MalformedTestCase for non-string cascadeAsOf, got {err_as_of:?}"
        );
    }

    #[test]
    fn canonical_section_usc_urn_matches_display_and_extension_subdivisions() {
        // Interoperability pin: canonical section-level rkaf:us-usc URN (spec/rkaf-rulemaking.md §5.2)
        // matches BOTH display parenthesized subdivisions and the §2.7 colon-delimited extension.
        let payload = json!({
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Artifact",
                    "rkaf:hasRegulatoryIdentifier": "urn:rkaf:us:usc:7:2015"
                },
                {
                    "@id": "display-child",
                    "@type": "rkaf:Assertion",
                    "citation": "7 U.S.C. § 2015(d)(2)(A)",
                    "rkaf:derivedFromFragment": "sec-2015"
                },
                {
                    "@id": "extension-child",
                    "@type": "rkaf:Assertion",
                    "citation": "urn:rkaf:us:usc:7:2015:d:2",
                    "rkaf:derivedFromFragment": "sec-2015"
                },
                {
                    "@id": "section-level-rule",
                    "@type": "rkaf:Assertion",
                    "citation": "7 USC 2015",
                    "rkaf:derivedFromFragment": "sec-2015"
                }
            ]
        });
        let graph = Graph::from_payload(&payload).unwrap();
        let tc = json!({
            "rkaf:behaviorContract": "rkaf:CascadeClosureScopedV1",
            "rkaf:cascadeSeed": "sec-2015",
            "cascadeContext": { "operation": "add-end" },
            "rkaf:input": payload
        });
        let verdict = evaluate_scoped(&tc, &graph).unwrap();
        assert_eq!(
            verdict.output["affectedSet"],
            json!(["sec-2015", "section-level-rule"])
        );
        assert_eq!(
            verdict.output["algorithm"],
            json!("rkaf:CascadeClosureScopedV1")
        );
    }

    #[test]
    fn null_and_wrong_type_effective_period_references_error_before_pruning() {
        let as_of = DateTime::parse_from_rfc3339("2026-06-01T00:00:00Z").unwrap();
        let scope = CascadeScope {
            target_citation: "urn:rkaf:us:usc:7:2015",
            operation: AmendmentOperation::AddEnd,
        };

        // 1. Explicit null rkaf:hasEffectivePeriod MUST yield MalformedTestCase.
        let payload_null_ref = json!({
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Artifact",
                    "rkaf:hasRegulatoryIdentifier": "urn:rkaf:us:usc:7:2015"
                },
                {
                    "@id": "child-null-period",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 U.S.C. § 2015(d)(2)(A)",
                    "rkaf:derivedFromFragment": "sec-2015",
                    "rkaf:hasEffectivePeriod": Value::Null
                }
            ]
        });
        let graph_null = Graph::from_payload(&payload_null_ref).unwrap();
        let err_null =
            closure_with_scope("sec-2015", Some(&as_of), Some(scope), &graph_null).unwrap_err();
        assert!(
            matches!(err_null, RuntimeError::MalformedTestCase(ref m) if m.contains("hasEffectivePeriod")),
            "expected MalformedTestCase for explicit null hasEffectivePeriod, got {err_null:?}"
        );

        // 2. Reference resolving to a non-EffectivePeriod node carrying date fields MUST yield MalformedTestCase.
        let payload_wrong_type = json!({
            "@graph": [
                {
                    "@id": "sec-2015",
                    "@type": "rkaf:Artifact",
                    "rkaf:hasRegulatoryIdentifier": "urn:rkaf:us:usc:7:2015"
                },
                {
                    "@id": "child-wrong-period-type",
                    "@type": "rkaf:Assertion",
                    "dcterms:identifier": "7 U.S.C. § 2015(d)(2)(A)",
                    "rkaf:derivedFromFragment": "sec-2015",
                    "rkaf:hasEffectivePeriod": "not-an-effective-period"
                },
                {
                    "@id": "not-an-effective-period",
                    "@type": "rkaf:Assertion",
                    "rkaf:effectivePeriodStart": "2026-01-01T00:00:00Z",
                    "rkaf:effectivePeriodEnd": "2026-12-31T23:59:59Z"
                }
            ]
        });
        let graph_wrong = Graph::from_payload(&payload_wrong_type).unwrap();
        let err_wrong =
            closure_with_scope("sec-2015", Some(&as_of), Some(scope), &graph_wrong).unwrap_err();
        assert!(
            matches!(err_wrong, RuntimeError::MalformedTestCase(ref m) if m.contains("rkaf:EffectivePeriod")),
            "expected MalformedTestCase for wrong-type EffectivePeriod target, got {err_wrong:?}"
        );
    }
}
