//! Citation normalization and additive-vs-modifying cascade scope pruning.
//!
//! Legislative and regulatory citations nest hierarchically: `7 USC 2015`
//! contains `7 USC 2015(d)(2)(A)`, and `7 CFR 273` contains `7 CFR 273.3`.
//! Treating every prefix match as an impacted dependency fans a single
//! additive edit on a parent section out to every existing child rule.
//!
//! Scope rule for an amendment operation targeting `op_target`:
//! - A rule whose citation equals `op_target` is always affected.
//! - An ancestor rule whose citation strictly contains `op_target` is always
//!   affected, because it encodes the broader scope edited by the operation.
//! - A descendant rule strictly nested under `op_target` is affected only by
//!   modifying operations (`strike`, `strike-insert`, `amend-to-read`,
//!   `repeal`, `redesignate`). Additive operations (`add-end`, `insert-after`,
//!   `insert-before`) append new provisions and do not alter existing children.
// Rust guideline compliant 2026-02-21

use serde::{Deserialize, Serialize};

use crate::errors::RuntimeError;

/// Bill or regulatory amendment operation driving cascade blast-radius pruning.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum AmendmentOperation {
    /// Append new text at the end of the target provision.
    AddEnd,
    /// Insert new text immediately after a target anchor.
    InsertAfter,
    /// Insert new text immediately before a target anchor.
    InsertBefore,
    /// Strike existing text within the target provision.
    Strike,
    /// Strike existing text and insert replacement text.
    StrikeInsert,
    /// Replace the target provision in full ("amended to read as follows").
    AmendToRead,
    /// Repeal the target provision.
    Repeal,
    /// Redesignate/renumber existing subdivisions within the target provision.
    Redesignate,
}

/// All additive operations that append new text without altering existing children.
pub const ADDITIVE_OPERATIONS: &[AmendmentOperation] = &[
    AmendmentOperation::AddEnd,
    AmendmentOperation::InsertAfter,
    AmendmentOperation::InsertBefore,
];

/// All modifying operations that rewrite, strike, repeal, or renumber existing text.
pub const MODIFYING_OPERATIONS: &[AmendmentOperation] = &[
    AmendmentOperation::Strike,
    AmendmentOperation::StrikeInsert,
    AmendmentOperation::AmendToRead,
    AmendmentOperation::Repeal,
    AmendmentOperation::Redesignate,
];

impl AmendmentOperation {
    /// Parse a canonical kebab-case amendment operation name.
    ///
    /// # Errors
    ///
    /// Returns [`RuntimeError::MalformedTestCase`] if `raw` is not one of the
    /// eight recognized additive or modifying operation kinds.
    pub fn parse(raw: &str) -> Result<Self, RuntimeError> {
        match raw.trim() {
            "add-end" => Ok(Self::AddEnd),
            "insert-after" => Ok(Self::InsertAfter),
            "insert-before" => Ok(Self::InsertBefore),
            "strike" => Ok(Self::Strike),
            "strike-insert" => Ok(Self::StrikeInsert),
            "amend-to-read" => Ok(Self::AmendToRead),
            "repeal" => Ok(Self::Repeal),
            "redesignate" => Ok(Self::Redesignate),
            other => Err(RuntimeError::MalformedTestCase(format!(
                "unsupported cascade amendment operation {other:?}"
            ))),
        }
    }

    /// Return the canonical kebab-case wire name of this operation.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::AddEnd => "add-end",
            Self::InsertAfter => "insert-after",
            Self::InsertBefore => "insert-before",
            Self::Strike => "strike",
            Self::StrikeInsert => "strike-insert",
            Self::AmendToRead => "amend-to-read",
            Self::Repeal => "repeal",
            Self::Redesignate => "redesignate",
        }
    }

    /// Return `true` if this operation only appends new provisions.
    pub const fn is_additive(self) -> bool {
        matches!(self, Self::AddEnd | Self::InsertAfter | Self::InsertBefore)
    }

    /// Return `true` if this operation can alter or renumber existing descendants.
    pub const fn is_modifying(self) -> bool {
        !self.is_additive()
    }
}

fn match_dotted_abbrev(tail: &str, first: u8, second: u8, third: u8) -> Option<usize> {
    let bytes = tail.as_bytes();
    if bytes.first().copied() != Some(first) || bytes.get(1).copied() != Some(b'.') {
        return None;
    }
    let mut index: usize = 2;
    for expected in [second, third] {
        while let Some(ch) = tail.get(index..).and_then(|s| s.chars().next()) {
            if ch.is_whitespace() {
                index = index.saturating_add(ch.len_utf8());
            } else {
                break;
            }
        }
        if bytes.get(index).copied() != Some(expected)
            || bytes.get(index.saturating_add(1)).copied() != Some(b'.')
        {
            return None;
        }
        index = index.saturating_add(2);
    }
    Some(index)
}

