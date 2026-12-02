//! Strict JSON admission, wire-field guards, and offline bundle verification.
//!
//! All untrusted JSON entering `rkaf-runtime` or `rkaf-runtime-cli` crosses this
//! module before any `serde_json::Value` map conversion can silently discard
//! duplicate keys:
//!
//! - [`validate_json`] and [`validate_json_bytes`] run a pre-parse visitor over
//!   the raw token stream to reject duplicate object keys at every nesting level
//!   and trailing tokens after the root value.
//! - [`reject_reserved_wire_fields`] recursively refuses reserved-but-unimplemented
//!   wire fields (such as `assessment_date` and `knowledge_time`), even when their
//!   value is `null`.
//! - [`parse_json`] and [`parse_test_case`] combine `serde_ignored` with explicit
//!   buffered-enum field allowlists so tagged or flattened objects cannot silently
//!   drop unknown fields.
//! - [`build_offline_bundle`], [`verify_offline_bundle`], and
//!   [`load_offline_bundle`] verify offline policy-graph bundles against an
//!   external SHA-256 digest pin, the embedded `Cargo.lock` runtime identity, and
//!   a deterministic rebuild of the supplied source closure.
// Rust guideline compliant 2026-02-21

use std::collections::{BTreeMap, BTreeSet};

