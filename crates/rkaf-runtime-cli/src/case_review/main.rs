//! Compares recorded rule versions against a local Rulespec policy.
// Rust guideline compliant 2026-02-21

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]

mod case;
mod evidence;
mod policy;
mod report;

use std::io::{self, Write};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use clap::{Args, Parser, Subcommand, ValueEnum};
use policy::{Policy, PolicyOverrides};
use report::{compare, write_report, Report};
use serde::{de::DeserializeOwned, Serialize};

#[derive(Debug, Parser)]
#[command(
    version,
    about = "Compare recorded rule versions against a local Rulespec policy"
)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Import a CSV and write an offline case comparison.
    Compare(Box<Compare>),
    /// Read one saved case without its batch and shared archive.
    Case {
        /// JSON produced by compare or saved from the batch browser report.
        #[arg(long)]
        report: PathBuf,
        /// Exact case ID from the saved comparison.
        #[arg(long)]
        case_id: Option<String>,
        /// Saved record number. Use this to disambiguate duplicate case IDs.
        #[arg(long)]
        record_number: Option<usize>,
        /// Output format for the one-case view.
        #[arg(long, value_enum, default_value = "json")]
        format: CaseFormat,
    },
    /// Resolve the receipt reference within a single-case JSON file.
    Evidence {
        /// JSON produced by the case command or its browser view.
        #[arg(long)]
        case_record: PathBuf,
        /// The opaque filing receipt reference carried by this case.
        #[arg(long)]
        reference: String,
    },
    /// Export a saved report with analyst dispositions.
    Export {
        /// JSON downloaded from the report view.
        #[arg(long)]
        report: PathBuf,
        /// New directory for the exported report.
        #[arg(long)]
        out: PathBuf,
    },
}

#[derive(Clone, Copy, Debug, ValueEnum)]
enum CaseFormat {
    Json,
    Html,
    Text,
}

#[derive(Debug, Args)]
struct Compare {
    /// Rulespec policy graph or a point-in-time behavior fixture.
    #[arg(long)]
    policy: PathBuf,
    /// Selection settings for the exact policy bytes.
    #[arg(long)]
    selection: Option<PathBuf>,
    /// Optional proposed Rulespec policy to evaluate against the same cases.
    #[arg(long)]
    proposed: Option<PathBuf>,
    /// Selection settings for the proposed policy.
    #[arg(long, requires = "proposed")]
    proposed_selection: Option<PathBuf>,
    /// Retained assertion ID at the start of the rule history.
    #[arg(long)]
    subject: Option<String>,
    /// Evaluation anchor, for example rkaf:applicationSubmissionTime.
    #[arg(long)]
    anchor: Option<String>,
    /// BridgeConsumerRegistration ID.
    #[arg(long)]
    consumer: Option<String>,
    /// Review time as an RFC 3339 timestamp.
    #[arg(long)]
    as_of: Option<String>,
    /// UTF-8 CSV with a header.
    #[arg(long)]
    cases: PathBuf,
    /// JSON object mapping the report field names to CSV headers.
    #[arg(long)]
    map: Option<PathBuf>,
    /// Curated directory of local text or Markdown filing evidence.
    #[arg(long)]
    evidence_dir: Option<PathBuf>,
    /// Plain name of the filing event defined by the approved policy.
    #[arg(long)]
    filing_event: Option<String>,
    /// Time zone used for the reported local dates, such as America/New_York.
    #[arg(long)]
    time_zone: Option<String>,
    /// New directory for the report.
    #[arg(long)]
    out: PathBuf,
}

fn run_compare(args: Compare) -> Result<()> {
    let overrides = PolicyOverrides {
        subject: args.subject.as_deref(),
        anchor: args.anchor.as_deref(),
        consumer: args.consumer.as_deref(),
        as_of: args.as_of.as_deref(),
    };
    let baseline = Policy::read(&args.policy, args.selection.as_deref(), &overrides)?;
    let proposed = args
        .proposed
        .as_ref()
        .map(|path| Policy::read(path, args.proposed_selection.as_deref(), &overrides))
        .transpose()?;
    let report = compare(
        &args.cases,
        args.map.as_deref(),
        args.evidence_dir.as_deref(),
        &baseline,
        proposed.as_ref(),
        case::CaseContext {
            filing_event: args.filing_event,
            time_zone: args.time_zone,
        },
    )?;
    save(report, &args.out)
}

fn save(mut report: Report, out: &Path) -> Result<()> {
    write_report(&mut report, out).with_context(|| format!("Write report to {}", out.display()))?;
    println!("Reviewed {} case row(s).", report.rows.len());
    println!("Open {}", out.join("index.html").display());
    Ok(())
}