fn consume_whitespace(tail: &str, start: usize) -> usize {
    let mut index = start;
    while let Some(ch) = tail.get(index..).and_then(|s| s.chars().next()) {
        if ch.is_whitespace() {
            index = index.saturating_add(ch.len_utf8());
        } else {
            break;
        }
    }
    index
}

fn match_irc_prefix(tail: &str) -> Option<usize> {
    if !tail.starts_with("IRC") {
        return None;
    }
    let after_irc = consume_whitespace(tail, 3);
    if after_irc == 3 {
        return None;
    }
    let after_marker = if let Some(rest) = tail.get(after_irc..) {
        if rest.starts_with("section") {
            let after_section = consume_whitespace(tail, after_irc.saturating_add(7));
            if after_section > after_irc.saturating_add(7) {
                after_section
            } else {
                return None;
            }
        } else if rest.starts_with('§') {
            consume_whitespace(tail, after_irc.saturating_add('§'.len_utf8()))
        } else {
            after_irc
        }
    } else {
        return None;
    };
    let next_byte = tail.as_bytes().get(after_marker).copied()?;
    next_byte.is_ascii_digit().then_some(after_marker)
}

/// Normalize statutory and regulatory citation spellings to a canonical form.
///
/// Collapses dotted `U.S.C.` / `C.F.R.` variants, expands `IRC` / `IRC section`
/// / `IRC §` citations to Title 26 `26 USC`, strips section symbols (`§`), and
/// normalizes runs of whitespace.
pub fn normalize_citation(citation: &str) -> String {
    if citation.is_empty() {
        return String::new();
    }
    let mut normalized = String::with_capacity(citation.len());
    let mut index: usize = 0;
    let mut prev_is_word = false;

    while let Some(tail) = citation.get(index..) {
        let Some(ch) = tail.chars().next() else {
            break;
        };
        if !prev_is_word {
            if let Some(len) = match_dotted_abbrev(tail, b'U', b'S', b'C') {
                normalized.push_str("USC");
                index = index.saturating_add(len);
                prev_is_word = true;
                continue;
            }
            if let Some(len) = match_dotted_abbrev(tail, b'C', b'F', b'R') {
                normalized.push_str("CFR");
                index = index.saturating_add(len);
                prev_is_word = true;
                continue;
            }
            if let Some(len) = match_irc_prefix(tail) {
                normalized.push_str("26 USC ");
                index = index.saturating_add(len);
                prev_is_word = false;
                continue;
            }
        }
        if ch == '§' {
            normalized.push(' ');
            prev_is_word = false;
        } else {
            normalized.push(ch);
            prev_is_word = ch.is_alphanumeric() || ch == '_';
        }
        index = index.saturating_add(ch.len_utf8());
    }

    normalized
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

/// Structured citation key bridging display spellings (`40 CFR 60.1`,
/// `7 USC 2015(d)(2)(A)`, `IRC § 63`) and canonical Rulespec regulatory URNs
/// (`urn:rkaf:us:cfr:40:60.1`, `urn:rkaf:us:usc:7:2015:d`).
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum ParsedCitation {
    /// U.S. Code of Federal Regulations part, optional section, and subdivisions.
    UsCfr {
        /// Title number without leading zeros (e.g. `"40"`).
        title: String,
        /// Lowercased part token (e.g. `"60"`, `"15a"`, `"101-1"`).
        part: String,
        /// Optional lowercased section suffix after `.` (e.g. `"1"`, `"5375a"`).
        section: Option<String>,
        /// Lowercased structural subdivisions (e.g. `["a", "2"]`).
        subdivisions: Vec<String>,
    },
    /// U.S. Code title, section, and subdivisions.
    UsUsc {
        /// Title number without leading zeros (e.g. `"7"`, `"26"`).
        title: String,
        /// Lowercased section token (e.g. `"2015"`, `"1070a"`).
        section: String,
        /// Lowercased structural subdivisions (e.g. `["d", "2", "a"]`).
        subdivisions: Vec<String>,
    },
    /// Fallback normalized citation outside the US CFR/USC grammars.
    Other(String),
}

fn strip_leading_zeros(digits: &str) -> Option<String> {
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() {
        return None;
    }
    Some(trimmed.to_owned())
}

fn parse_paren_subdivisions(mut rest: &str) -> Option<Vec<String>> {
    let mut subs = Vec::new();
    rest = rest.trim();
    while !rest.is_empty() {
        let after_open = rest.strip_prefix('(')?;
        let close = after_open.find(')')?;
        let token = after_open.get(..close)?.trim();
        if token.is_empty() {
            return None;
        }
        subs.push(token.to_ascii_lowercase());
        rest = after_open.get(close.saturating_add(1)..)?.trim();
    }
    Some(subs)
}

fn split_base_and_parens(raw: &str) -> Option<(&str, Vec<String>)> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Some(paren_pos) = trimmed.find('(') {
        let base = trimmed.get(..paren_pos)?.trim();
        let subs = parse_paren_subdivisions(trimmed.get(paren_pos..)?)?;
        if base.is_empty() {
            return None;
        }
        Some((base, subs))
    } else {
        Some((trimmed, Vec::new()))
    }
}