use serde::de::{self, DeserializeOwned, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use crate::{errors::RuntimeError, graph::Graph};

/// Wire format identifier for offline Rulespec policy bundles.
pub const OFFLINE_BUNDLE_FORMAT: &str = "rulespec/offline-bundle/v1";

/// Expected character length of a lowercase hexadecimal SHA-256 digest.
///
/// SHA-256 emits 32 bytes, which always encode to 64 hexadecimal digits.
const SHA256_HEX_LEN: usize = 64;

/// UTF-8 byte order mark rejected at the JSON admission boundary.
const UTF8_BOM: &[u8] = b"\xef\xbb\xbf";

/// Bare names of reserved-but-unimplemented wire fields refused fail-closed.
///
/// Assessment-time and knowledge-time bitemporal selection are not implemented
/// by the L4 runtime. Refusing both bare and compact-IRI spellings (even when
/// `null`) prevents callers from assuming bitemporal replay was applied.
pub const RESERVED_UNIMPLEMENTED_WIRE_FIELDS: &[&str] = &[
    "assessment_date",
    "assessmentDate",
    "knowledge_time",
    "knowledgeTime",
];

fn is_reserved_unimplemented_field(key: &str) -> bool {
    RESERVED_UNIMPLEMENTED_WIRE_FIELDS.contains(&key)
        || key
            .strip_prefix("rkaf:")
            .is_some_and(|local| matches!(local, "assessmentDate" | "knowledgeTime"))
}

/// Compute a lowercase hexadecimal SHA-256 digest over raw bytes.
pub fn sha256_hex(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn is_lowercase_sha256_hex(digest: &str) -> bool {
    digest.len() == SHA256_HEX_LEN
        && digest
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn canonicalize_value(value: Value) -> Value {
    match value {
        Value::Object(entries) => {
            let mut sorted: BTreeMap<String, Value> = BTreeMap::new();
            for (key, item) in entries {
                sorted.insert(key, canonicalize_value(item));
            }
            let mut out = Map::with_capacity(sorted.len());
            for (key, item) in sorted {
                out.insert(key, item);
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.into_iter().map(canonicalize_value).collect()),
        other => other,
    }
}

/// Serialize a value to compact JSON with recursively sorted object keys.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] if serialization fails.
pub fn canonical_json_bytes<T: Serialize>(value: &T) -> Result<Vec<u8>, RuntimeError> {
    let raw = serde_json::to_value(value)
        .map_err(|err| RuntimeError::Parse(format!("serialize canonical JSON: {err}")))?;
    let canonical = canonicalize_value(raw);
    serde_json::to_vec(&canonical)
        .map_err(|err| RuntimeError::Parse(format!("encode canonical JSON: {err}")))
}

/// Compute the lowercase hex SHA-256 digest of a value's canonical JSON bytes.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] if canonical JSON serialization fails.
pub fn canonical_digest<T: Serialize>(value: &T) -> Result<String, RuntimeError> {
    Ok(sha256_hex(&canonical_json_bytes(value)?))
}

/// Validate raw JSON text before any map conversion can drop duplicate keys.
///
/// Walks the entire JSON token stream with a custom [`serde::de::Visitor`] that
/// rejects duplicate keys at any nesting level and rejects trailing data after
/// the root JSON value.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] on syntax errors, duplicate object keys, or
/// trailing non-whitespace tokens.
pub fn validate_json(raw: &str) -> Result<(), RuntimeError> {
    struct Unique;

    impl<'de> Deserialize<'de> for Unique {
        fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
            struct UniqueVisitor;

            impl<'de> Visitor<'de> for UniqueVisitor {
                type Value = Unique;

                fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                    formatter.write_str("JSON without duplicate object keys")
                }

                fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Unique, A::Error> {
                    let mut keys = BTreeSet::new();
                    while let Some(key) = map.next_key::<String>()? {
                        if !keys.insert(key.clone()) {
                            return Err(de::Error::custom(format!("duplicate JSON key: {key}")));
                        }
                        let _ = map.next_value::<Unique>()?;
                    }
                    Ok(Unique)
                }

                fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Unique, A::Error> {
                    while seq.next_element::<Unique>()?.is_some() {}
                    Ok(Unique)
                }

                fn visit_bool<E: de::Error>(self, _: bool) -> Result<Unique, E> {
                    Ok(Unique)
                }

                fn visit_i64<E: de::Error>(self, _: i64) -> Result<Unique, E> {
                    Ok(Unique)
                }

                fn visit_u64<E: de::Error>(self, _: u64) -> Result<Unique, E> {
                    Ok(Unique)
                }

                fn visit_i128<E: de::Error>(self, _: i128) -> Result<Unique, E> {
                    Ok(Unique)
                }

                fn visit_u128<E: de::Error>(self, _: u128) -> Result<Unique, E> {
                    Ok(Unique)
                }

                fn visit_f64<E: de::Error>(self, _: f64) -> Result<Unique, E> {
                    Ok(Unique)
                }

                fn visit_str<E: de::Error>(self, _: &str) -> Result<Unique, E> {
                    Ok(Unique)
                }

                fn visit_none<E: de::Error>(self) -> Result<Unique, E> {
                    Ok(Unique)
                }

                fn visit_unit<E: de::Error>(self) -> Result<Unique, E> {
                    Ok(Unique)
                }
            }

            deserializer.deserialize_any(UniqueVisitor)
        }
    }

    if raw.as_bytes().starts_with(UTF8_BOM) {
        return Err(RuntimeError::Parse(
            "UTF-8 byte order mark is forbidden in JSON input".into(),
        ));
    }
    let mut deserializer = serde_json::Deserializer::from_str(raw);
    let _ = Unique::deserialize(&mut deserializer)
        .map_err(|err| RuntimeError::Parse(format!("invalid JSON: {err}")))?;
    deserializer
        .end()
        .map_err(|err| RuntimeError::Parse(format!("invalid JSON: {err}")))
}

fn validate_utf8_no_bom(raw: &[u8]) -> Result<&str, RuntimeError> {
    if raw.starts_with(UTF8_BOM) {
        return Err(RuntimeError::Parse(
            "UTF-8 byte order mark is forbidden in JSON input".into(),
        ));
    }
    std::str::from_utf8(raw)
        .map_err(|err| RuntimeError::Parse(format!("JSON input is not valid UTF-8: {err}")))
}

/// Validate raw UTF-8 JSON bytes without a BOM and without duplicate keys.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] on BOM prefix, invalid UTF-8, syntax errors,
/// duplicate keys, or trailing tokens.
pub fn validate_json_bytes(raw: &[u8]) -> Result<&str, RuntimeError> {
    let text = validate_utf8_no_bom(raw)?;
    validate_json(text)?;
    Ok(text)
}

/// Fail closed if any reserved-but-unimplemented wire field appears anywhere.
///
/// Walks nested objects and arrays and refuses matching keys even when their
/// JSON value is `null`.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] naming the offending JSON path when a
/// reserved-but-unimplemented wire field is present.
pub fn reject_reserved_wire_fields(value: &Value, path: &str) -> Result<(), RuntimeError> {
    match value {
        Value::Object(fields) => {
            for (key, item) in fields {
                let child_path = format!("{path}.{key}");
                if is_reserved_unimplemented_field(key) {
                    return Err(RuntimeError::Parse(format!(
                        "{child_path} is reserved and unimplemented, including null: this runtime does not implement bitemporal assessment/knowledge-time selection"
                    )));
                }
                reject_reserved_wire_fields(item, &child_path)?;
            }
        }
        Value::Array(items) => {
            for (index, item) in items.iter().enumerate() {
                reject_reserved_wire_fields(item, &format!("{path}[{index}]"))?;
            }
        }
        _ => {}
    }
    Ok(())
}

fn require_keys(value: &Value, allowed: &[&str], path: &str) -> Result<(), RuntimeError> {
    if let Some(fields) = value.as_object() {
        for key in fields.keys() {
            if !allowed.contains(&key.as_str()) {
                return Err(RuntimeError::Parse(format!(
                    "unknown buffered wire field {path}.{key}"
                )));
            }
        }
    }
    Ok(())
}

fn parse_validated_value(raw: &str) -> Result<Value, RuntimeError> {
    validate_json(raw)?;
    let mut deserializer = serde_json::Deserializer::from_str(raw);
    let value = Value::deserialize(&mut deserializer)
        .map_err(|err| RuntimeError::Parse(format!("invalid JSON: {err}")))?;
    deserializer
        .end()
        .map_err(|err| RuntimeError::Parse(format!("invalid JSON: {err}")))?;
    reject_reserved_wire_fields(&value, "$")?;
    Ok(value)
}

fn deserialize_validated<T: DeserializeOwned>(raw: &str, label: &str) -> Result<T, RuntimeError> {
    let mut deserializer = serde_json::Deserializer::from_str(raw);
    let mut ignored = Vec::new();
    let parsed: T =
        serde_ignored::deserialize(&mut deserializer, |path| ignored.push(path.to_string()))
            .map_err(|err| RuntimeError::Parse(format!("invalid {label}: {err}")))?;
    deserializer
        .end()
        .map_err(|err| RuntimeError::Parse(format!("invalid JSON: {err}")))?;
    if !ignored.is_empty() {
        return Err(RuntimeError::Parse(format!(
            "unknown {label} fields: {}",
            ignored.join(", ")
        )));
    }
    Ok(parsed)
}

/// Deserialize a typed value while rejecting duplicate, reserved, and unknown keys.
///
/// Runs [`validate_json`], [`reject_reserved_wire_fields`], and
/// `serde_ignored::deserialize` before verifying no trailing bytes remain.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] if validation fails or any field is ignored.
pub fn parse_json<T: DeserializeOwned>(raw: &str) -> Result<T, RuntimeError> {
    let _value = parse_validated_value(raw)?;
    deserialize_validated(raw, "JSON payload")
}

/// Deserialize UTF-8 JSON bytes while rejecting duplicate, reserved, and unknown keys.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] on BOM, invalid UTF-8, duplicate keys,
/// reserved fields, unknown fields, or deserialization errors.
pub fn parse_json_bytes<T: DeserializeOwned>(raw: &[u8]) -> Result<T, RuntimeError> {
    let text = validate_utf8_no_bom(raw)?;
    parse_json(text)
}

/// Parse raw JSON text into a `Value` after duplicate-key and reserved-field checks.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] on duplicate keys, invalid JSON, trailing
/// tokens, or reserved-but-unimplemented wire fields.
pub fn parse_json_value(raw: &str) -> Result<Value, RuntimeError> {
    parse_validated_value(raw)
}

/// Parse UTF-8 JSON bytes into a `Value` after duplicate-key and reserved-field checks.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] on BOM, invalid UTF-8, duplicate keys,
/// invalid JSON, trailing tokens, or reserved-but-unimplemented wire fields.
pub fn parse_json_value_bytes(raw: &[u8]) -> Result<Value, RuntimeError> {
    let text = validate_utf8_no_bom(raw)?;
    parse_validated_value(text)
}

#[derive(Debug, Deserialize)]
struct ResolutionContextEnvelope {
    #[serde(rename = "cacheStatus")]
    _cache_status: Option<Value>,
    #[serde(rename = "registryAvailable")]
    _registry_available: Option<Value>,
    #[serde(rename = "requestedPurposes")]
    _requested_purposes: Option<Value>,
    #[serde(rename = "consumerCapability")]
    _consumer_capability: Option<Value>,
}

#[derive(Debug, Deserialize)]
struct BehaviorTestCaseEnvelope {
    #[serde(rename = "@context")]
    _context: Option<Value>,
    #[serde(rename = "@id")]
    _id: Option<Value>,
    #[serde(rename = "@type")]
    _type: Option<Value>,
    #[serde(rename = "rkaf:behaviorContract")]
    _behavior_contract: Option<Value>,
    #[serde(rename = "rkaf:input")]
    _input: Option<Value>,
    #[serde(rename = "rkaf:expectedOutput")]
    _expected_output: Option<Value>,
    #[serde(rename = "rkaf:expectedRuntimeError")]
    _expected_runtime_error: Option<Value>,
    #[serde(rename = "rkaf:rationale")]
    _rationale: Option<Value>,
    #[serde(rename = "rkaf:subjectAssertion")]
    _subject_assertion: Option<Value>,
    #[serde(rename = "rkaf:subjectConcept")]
    _subject_concept: Option<Value>,
    #[serde(rename = "rkaf:evaluationConsumer")]
    _evaluation_consumer: Option<Value>,
    #[serde(rename = "rkaf:evaluationScopes")]
    _evaluation_scopes: Option<Value>,
    #[serde(rename = "rkaf:evaluationTime")]
    _evaluation_time: Option<Value>,
    #[serde(rename = "rkaf:evaluationAnchor")]
    _evaluation_anchor: Option<Value>,
    #[serde(rename = "rkaf:caseDate")]
    _case_date: Option<Value>,
    #[serde(rename = "rkaf:caseDateVerified")]
    _case_date_verified: Option<Value>,
    #[serde(rename = "rkaf:cascadeSeed")]
    _cascade_seed: Option<Value>,
    #[serde(rename = "rkaf:cascadeAsOf")]
    _cascade_as_of: Option<Value>,
    #[serde(rename = "rkaf:contractRuleNumber")]
    _contract_rule_number: Option<Value>,
    #[serde(rename = "resolutionContext")]
    _resolution_context: Option<ResolutionContextEnvelope>,
    #[serde(rename = "cascadeContext")]
    _cascade_context: Option<Value>,
}

/// Schema-derived field allowlists for OA selectors (`constraints/core/source-fragment.cue`).
const TEXT_QUOTE_SELECTOR_FIELDS: &[&str] = &["@id", "@type", "oa:exact", "oa:prefix", "oa:suffix"];
const TEXT_POSITION_SELECTOR_FIELDS: &[&str] = &[
    "@id",
    "@type",
    "oa:start",
    "oa:end",
    "rkaf:coordinateSystem",
];
const XPATH_SELECTOR_FIELDS: &[&str] = &["@id", "@type", "rdf:value"];

/// Internally tagged selector wire type whose buffered deserialization requires
/// an explicit key allowlist check alongside `serde_ignored`.
#[derive(Debug, Deserialize)]
#[serde(tag = "@type")]
enum BufferedSelectorWire {
    #[serde(rename = "oa:TextQuoteSelector")]
    TextQuote {
        #[serde(rename = "@id")]
        _id: Option<String>,
        #[serde(rename = "oa:exact")]
        _exact: Option<String>,
        #[serde(rename = "oa:prefix")]
        _prefix: Option<String>,
        #[serde(rename = "oa:suffix")]
        _suffix: Option<String>,
    },
    #[serde(rename = "oa:TextPositionSelector")]
    TextPosition {
        #[serde(rename = "@id")]
        _id: Option<String>,
        #[serde(rename = "oa:start")]
        _start: Option<u64>,
        #[serde(rename = "oa:end")]
        _end: Option<u64>,
        #[serde(rename = "rkaf:coordinateSystem")]
        _coordinate_system: Option<String>,
    },
    #[serde(rename = "oa:XPathSelector")]
    XPath {
        #[serde(rename = "@id")]
        _id: Option<String>,
        #[serde(rename = "rdf:value")]
        _value: Option<String>,
    },
}

fn selector_type_iri(selector: &Value, path: &str) -> Result<Option<&'static str>, RuntimeError> {
    let Some(raw_type) = selector.get("@type") else {
        return Ok(None);
    };
    let mut matched: Option<&'static str> = None;
    let mut inspect = |candidate: &str| -> Result<(), RuntimeError> {
        let recognized = match candidate {
            "oa:TextQuoteSelector" => Some("oa:TextQuoteSelector"),
            "oa:TextPositionSelector" => Some("oa:TextPositionSelector"),
            "oa:XPathSelector" => Some("oa:XPathSelector"),
            _ => None,
        };
        if let Some(kind) = recognized {
            if let Some(prev) = matched {
                if prev != kind {
                    return Err(RuntimeError::Parse(format!(
                        "conflicting selector @type values {prev:?} and {kind:?} at {path}"
                    )));
                }
            } else {
                matched = Some(kind);
            }
        }
        Ok(())
    };
    match raw_type {
        Value::String(s) => inspect(s)?,
        Value::Array(items) => {
            for item in items {
                if let Some(s) = item.as_str() {
                    inspect(s)?;
                }
            }
        }
        _ => {}
    }
    Ok(matched)
}

fn validate_selector_object(selector: &Value, path: &str) -> Result<(), RuntimeError> {
    let Some(kind) = selector_type_iri(selector, path)? else {
        return Ok(());
    };
    let allowed: &[&str] = match kind {
        "oa:TextQuoteSelector" => TEXT_QUOTE_SELECTOR_FIELDS,
        "oa:TextPositionSelector" => TEXT_POSITION_SELECTOR_FIELDS,
        "oa:XPathSelector" => XPATH_SELECTOR_FIELDS,
        _ => return Ok(()),
    };
    let mut normalized = selector.clone();
    if let Some(obj) = normalized.as_object_mut() {
        obj.insert("@type".to_owned(), Value::String(kind.to_owned()));
    }
    let _: BufferedSelectorWire = serde_json::from_value(normalized)
        .map_err(|err| RuntimeError::Parse(format!("invalid selector at {path}: {err}")))?;
    // Buffered internally-tagged enum deserialization consumes every map entry
    // into serde's internal Content buffer, hiding unknown keys from
    // serde_ignored. Re-checking the raw JSON object closes that gap.
    require_keys(selector, allowed, path)
}

fn validate_graph_node_buffered_fields(node: &Value, node_path: &str) -> Result<(), RuntimeError> {
    if !node.is_object() {
        return Ok(());
    }
    validate_selector_object(node, node_path)?;
    if let Some(selectors) = node.get("oa:hasSelector") {
        match selectors {
            Value::Array(items) => {
                for (sel_idx, item) in items.iter().enumerate() {
                    validate_selector_object(
                        item,
                        &format!("{node_path}.oa:hasSelector[{sel_idx}]"),
                    )?;
                }
            }
            Value::Object(_) => {
                validate_selector_object(selectors, &format!("{node_path}.oa:hasSelector"))?;
            }
            _ => {}
        }
    }
    if let Some(literal) = node.get("rkaf:assertsValue").filter(|v| v.is_object()) {
        require_keys(
            literal,
            &["@type", "@value", "@language"],
            &format!("{node_path}.rkaf:assertsValue"),
        )?;
    }
    Ok(())
}

/// Validate buffered selector and typed-literal fields across any graph shape
/// accepted by [`Graph::from_payload`] (`@graph` arrays or single-node objects).
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] if a selector or typed literal carries
/// unknown or malformed buffered wire fields.
pub fn validate_graph_buffered_fields(payload: &Value, path: &str) -> Result<(), RuntimeError> {
    if let Some(nodes) = payload.get("@graph").and_then(Value::as_array) {
        for (index, node) in nodes.iter().enumerate() {
            validate_graph_node_buffered_fields(node, &format!("{path}.@graph[{index}]"))?;
        }
        return Ok(());
    }
    if payload.is_object() {
        validate_graph_node_buffered_fields(payload, path)?;
    }
    Ok(())
}