fn read_json<T: DeserializeOwned>(path: &Path) -> Result<T> {
    let bytes = std::fs::read(path).with_context(|| format!("Read {}", path.display()))?;
    rkaf_runtime::admission::parse_json_bytes(&bytes)
        .with_context(|| format!("Parse {}", path.display()))
}

fn print_json(value: &impl Serialize) -> Result<()> {
    let mut output = io::stdout().lock();
    serde_json::to_writer(&mut output, value)?;
    writeln!(output)?;
    Ok(())
}

fn main() -> Result<()> {
    match Cli::parse().command {
        Command::Compare(args) => run_compare(*args),
        Command::Case {
            report,
            case_id,
            record_number,
            format,
        } => {
            let mut report: Report = read_json(&report)?;
            report.reconcile()?;
            let row = case::select(&report, case_id.as_deref(), record_number)?;
            let excerpt = case::excerpt(&report, row);
            match format {
                CaseFormat::Json => print_json(&excerpt),
                CaseFormat::Html => {
                    print!("{}", case::html(&excerpt)?);
                    Ok(())
                }
                CaseFormat::Text => {
                    println!("{}", excerpt.explanation);
                    Ok(())
                }
            }
        }
        Command::Evidence {
            case_record,
            reference,
        } => {
            let excerpt = read_json(&case_record)?;
            print_json(case::resolve(&excerpt, &reference)?)
        }
        Command::Export { report, out } => save(read_json(&report)?, &out),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn unique_temp_dir(label: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "rkaf-case-review-{label}-{}-{nanos}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn read_json_round_trips_saved_report_and_excerpt_and_refuses_unknown_or_duplicate_fields()
    -> Result<()> {
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let policy = Policy::read(
            &repo.join("fixtures/behavior/point-in-time-filing-date.jsonld"),
            None,
            &PolicyOverrides {
                subject: None,
                anchor: None,
                consumer: None,
                as_of: Some("2026-11-18T12:00:00Z"),
            },
        )?;
        let mut report = compare(
            &repo.join("examples/case-date/cases.csv"),
            None,
            None,
            &policy,
            Some(&policy),
            case::CaseContext::default(),
        )?;

        let dir = unique_temp_dir("saved-json");
        let out_dir = dir.join("out");
        write_report(&mut report, &out_dir)?;

        // 1. Saved report.json round-trips cleanly through read_json::<Report>.
        let report_path = out_dir.join("report.json");
        let loaded_report: Report = read_json(&report_path)?;
        assert_eq!(loaded_report.rows.len(), report.rows.len());

        // Malformed saved report with an unknown field fails closed.
        let mut bad_report: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&report_path)?)?;
        bad_report
            .as_object_mut()
            .unwrap()
            .insert("unexpectedReportField".into(), serde_json::json!(true));
        let bad_report_path = dir.join("bad-report.json");
        std::fs::write(&bad_report_path, serde_json::to_vec(&bad_report)?)?;
        let err = read_json::<Report>(&bad_report_path).unwrap_err();
        assert!(
            format!("{err:#}").contains("unexpectedReportField"),
            "expected unknown-field refusal for saved report, got: {err:#}"
        );

        // 2. Saved CaseExcerpt round-trips cleanly through read_json::<case::CaseExcerpt>.
        let row = case::select(&loaded_report, None, Some(1))?;
        let excerpt = case::excerpt(&loaded_report, row);
        let excerpt_path = dir.join("excerpt.json");
        std::fs::write(&excerpt_path, serde_json::to_vec(&excerpt)?)?;
        let loaded_excerpt: case::CaseExcerpt = read_json(&excerpt_path)?;
        assert_eq!(loaded_excerpt.explanation, excerpt.explanation);

        // Malformed saved excerpt with an unknown field and duplicate key both fail closed.
        let mut bad_excerpt: serde_json::Value = serde_json::to_value(&excerpt)?;
        bad_excerpt
            .as_object_mut()
            .unwrap()
            .insert("rogueExcerptKey".into(), serde_json::json!("x"));
        let bad_excerpt_path = dir.join("bad-excerpt.json");
        std::fs::write(&bad_excerpt_path, serde_json::to_vec(&bad_excerpt)?)?;
        let err = read_json::<case::CaseExcerpt>(&bad_excerpt_path).unwrap_err();
        assert!(
            format!("{err:#}").contains("rogueExcerptKey"),
            "expected unknown-field refusal for saved excerpt, got: {err:#}"
        );

        let dup_excerpt_path = dir.join("dup-excerpt.json");
        std::fs::write(
            &dup_excerpt_path,
            br#"{"version":1,"version":1}"#,
        )?;
        let dup_err = read_json::<case::CaseExcerpt>(&dup_excerpt_path).unwrap_err();
        assert!(
            format!("{dup_err:#}").contains("duplicate"),
            "expected duplicate-key refusal for saved excerpt, got: {dup_err:#}"
        );

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