fn parse_cfr_part_and_section(raw: &str) -> Option<(String, Option<String>)> {
    if let Some((part, section)) = raw.split_once('.') {
        if part.is_empty() || section.is_empty() || section.contains('.') {
            return None;
        }
        Some((part.to_ascii_lowercase(), Some(section.to_ascii_lowercase())))
    } else {
        if raw.is_empty() {
            return None;
        }
        Some((raw.to_ascii_lowercase(), None))
    }
}

fn parse_urn_citation(normalized: &str) -> Option<ParsedCitation> {
    if let Some(rest) = normalized.strip_prefix("urn:rkaf:us:cfr:") {
        let mut parts = rest.split(':');
        let title = strip_leading_zeros(parts.next()?)?;
        let part_sec = parts.next()?;
        let (base, mut subdivisions) = split_base_and_parens(part_sec)?;
        let (part, section) = parse_cfr_part_and_section(base)?;
        for extra in parts {
            let trimmed = extra.trim();
            if trimmed.is_empty() {
                return None;
            }
            subdivisions.push(trimmed.to_ascii_lowercase());
        }
        return Some(ParsedCitation::UsCfr {
            title,
            part,
            section,
            subdivisions,
        });
    }
    if let Some(rest) = normalized.strip_prefix("urn:rkaf:us:usc:") {
        let mut parts = rest.split(':');
        let title = strip_leading_zeros(parts.next()?)?;
        let sec_raw = parts.next()?;
        let (section, mut subdivisions) = split_base_and_parens(sec_raw)?;
        for extra in parts {
            let trimmed = extra.trim();
            if trimmed.is_empty() {
                return None;
            }
            subdivisions.push(trimmed.to_ascii_lowercase());
        }
        return Some(ParsedCitation::UsUsc {
            title,
            section: section.to_ascii_lowercase(),
            subdivisions,
        });
    }
    None
}

fn parse_display_citation(normalized: &str) -> Option<ParsedCitation> {
    let mut words = normalized.splitn(3, ' ');
    let title_raw = words.next()?;
    let body_kind = words.next()?;
    let remainder = words.next()?.trim();
    let title = strip_leading_zeros(title_raw)?;
    match body_kind {
        "CFR" => {
            let (base, subdivisions) = split_base_and_parens(remainder)?;
            let (part, section) = parse_cfr_part_and_section(base)?;
            Some(ParsedCitation::UsCfr {
                title,
                part,
                section,
                subdivisions,
            })
        }
        "USC" => {
            let (section, subdivisions) = split_base_and_parens(remainder)?;
            Some(ParsedCitation::UsUsc {
                title,
                section: section.to_ascii_lowercase(),
                subdivisions,
            })
        }
        _ => None,
    }
}

/// Parse a statutory or regulatory citation into its comparison key.
///
/// Unifies:
/// - canonical `rkaf:us-cfr` (`urn:rkaf:us:cfr:<title>:<part>[.<section>]`) and
///   section-level `rkaf:us-usc` (`urn:rkaf:us:usc:<title>:<section>`) URNs
///   defined in `spec/rkaf-rulemaking.md` §5.2;
/// - the `rkaf:CascadeClosureScopedV1` colon-delimited U.S. Code subdivision
///   input extension (`urn:rkaf:us:usc:<title>:<section>:<subdiv>[:...]`)
///   specified in `spec/rkaf-behavior.md` §2.7; and
/// - normalized display citations (`40 CFR 60.1`, `7 U.S.C. § 2015(d)`,
///   `IRC § 63`)
///
/// onto one structured key so mixed-format cascade scopes match reliably.
pub fn parse_citation(citation: &str) -> ParsedCitation {
    let normalized = normalize_citation(citation);
    if normalized.is_empty() {
        return ParsedCitation::Other(String::new());
    }
    if let Some(parsed) = parse_urn_citation(&normalized) {
        return parsed;
    }
    if let Some(parsed) = parse_display_citation(&normalized) {
        return parsed;
    }
    ParsedCitation::Other(normalized)
}