fn validate_buffered_test_case_fields(value: &Value) -> Result<(), RuntimeError> {
    if let Some(ctx) = value.get("cascadeContext") {
        if !ctx.is_null() {
            let Some(obj) = ctx.as_object() else {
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
        }
    }
    if let Some(input) = value.get("rkaf:input") {
        validate_graph_buffered_fields(input, "$.rkaf:input")?;
    }
    Ok(())
}

/// Parse and admit a raw JSON `BehaviorTestCase` document.
///
/// Rejects duplicate JSON keys at any depth, reserved-but-unimplemented wire
/// fields (even when `null`), unknown envelope or context fields via
/// `serde_ignored`, and unknown fields on buffered tagged sub-objects.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] if any admission invariant fails.
pub fn parse_test_case(raw: &str) -> Result<Value, RuntimeError> {
    let value = parse_validated_value(raw)?;
    let _: BehaviorTestCaseEnvelope = deserialize_validated(raw, "BehaviorTestCase")?;
    validate_buffered_test_case_fields(&value)?;
    Ok(value)
}

/// Parse and admit UTF-8 bytes of a `BehaviorTestCase` document.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] on BOM, invalid UTF-8, duplicate keys,
/// reserved fields, or unknown envelope/buffered-enum fields.
pub fn parse_test_case_bytes(raw: &[u8]) -> Result<Value, RuntimeError> {
    let text = validate_utf8_no_bom(raw)?;
    parse_test_case(text)
}

/// Exact build and dependency-lock identity for this compiled runtime.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RuntimeIdentity {
    /// Cargo package name of the runtime crate.
    pub crate_name: String,
    /// Cargo package version of the runtime crate.
    pub crate_version: String,
    /// Lowercase hex SHA-256 of the workspace `Cargo.lock` embedded at build time.
    pub dependency_lock_sha256: String,
}

/// Return the compiled runtime identity bound to the embedded `Cargo.lock`.
pub fn runtime_identity() -> RuntimeIdentity {
    RuntimeIdentity {
        crate_name: env!("CARGO_PKG_NAME").to_owned(),
        crate_version: env!("CARGO_PKG_VERSION").to_owned(),
        dependency_lock_sha256: sha256_hex(include_bytes!("../../Cargo.lock")),
    }
}

/// Internally tagged member location inside an offline bundle manifest.
///
/// Because this enum uses `#[serde(tag = "kind")]`, serde buffers its fields
/// before variant dispatch, preventing `serde_ignored` from reporting unknown
/// fields inside `members`. [`load_offline_bundle`] closes that gap with
/// explicit per-variant allowlists.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum BundleMemberLocation {
    /// Source JSON embedded in the bundle's `sources` map.
    Inline {
        /// Lowercase hex SHA-256 of the source bytes.
        content_sha256: String,
    },
    /// Content-addressed external blob pinned by digest and size.
    ExternalBlob {
        /// Lowercase hex SHA-256 of the referenced blob.
        blob_ref: String,
        /// Exact byte size of the referenced blob.
        byte_size: u64,
    },
}

/// Cryptographic manifest describing an offline Rulespec policy bundle.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct BundleManifest {
    /// Format identifier; must equal [`OFFLINE_BUNDLE_FORMAT`].
    pub format: String,
    /// Entry source key within `sources`.
    pub root: String,
    /// Runtime identity and embedded `Cargo.lock` digest pinned by the bundle.
    pub runtime: RuntimeIdentity,
    /// Map from source name to lowercase hex SHA-256 of the raw source bytes.
    pub source_hashes: BTreeMap<String, String>,
    /// Canonical digest over `(root, source_hashes)`.
    pub source_closure_sha256: String,
    /// Lowercase hex SHA-256 of `artifact_json`.
    pub artifact_sha256: String,
    /// Tagged member location records keyed by source name.
    pub members: BTreeMap<String, BundleMemberLocation>,
}

/// Self-contained offline bundle carrying source modules and compiled graph JSON.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct OfflinePolicyBundle {
    /// Manifest pinning runtime, sources, members, and compiled artifact.
    pub manifest: BundleManifest,
    /// Canonical SHA-256 digest of `manifest`.
    pub manifest_sha256: String,
    /// Map from source module name to raw JSON-LD text.
    pub sources: BTreeMap<String, String>,
    /// Canonical compiled JSON-LD `@graph` assembled from `sources`.
    pub artifact_json: String,
}

/// Verified offline bundle handle whose fields remain private to prevent forgery.
#[derive(Debug)]
pub struct VerifiedBundle {
    manifest: BundleManifest,
    digest: String,
    artifact: Value,
}

impl VerifiedBundle {
    /// Return the verified bundle manifest.
    pub fn manifest(&self) -> &BundleManifest {
        &self.manifest
    }

    /// Return the verified lowercase hex SHA-256 manifest digest.
    pub fn digest(&self) -> &str {
        &self.digest
    }

    /// Return the verified canonical JSON-LD artifact value.
    pub fn artifact(&self) -> &Value {
        &self.artifact
    }
}

fn source_hashes(sources: &BTreeMap<String, String>) -> BTreeMap<String, String> {
    sources
        .iter()
        .map(|(name, raw)| (name.clone(), sha256_hex(raw.as_bytes())))
        .collect()
}

fn closure_hash(root: &str, hashes: &BTreeMap<String, String>) -> Result<String, RuntimeError> {
    canonical_digest(&json!({
        "root": root,
        "source_hashes": hashes,
    }))
}

fn assemble_canonical_graph(
    root: &str,
    sources: &BTreeMap<String, String>,
) -> Result<String, RuntimeError> {
    if !sources.contains_key(root) {
        return Err(RuntimeError::Parse(format!(
            "offline bundle root {root:?} is absent from sources"
        )));
    }
    let mut nodes = Vec::new();
    let mut seen_ids: BTreeMap<String, String> = BTreeMap::new();
    let mut register_node = |source_name: &str, node: Value| -> Result<(), RuntimeError> {
        if let Some(id_val) = node.get("@id") {
            let Some(id) = id_val.as_str().filter(|s| !s.trim().is_empty()) else {
                return Err(RuntimeError::Parse(format!(
                    "bundle source {source_name:?} contains a non-string or blank @id"
                )));
            };
            if let Some(first_source) = seen_ids.insert(id.to_owned(), source_name.to_owned()) {
                return Err(RuntimeError::Parse(format!(
                    "conflicting_node_id: duplicate @id {id:?} defined in bundle sources {first_source:?} and {source_name:?}"
                )));
            }
        }
        nodes.push(node);
        Ok(())
    };
    for (name, raw) in sources {
        let doc = parse_validated_value(raw)
            .map_err(|err| RuntimeError::Parse(format!("bundle source {name:?}: {err}")))?;
        validate_graph_buffered_fields(&doc, &format!("$.sources.{name}"))?;
        if let Some(arr) = doc.get("@graph").and_then(Value::as_array) {
            for node in arr {
                if !node.is_object() {
                    return Err(RuntimeError::Parse(format!(
                        "bundle source {name:?} contains a non-object @graph entry"
                    )));
                }
                register_node(name, node.clone())?;
            }
        } else if doc.is_object() {
            register_node(name, doc)?;
        } else {
            return Err(RuntimeError::Parse(format!(
                "bundle source {name:?} must be a JSON object or @graph document"
            )));
        }
    }
    let assembled = json!({ "@graph": nodes });
    let _ = Graph::from_payload(&assembled)?;
    let bytes = canonical_json_bytes(&assembled)?;
    let artifact_json = String::from_utf8(bytes)
        .map_err(|err| RuntimeError::Parse(format!("canonical graph is not UTF-8: {err}")))?;
    // Ensure the assembled {"@graph":[...]} bytes satisfy the exact strict
    // loader bounds (including serde_json's nesting limit) before returning.
    validate_json(&artifact_json).map_err(|err| {
        RuntimeError::Parse(format!(
            "assembled offline bundle artifact fails strict admission: {err}"
        ))
    })?;
    Ok(artifact_json)
}