fn parsed_is_ancestor(anc: &ParsedCitation, desc: &ParsedCitation) -> bool {
    match (anc, desc) {
        (
            ParsedCitation::UsCfr {
                title: at,
                part: ap,
                section: asec,
                subdivisions: asubs,
            },
            ParsedCitation::UsCfr {
                title: dt,
                part: dp,
                section: dsec,
                subdivisions: dsubs,
            },
        ) => {
            if at != dt || ap != dp {
                return false;
            }
            match (asec, dsec) {
                (None, Some(_)) => asubs.is_empty(),
                (None, None) => {
                    asubs.len() < dsubs.len() && dsubs.starts_with(asubs.as_slice())
                }
                (Some(a), Some(d)) if a == d => {
                    asubs.len() < dsubs.len() && dsubs.starts_with(asubs.as_slice())
                }
                _ => false,
            }
        }
        (
            ParsedCitation::UsUsc {
                title: at,
                section: asec,
                subdivisions: asubs,
            },
            ParsedCitation::UsUsc {
                title: dt,
                section: dsec,
                subdivisions: dsubs,
            },
        ) => {
            at == dt
                && asec == dsec
                && asubs.len() < dsubs.len()
                && dsubs.starts_with(asubs.as_slice())
        }
        (ParsedCitation::Other(a), ParsedCitation::Other(d)) => {
            if a.is_empty() || d.is_empty() || a == d {
                return false;
            }
            let Some(rest) = d.strip_prefix(a.as_str()) else {
                return false;
            };
            rest.starts_with('(')
                || rest.starts_with('.')
                || (a.starts_with("urn:") && rest.starts_with(':'))
        }
        _ => false,
    }
}

/// Return `true` iff `descendant` is strictly nested inside `ancestor`.
///
/// Both arguments are parsed onto a shared citation key covering display
/// citations (`40 CFR 60`, `7 U.S.C. § 2015(d)`), canonical regulatory URNs
/// (`urn:rkaf:us:cfr:40:60.1`, section-level `urn:rkaf:us:usc:7:2015`), and
/// the scoped-cascade U.S. Code subdivision input extension
/// (`urn:rkaf:us:usc:7:2015:d`; `spec/rkaf-behavior.md` §2.7), preventing false
/// prefix matches such as `7 USC 201` matching `7 USC 2015`.
pub fn is_ancestor(ancestor: &str, descendant: &str) -> bool {
    let anc = parse_citation(ancestor);
    let desc = parse_citation(descendant);
    parsed_is_ancestor(&anc, &desc)
}