/// Build a deterministic offline policy bundle from named JSON-LD sources.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] if `root` is missing, any source fails
/// strict JSON admission, or the graph cannot be assembled.
pub fn build_offline_bundle(
    root: &str,
    sources: &BTreeMap<String, String>,
) -> Result<OfflinePolicyBundle, RuntimeError> {
    let artifact_json = assemble_canonical_graph(root, sources)?;
    let hashes = source_hashes(sources);
    let members = hashes
        .iter()
        .map(|(name, digest)| {
            (
                name.clone(),
                BundleMemberLocation::Inline {
                    content_sha256: digest.clone(),
                },
            )
        })
        .collect();
    let manifest = BundleManifest {
        format: OFFLINE_BUNDLE_FORMAT.to_owned(),
        root: root.to_owned(),
        runtime: runtime_identity(),
        source_closure_sha256: closure_hash(root, &hashes)?,
        source_hashes: hashes,
        artifact_sha256: sha256_hex(artifact_json.as_bytes()),
        members,
    };
    let manifest_sha256 = canonical_digest(&manifest)?;
    Ok(OfflinePolicyBundle {
        manifest,
        manifest_sha256,
        sources: sources.clone(),
        artifact_json,
    })
}

fn validate_buffered_bundle_fields(value: &Value) -> Result<(), RuntimeError> {
    if let Some(members) = value
        .pointer("/manifest/members")
        .and_then(Value::as_object)
    {
        for (name, location) in members {
            let path = format!("$.manifest.members.{name}");
            let allowed: &[&str] = match location.get("kind").and_then(Value::as_str) {
                Some("inline") => &["kind", "content_sha256"],
                Some("external_blob") => &["kind", "blob_ref", "byte_size"],
                other => {
                    return Err(RuntimeError::Parse(format!(
                        "unsupported member location kind {other:?} at {path}"
                    )));
                }
            };
            require_keys(location, allowed, &path)?;
        }
    }
    Ok(())
}

/// Verify an offline policy bundle against an external SHA-256 digest pin.
///
/// Checks the external digest pin, format, compiled runtime + `Cargo.lock`
/// identity, source hashes and closure digest, member pin integrity, artifact
/// digest, strict JSON admission of the artifact, and a full canonical rebuild
/// from the supplied source closure.
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] on any integrity, identity, or rebuild mismatch.
pub fn verify_offline_bundle(
    bundle: &OfflinePolicyBundle,
    expected_digest: &str,
) -> Result<VerifiedBundle, RuntimeError> {
    if !is_lowercase_sha256_hex(expected_digest) {
        return Err(RuntimeError::Parse(
            "expected bundle digest must be 64 lowercase hexadecimal characters".into(),
        ));
    }
    let computed_manifest_digest = canonical_digest(&bundle.manifest)?;
    if computed_manifest_digest != expected_digest || bundle.manifest_sha256 != expected_digest {
        return Err(RuntimeError::Parse(
            "bundle_digest_mismatch: manifest differs from caller's expected bundle digest".into(),
        ));
    }
    let manifest = &bundle.manifest;
    if manifest.format != OFFLINE_BUNDLE_FORMAT {
        return Err(RuntimeError::Parse(format!(
            "unsupported_format: expected {OFFLINE_BUNDLE_FORMAT}"
        )));
    }
    if manifest.runtime != runtime_identity() {
        return Err(RuntimeError::Parse(
            "runtime_mismatch: bundle requires a different runtime version or Cargo.lock".into(),
        ));
    }
    let hashes = source_hashes(&bundle.sources);
    if hashes != manifest.source_hashes
        || closure_hash(&manifest.root, &hashes)? != manifest.source_closure_sha256
    {
        return Err(RuntimeError::Parse(
            "source_digest_mismatch: source bytes or closure differ from manifest".into(),
        ));
    }
    if manifest.members.len() != hashes.len() {
        return Err(RuntimeError::Parse(
            "member_set_mismatch: manifest members differ from source closure".into(),
        ));
    }
    for (name, expected_hash) in &hashes {
        match manifest.members.get(name) {
            Some(BundleMemberLocation::Inline { content_sha256 })
                if content_sha256 == expected_hash => {}
            Some(BundleMemberLocation::ExternalBlob {
                blob_ref,
                byte_size,
            }) if blob_ref == expected_hash
                && bundle
                    .sources
                    .get(name)
                    .is_some_and(|raw| u64::try_from(raw.len()).ok() == Some(*byte_size)) => {}
            _ => {
                return Err(RuntimeError::Parse(format!(
                    "member_digest_mismatch: member {name:?} disagrees with source bytes"
                )));
            }
        }
    }
    if sha256_hex(bundle.artifact_json.as_bytes()) != manifest.artifact_sha256 {
        return Err(RuntimeError::Parse(
            "artifact_digest_mismatch: artifact JSON bytes differ from manifest".into(),
        ));
    }
    let artifact = parse_validated_value(&bundle.artifact_json)?;
    validate_graph_buffered_fields(&artifact, "$.artifact")?;
    let _ = Graph::from_payload(&artifact)?;
    let rebuilt = assemble_canonical_graph(&manifest.root, &bundle.sources)?;
    if rebuilt != bundle.artifact_json {
        return Err(RuntimeError::Parse(
            "rebuild_mismatch: artifact does not match a canonical rebuild of the source closure"
                .into(),
        ));
    }
    Ok(VerifiedBundle {
        manifest: manifest.clone(),
        digest: expected_digest.to_owned(),
        artifact,
    })
}