/// Return `true` iff an amendment operation on `op_target` affects `rule_citation`.
///
/// Exact matches and ancestor scopes are affected by every operation. Descendant
/// citations are affected only by modifying operations, never additive ones.
pub fn op_affects_citation(
    rule_citation: &str,
    op_target: &str,
    operation: AmendmentOperation,
) -> bool {
    let rule = parse_citation(rule_citation);
    let target = parse_citation(op_target);
    if matches!(&rule, ParsedCitation::Other(s) if s.is_empty())
        || matches!(&target, ParsedCitation::Other(s) if s.is_empty())
    {
        return false;
    }
    if rule == target {
        return true;
    }
    if parsed_is_ancestor(&rule, &target) {
        return true;
    }
    if parsed_is_ancestor(&target, &rule) {
        return operation.is_modifying();
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_collapses_usc_cfr_irc_and_section_symbols() {
        assert_eq!(
            normalize_citation("20 U.S.C. 1070a(b)(5)"),
            "20 USC 1070a(b)(5)"
        );
        assert_eq!(
            normalize_citation("20 U. S. C. § 1070a(b)(5)"),
            "20 USC 1070a(b)(5)"
        );
        assert_eq!(normalize_citation("7 C.F.R. § 273.3(a)"), "7 CFR 273.3(a)");
        assert_eq!(
            normalize_citation("IRC section 63(c)(5)"),
            "26 USC 63(c)(5)"
        );
        assert_eq!(normalize_citation("IRC § 24(h)"), "26 USC 24(h)");
        assert_eq!(normalize_citation("IRC §24(h)"), "26 USC 24(h)");
        assert_eq!(normalize_citation("IRC 32(a)"), "26 USC 32(a)");
        // Word boundaries prevent mangling unrelated tokens.
        assert_eq!(normalize_citation("CIRC 63"), "CIRC 63");
        assert_eq!(normalize_citation("IRC section alpha"), "IRC section alpha");
    }

    #[test]
    fn ancestor_checks_require_structural_delimiters() {
        assert!(is_ancestor("7 USC 2015", "7 USC 2015(d)(2)(A)"));
        assert!(is_ancestor("7 CFR 273", "7 CFR 273.3"));
        assert!(is_ancestor("26 U.S.C. § 32", "IRC section 32(a)(1)"));
        assert!(is_ancestor(
            "urn:rkaf:us:cfr:7:273",
            "urn:rkaf:us:cfr:7:273.3"
        ));
        assert!(is_ancestor(
            "urn:rkaf:us:usc:7:2015",
            "urn:rkaf:us:usc:7:2015:d"
        ));
        // Mixed canonical URN and human-readable display citations share one parsed key.
        assert!(is_ancestor("40 CFR 60", "urn:rkaf:us:cfr:40:60.1"));
        assert!(is_ancestor("urn:rkaf:us:cfr:40:60", "40 C.F.R. § 60.1(a)"));
        assert!(is_ancestor("7 USC 2015", "urn:rkaf:us:usc:7:2015:d"));
        assert!(is_ancestor("urn:rkaf:us:usc:7:2015", "7 U.S.C. § 2015(d)(2)(A)"));
        assert!(is_ancestor("IRC section 63", "urn:rkaf:us:usc:26:63:c:5"));
        assert_eq!(
            parse_citation("40 CFR 60.1"),
            parse_citation("urn:rkaf:us:cfr:40:60.1")
        );
        assert_eq!(
            parse_citation("7 U.S.C. § 2015"),
            parse_citation("urn:rkaf:us:usc:7:2015")
        );
        assert!(!is_ancestor("40 CFR 60.1", "urn:rkaf:us:cfr:40:60.10"));
        assert!(!is_ancestor("7 USC 2015", "7 USC 2015"));
        assert!(!is_ancestor("7 USC 201", "7 USC 2015"));
        assert!(!is_ancestor("7 CFR 273.3", "7 CFR 273.30"));
        assert!(!is_ancestor("", "7 USC 2015"));
    }

    #[test]
    fn additive_ops_prune_descendants_while_modifying_ops_propagate() {
        let parent = "7 U.S.C. § 2015";
        let child = "7 USC 2015(d)(2)(A)";
        let grand_parent = "7 CFR 273";
        let sub_section = "7 CFR 273.3(a)";

        for op in ADDITIVE_OPERATIONS {
            assert!(op.is_additive());
            assert!(!op.is_modifying());
            // Exact match and ancestor scopes are always affected.
            assert!(op_affects_citation(parent, "7 USC 2015", *op));
            assert!(op_affects_citation(grand_parent, sub_section, *op));
            // Existing descendants are NOT impacted by additive parent edits.
            assert!(
                !op_affects_citation(child, parent, *op),
                "additive op {} must not mark descendant {child} impacted",
                op.as_str()
            );
            assert!(!op_affects_citation(sub_section, grand_parent, *op));
            // Unrelated citations are never impacted.
            assert!(!op_affects_citation("7 USC 2016", parent, *op));
        }

        for op in MODIFYING_OPERATIONS {
            assert!(op.is_modifying());
            assert!(!op.is_additive());
            assert!(op_affects_citation(parent, "7 USC 2015", *op));
            assert!(op_affects_citation(grand_parent, sub_section, *op));
            // Modifying parent edits propagate to existing descendants.
            assert!(
                op_affects_citation(child, parent, *op),
                "modifying op {} must propagate to descendant {child}",
                op.as_str()
            );
            assert!(op_affects_citation(sub_section, grand_parent, *op));
            assert!(!op_affects_citation("7 USC 2016", parent, *op));
        }
    }

    #[test]
    fn unknown_operation_fails_closed() {
        assert!(AmendmentOperation::parse("append-ish").is_err());
        assert!(AmendmentOperation::parse("").is_err());
    }
}