/// Strictly parse and verify an offline policy bundle from raw JSON text.
///
/// Rejects duplicate keys, reserved-but-unimplemented wire fields, unknown
/// struct fields (via `serde_ignored`), and unknown fields inside buffered
/// tagged enum variants before running [`verify_offline_bundle`].
///
/// # Errors
///
/// Returns [`RuntimeError::Parse`] if admission or offline verification fails.
pub fn load_offline_bundle(
    raw: &str,
    expected_digest: &str,
) -> Result<VerifiedBundle, RuntimeError> {
    let value = parse_validated_value(raw)?;
    validate_buffered_bundle_fields(&value)?;
    let bundle: OfflinePolicyBundle = deserialize_validated(raw, "offline policy bundle")?;
    verify_offline_bundle(&bundle, expected_digest)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_sources() -> BTreeMap<String, String> {
        BTreeMap::from([
            (
                "root".to_owned(),
                r#"{"@graph":[{"@id":"urn:example:a","@type":"rkaf:Assertion"}]}"#.to_owned(),
            ),
            (
                "dep".to_owned(),
                r#"{"@graph":[{"@id":"urn:example:w","@type":"rkaf:GeneratedWorkProduct","rkaf:justifiedByAssertion":"urn:example:a"}]}"#.to_owned(),
            ),
        ])
    }

    #[test]
    fn duplicate_json_keys_are_rejected_at_every_depth() {
        for raw in [
            r#"{"a":1,"a":2}"#,
            r#"{"outer":{"x":1,"x":2}}"#,
            r#"{"items":[{"k":1,"k":2}]}"#,
            r#"{"a":1} {"b":2}"#,
        ] {
            let err = validate_json(raw).unwrap_err();
            assert!(
                matches!(err, RuntimeError::Parse(_)),
                "expected Parse error for {raw}, got {err:?}"
            );
        }
        assert!(validate_json_bytes(b"\xef\xbb\xbf{}").is_err());
        assert!(validate_json(r#"{"a":1,"b":[{"a":2}]}"#).is_ok());
    }

    #[test]
    fn reserved_unimplemented_wire_fields_fail_closed_even_when_null() {
        for field in [
            "assessment_date",
            "assessmentDate",
            "rkaf:assessmentDate",
            "knowledge_time",
            "knowledgeTime",
            "rkaf:knowledgeTime",
        ] {
            for val in ["null", "\"2026-01-01\""] {
                let top_level = format!(
                    r#"{{"@type":"rkaf:BehaviorTestCase","rkaf:behaviorContract":"rkaf:CascadeClosureV1","rkaf:input":{{"@graph":[]}},"{field}":{val}}}"#
                );
                let err = parse_test_case(&top_level).unwrap_err();
                assert!(
                    err.to_string().contains("reserved and unimplemented"),
                    "top-level {field}={val} error={err}"
                );

                let nested = format!(
                    r#"{{"@type":"rkaf:BehaviorTestCase","rkaf:behaviorContract":"rkaf:CascadeClosureV1","rkaf:input":{{"@graph":[{{"@id":"a","@type":"rkaf:Assertion","{field}":{val}}}]}}}}"#
                );
                let err = parse_test_case(&nested).unwrap_err();
                assert!(
                    err.to_string().contains("reserved and unimplemented"),
                    "nested {field}={val} error={err}"
                );
            }
        }
    }

    #[test]
    fn serde_ignored_rejects_unknown_envelope_and_resolution_context_fields() {
        let unknown_top = r#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
            "rkaf:cascadeSeed": "A",
            "rkaf:input": {"@graph": []},
            "unexpectedField": true
        }"#;
        let err = parse_test_case(unknown_top).unwrap_err();
        assert!(err.to_string().contains("unexpectedField"), "err={err}");

        let unknown_ctx = r#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:ConceptResolutionWithConflict",
            "rkaf:subjectConcept": "c1",
            "rkaf:evaluationTime": "2026-01-01T00:00:00Z",
            "rkaf:input": {"@graph": []},
            "resolutionContext": {"cacheStatus": "rkaf:fresh", "bogusKnob": 42}
        }"#;
        let err = parse_test_case(unknown_ctx).unwrap_err();
        assert!(err.to_string().contains("bogusKnob"), "err={err}");
    }

    #[test]
    fn buffered_enum_unknown_fields_are_rejected_in_selectors_and_bundles() {
        let bad_selector = r#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:PointInTimeException",
            "rkaf:input": {
                "@graph": [{
                    "@id": "urn:example:frag",
                    "@type": "rkaf:SourceFragment",
                    "oa:hasSelector": [{
                        "@type": "oa:TextQuoteSelector",
                        "oa:exact": "hello",
                        "sneakyExtra": "should-fail"
                    }]
                }]
            }
        }"#;
        let err = parse_test_case(bad_selector).unwrap_err();
        assert!(err.to_string().contains("sneakyExtra"), "err={err}");

        let bad_literal = r#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:PointInTimeException",
            "rkaf:input": {
                "@graph": [{
                    "@id": "urn:example:a",
                    "@type": "rkaf:ValueAssertion",
                    "rkaf:assertsValue": {
                        "@type": "xsd:date",
                        "@value": "2026-01-01",
                        "extraLiteralKey": 1
                    }
                }]
            }
        }"#;
        let err = parse_test_case(bad_literal).unwrap_err();
        assert!(err.to_string().contains("extraLiteralKey"), "err={err}");

        let bundle = build_offline_bundle("root", &sample_sources()).unwrap();
        let mut raw_val = serde_json::to_value(&bundle).unwrap();
        raw_val["manifest"]["members"]["root"]
            .as_object_mut()
            .unwrap()
            .insert("unknownBufferedField".to_owned(), json!("smuggled"));
        let raw_json = serde_json::to_string(&raw_val).unwrap();
        let err = load_offline_bundle(&raw_json, &bundle.manifest_sha256).unwrap_err();
        assert!(
            err.to_string().contains("unknownBufferedField"),
            "err={err}"
        );
    }

    #[test]
    fn cargo_lock_pins_runtime_version_and_direct_dependencies() {
        let lock = include_str!("../../Cargo.lock");
        let identity = runtime_identity();
        assert_eq!(identity.crate_name, "rkaf-runtime");
        assert_eq!(identity.crate_version, env!("CARGO_PKG_VERSION"));
        assert_eq!(
            identity.dependency_lock_sha256,
            sha256_hex(include_bytes!("../../Cargo.lock"))
        );
        assert!(is_lowercase_sha256_hex(&identity.dependency_lock_sha256));

        let runtime_pkgs: Vec<_> = lock
            .split("[[package]]")
            .filter(|pkg| pkg.lines().any(|line| line == "name = \"rkaf-runtime\""))
            .collect();
        assert_eq!(runtime_pkgs.len(), 1, "expected one rkaf-runtime lock entry");
        let expected_ver = format!("version = \"{}\"", env!("CARGO_PKG_VERSION"));
        assert!(
            runtime_pkgs[0].lines().any(|line| line == expected_ver),
            "Cargo.lock rkaf-runtime version must match CARGO_PKG_VERSION"
        );

        let mut in_deps = false;
        let mut direct_deps: Vec<(String, Option<String>)> = Vec::new();
        for line in runtime_pkgs[0].lines() {
            let trimmed = line.trim();
            if trimmed == "dependencies = [" {
                in_deps = true;
                continue;
            }
            if in_deps {
                if trimmed == "]" {
                    break;
                }
                if let Some(entry) = trimmed
                    .trim_end_matches(',')
                    .strip_prefix('"')
                    .and_then(|s| s.strip_suffix('"'))
                {
                    let mut parts = entry.split_whitespace();
                    let dep_name = parts.next().unwrap_or(entry).to_owned();
                    let dep_ver = parts.next().map(str::to_owned);
                    direct_deps.push((dep_name, dep_ver));
                }
            }
        }
        assert!(
            !direct_deps.is_empty(),
            "Cargo.lock rkaf-runtime entry must list direct dependencies"
        );

        for dep in [
            "chrono",
            "semver",
            "serde",
            "serde_ignored",
            "serde_json",
            "sha2",
            "thiserror",
        ] {
            let Some((_, expected_dep_ver)) = direct_deps.iter().find(|(name, _)| name == dep)
            else {
                panic!(
                    "direct dependency {dep} missing from rkaf-runtime dependencies in Cargo.lock: {direct_deps:?}"
                );
            };
            let target_name = format!("name = \"{dep}\"");
            let target_ver = expected_dep_ver
                .as_deref()
                .map(|v| format!("version = \"{v}\""));
            let entries: Vec<_> = lock
                .split("[[package]]")
                .filter(|pkg| {
                    pkg.lines().any(|line| line == target_name)
                        && target_ver
                            .as_deref()
                            .map_or(true, |ver| pkg.lines().any(|line| line == ver))
                })
                .collect();
            assert_eq!(
                entries.len(),
                1,
                "expected exactly one resolved Cargo.lock entry for direct dependency {dep} ({expected_dep_ver:?})"
            );
            let checksum_line = entries[0]
                .lines()
                .find_map(|line| {
                    line.strip_prefix("checksum = \"")
                        .and_then(|s| s.strip_suffix('"'))
                })
                .unwrap_or_else(|| {
                    panic!("locked dependency {dep} must carry an immutable checksum pin")
                });
            assert!(
                is_lowercase_sha256_hex(checksum_line),
                "locked dependency {dep} checksum must be 64 lowercase hex chars"
            );
        }
    }

    #[test]
    fn offline_bundle_builds_deterministically_and_verifies_offline() {
        let sources = sample_sources();
        let first = build_offline_bundle("root", &sources).unwrap();
        let second = build_offline_bundle("root", &sources).unwrap();
        assert_eq!(
            canonical_json_bytes(&first).unwrap(),
            canonical_json_bytes(&second).unwrap()
        );
        let raw = String::from_utf8(canonical_json_bytes(&first).unwrap()).unwrap();
        let verified = load_offline_bundle(&raw, &first.manifest_sha256).unwrap();
        assert_eq!(verified.digest(), first.manifest_sha256);
        assert_eq!(verified.manifest().source_hashes.len(), 2);
        let graph = Graph::from_payload(verified.artifact()).unwrap();
        assert_eq!(graph.len(), 2);
    }

    #[test]
    fn offline_bundle_enforces_assembled_loader_depth_bound_on_single_node_and_graph_sources() {
        // serde_json allows 127 nested containers (128 decrements remaining_depth to 0).
        // Assembling a single-node source wraps it in {"@graph": [ ... ]}, adding 2 containers.
        let nested_array = |depth: usize| -> String {
            format!("{}0{}", "[".repeat(depth), "]".repeat(depth))
        };

        // 1. Single-node source at depth 125 (1 object + 124 arrays) -> assembled depth 127 (accepted).
        let mut single_ok = BTreeMap::new();
        single_ok.insert(
            "root".to_owned(),
            format!(
                r#"{{"@id":"urn:example:deep-ok","@type":"rkaf:Assertion","x":{}}}"#,
                nested_array(124)
            ),
        );
        let bundle_ok = build_offline_bundle("root", &single_ok).unwrap();
        let raw_ok = String::from_utf8(canonical_json_bytes(&bundle_ok).unwrap()).unwrap();
        let verified_ok = load_offline_bundle(&raw_ok, &bundle_ok.manifest_sha256).unwrap();
        assert_eq!(Graph::from_payload(verified_ok.artifact()).unwrap().len(), 1);

        // 2. Single-node source at depth 126 (1 object + 125 arrays) parses standalone,
        //    but assembling {"@graph": [...]} pushes it to 128 containers -> refused at build time!
        let mut single_too_deep = BTreeMap::new();
        let single_deep_json = format!(
            r#"{{"@id":"urn:example:deep-fail","@type":"rkaf:Assertion","x":{}}}"#,
            nested_array(125)
        );
        assert!(validate_json(&single_deep_json).is_ok());
        single_too_deep.insert("root".to_owned(), single_deep_json);
        let err = build_offline_bundle("root", &single_too_deep).unwrap_err();
        assert!(
            err.to_string().contains("recursion limit")
                || err.to_string().contains("strict admission"),
            "unexpected error for near-limit single-node bundle: {err}"
        );

        // 3. @graph source at assembled depth 127 builds & loads cleanly; 128 fails at admission.
        let mut graph_ok = BTreeMap::new();
        graph_ok.insert(
            "root".to_owned(),
            format!(
                r#"{{"@graph":[{{"@id":"urn:example:g-ok","@type":"rkaf:Assertion","x":{}}}]}}"#,
                nested_array(124)
            ),
        );
        let g_bundle = build_offline_bundle("root", &graph_ok).unwrap();
        let g_raw = String::from_utf8(canonical_json_bytes(&g_bundle).unwrap()).unwrap();
        assert!(load_offline_bundle(&g_raw, &g_bundle.manifest_sha256).is_ok());

        let mut graph_too_deep = BTreeMap::new();
        graph_too_deep.insert(
            "root".to_owned(),
            format!(
                r#"{{"@graph":[{{"@id":"urn:example:g-fail","@type":"rkaf:Assertion","x":{}}}]}}"#,
                nested_array(125)
            ),
        );
        assert!(build_offline_bundle("root", &graph_too_deep).is_err());
    }

    #[test]
    fn offline_bundle_rejects_tampering_relabeling_and_runtime_mismatch() {
        let original = build_offline_bundle("root", &sample_sources()).unwrap();

        // Malformed expected digest is refused.
        assert!(verify_offline_bundle(&original, "not-a-sha256").is_err());

        // Tampered artifact bytes fail artifact_digest_mismatch.
        let mut tampered_artifact = original.clone();
        tampered_artifact.artifact_json.push(' ');
        let err = verify_offline_bundle(&tampered_artifact, &original.manifest_sha256).unwrap_err();
        assert!(err.to_string().contains("artifact_digest_mismatch"), "{err}");

        // Tampered source bytes fail source_digest_mismatch.
        let mut tampered_source = original.clone();
        tampered_source
            .sources
            .get_mut("dep")
            .unwrap()
            .push(' ');
        let err = verify_offline_bundle(&tampered_source, &original.manifest_sha256).unwrap_err();
        assert!(err.to_string().contains("source_digest_mismatch"), "{err}");

        // Runtime lock mismatch fails even when manifest_sha256 is recomputed.
        let mut wrong_runtime = original.clone();
        wrong_runtime.manifest.runtime.dependency_lock_sha256 = "0".repeat(64);
        wrong_runtime.manifest_sha256 = canonical_digest(&wrong_runtime.manifest).unwrap();
        let err = verify_offline_bundle(&wrong_runtime, &original.manifest_sha256).unwrap_err();
        assert!(err.to_string().contains("bundle_digest_mismatch"), "{err}");
        let err = verify_offline_bundle(&wrong_runtime, &wrong_runtime.manifest_sha256).unwrap_err();
        assert!(err.to_string().contains("runtime_mismatch"), "{err}");

        // Rehashing changed sources cannot relabel a stale compiled artifact.
        let mut relabeled = original.clone();
        relabeled.sources.insert(
            "dep".to_owned(),
            r#"{"@graph":[{"@id":"urn:example:w2","@type":"rkaf:GeneratedWorkProduct","rkaf:justifiedByAssertion":"urn:example:a"}]}"#.to_owned(),
        );
        let new_hashes = source_hashes(&relabeled.sources);
        relabeled.manifest.source_closure_sha256 =
            closure_hash(&relabeled.manifest.root, &new_hashes).unwrap();
        relabeled.manifest.members = new_hashes
            .iter()
            .map(|(name, digest)| {
                (
                    name.clone(),
                    BundleMemberLocation::Inline {
                        content_sha256: digest.clone(),
                    },
                )
            })
            .collect();
        relabeled.manifest.source_hashes = new_hashes;
        relabeled.manifest_sha256 = canonical_digest(&relabeled.manifest).unwrap();
        let err = verify_offline_bundle(&relabeled, &relabeled.manifest_sha256).unwrap_err();
        assert!(err.to_string().contains("rebuild_mismatch"), "{err}");
    }

    #[test]
    fn text_position_selector_with_coordinate_system_is_admitted_and_unknown_rejected() {
        let valid_inline_and_ref = r#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
            "rkaf:cascadeSeed": "urn:example:frag",
            "rkaf:input": {
                "@graph": [
                    {
                        "@id": "urn:example:frag",
                        "@type": "rkaf:SourceFragment",
                        "oa:hasSelector": [
                            "urn:example:pos-ref",
                            {
                                "@type": "oa:TextPositionSelector",
                                "oa:start": 10,
                                "oa:end": 42,
                                "rkaf:coordinateSystem": "rkaf:unicode-codepoint"
                            }
                        ]
                    },
                    {
                        "@id": "urn:example:pos-ref",
                        "@type": "oa:TextPositionSelector",
                        "oa:start": 100,
                        "oa:end": 140,
                        "rkaf:coordinateSystem": "rkaf:utf8-byte"
                    }
                ]
            }
        }"#;
        assert!(parse_test_case(valid_inline_and_ref).is_ok());

        let unknown_on_pos = r#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
            "rkaf:cascadeSeed": "urn:example:frag",
            "rkaf:input": {
                "@graph": [{
                    "@id": "urn:example:pos",
                    "@type": ["oa:TextPositionSelector", "rkaf:Selector"],
                    "oa:start": 10,
                    "oa:end": 42,
                    "rkaf:coordinateSystem": "rkaf:unicode-codepoint",
                    "bogusOffsetField": true
                }]
            }
        }"#;
        let err = parse_test_case(unknown_on_pos).unwrap_err();
        assert!(err.to_string().contains("bogusOffsetField"), "err={err}");

        // Single-node rkaf:input (no @graph wrapper) still runs buffered field checks.
        let single_node_bad = r#"{
            "@type": "rkaf:BehaviorTestCase",
            "rkaf:behaviorContract": "rkaf:CascadeClosureV1",
            "rkaf:cascadeSeed": "urn:example:sel",
            "rkaf:input": {
                "@id": "urn:example:sel",
                "@type": ["oa:TextQuoteSelector"],
                "oa:exact": "hello",
                "smuggledSingleNodeField": 1
            }
        }"#;
        let err = parse_test_case(single_node_bad).unwrap_err();
        assert!(
            err.to_string().contains("smuggledSingleNodeField"),
            "err={err}"
        );
    }

    #[test]
    fn offline_bundle_rejects_conflicting_node_ids_and_external_blob_size_drift() {
        let conflicting_sources = BTreeMap::from([
            (
                "mod_a".to_owned(),
                r#"{"@graph":[{"@id":"urn:example:shared","@type":"rkaf:Assertion","rkaf:usageEligibility":"rkaf:officialUse"}]}"#
                    .to_owned(),
            ),
            (
                "mod_b".to_owned(),
                r#"{"@graph":[{"@id":"urn:example:shared","@type":"rkaf:Assertion","rkaf:usageEligibility":"rkaf:notEligible"}]}"#
                    .to_owned(),
            ),
        ]);
        let build_err = build_offline_bundle("mod_a", &conflicting_sources).unwrap_err();
        let build_msg = build_err.to_string();
        assert!(
            build_msg.contains("conflicting_node_id")
                && build_msg.contains("mod_a")
                && build_msg.contains("mod_b"),
            "expected both source names in collision error, got: {build_msg}"
        );

        // Construct a signed bundle bypassing build_offline_bundle and confirm load_offline_bundle rejects it too.
        let hashes = source_hashes(&conflicting_sources);
        let artifact_json = r#"{"@graph":[{"@id":"urn:example:shared","@type":"rkaf:Assertion","rkaf:usageEligibility":"rkaf:officialUse"},{"@id":"urn:example:shared","@type":"rkaf:Assertion","rkaf:usageEligibility":"rkaf:notEligible"}]}"#.to_owned();
        let members = hashes
            .iter()
            .map(|(name, digest)| {
                (
                    name.clone(),
                    BundleMemberLocation::Inline {
                        content_sha256: digest.clone(),
                    },
                )
            })
            .collect();
        let manifest = BundleManifest {
            format: OFFLINE_BUNDLE_FORMAT.to_owned(),
            root: "mod_a".to_owned(),
            runtime: runtime_identity(),
            source_closure_sha256: closure_hash("mod_a", &hashes).unwrap(),
            source_hashes: hashes,
            artifact_sha256: sha256_hex(artifact_json.as_bytes()),
            members,
        };
        let manifest_sha256 = canonical_digest(&manifest).unwrap();
        let hand_crafted = OfflinePolicyBundle {
            manifest,
            manifest_sha256: manifest_sha256.clone(),
            sources: conflicting_sources,
            artifact_json,
        };
        let raw = String::from_utf8(canonical_json_bytes(&hand_crafted).unwrap()).unwrap();
        let load_err = load_offline_bundle(&raw, &manifest_sha256).unwrap_err();
        let load_msg = load_err.to_string();
        assert!(
            load_msg.contains("conflicting_node_id")
                && load_msg.contains("mod_a")
                && load_msg.contains("mod_b"),
            "load_offline_bundle must reject conflicting @id across sources: {load_msg}"
        );

        // ExternalBlob member checks exact byte_size alongside blob_ref.
        let mut ext_bundle = build_offline_bundle("root", &sample_sources()).unwrap();
        let root_raw_len = u64::try_from(ext_bundle.sources["root"].len()).unwrap();
        let root_hash = ext_bundle.manifest.source_hashes["root"].clone();
        ext_bundle.manifest.members.insert(
            "root".to_owned(),
            BundleMemberLocation::ExternalBlob {
                blob_ref: root_hash.clone(),
                byte_size: root_raw_len,
            },
        );
        ext_bundle.manifest_sha256 = canonical_digest(&ext_bundle.manifest).unwrap();
        assert!(verify_offline_bundle(&ext_bundle, &ext_bundle.manifest_sha256).is_ok());

        ext_bundle.manifest.members.insert(
            "root".to_owned(),
            BundleMemberLocation::ExternalBlob {
                blob_ref: root_hash,
                byte_size: root_raw_len.saturating_add(1),
            },
        );
        ext_bundle.manifest_sha256 = canonical_digest(&ext_bundle.manifest).unwrap();
        let size_err = verify_offline_bundle(&ext_bundle, &ext_bundle.manifest_sha256).unwrap_err();
        assert!(size_err.to_string().contains("member_digest_mismatch"), "{size_err}");
    }
}
