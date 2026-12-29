use clap::ValueEnum;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::libs::api::{now, Api};
use crate::libs::commands::{age, table};
use crate::libs::error::{CliError, Result};
use crate::libs::output;

#[derive(Debug, Clone, Deserialize)]
pub struct Grant {
    pub id: String,
    pub seq: u64,
    pub kind: String,
    #[serde(default)]
    pub target: Value,
    #[serde(default)]
    pub reason: String,
    pub status: String,
    #[serde(default)]
    pub code: Option<String>,
    #[serde(default)]
    pub mode: Option<String>,
    #[serde(default)]
    pub expires_at: Option<i64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
pub enum Mode {
    /// One call, then the grant is used up.
    Once,
    /// For the grant window the api holds, an hour by default.
    Timed,
    /// Until the Run ends.
    Run,
}

impl Mode {
    fn name(self) -> &'static str {
        match self {
            Mode::Once => "once",
            Mode::Timed => "timed",
            Mode::Run => "run",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Answer {
    Allow(Mode),
    Deny,
    Revoke,
}

pub fn target(grant: &Grant) -> String {
    let field = |name: &str| grant.target.get(name).and_then(Value::as_str);
    match grant.kind.as_str() {
        "network" => match (field("protocol"), field("host")) {
            (Some(protocol), Some(host)) => format!("{protocol}://{host}"),
            _ => "-".into(),
        },
        "mcp" => match (field("server"), field("tool")) {
            (Some(server), Some(tool)) if tool != "*" => format!("{server}/{tool}"),
            (Some(server), _) => format!("{server}/*"),
            _ => "-".into(),
        },
        "shell" => field("capability").unwrap_or("-").into(),
        _ => "-".into(),
    }
}

/// The agent wrote the reason: nothing in it may steer the terminal.
pub fn plain(text: &str) -> String {
    text.chars()
        .map(|c| if c.is_control() || is_bidi(c) { ' ' } else { c })
        .collect()
}

fn is_bidi(c: char) -> bool {
    matches!(c, '\u{200b}'..='\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
}

pub fn term(grant: &Grant, clock: i64) -> String {
    match (grant.status.as_str(), grant.mode.as_deref()) {
        ("allowed", Some("timed")) => {
            let left = grant.expires_at.unwrap_or(clock) - clock;
            format!("timed, {} left", age(left))
        }
        ("allowed", Some(mode)) => mode.into(),
        ("refused", _) => grant.code.clone().unwrap_or_default(),
        _ => String::new(),
    }
}

pub fn rows(grants: &[Grant], clock: i64) -> String {
    let mut rows = vec![vec![
        "SEQ".into(),
        "KIND".into(),
        "TARGET".into(),
        "STATUS".into(),
        "TERM".into(),
        "REASON".into(),
    ]];
    for grant in grants {
        rows.push(vec![
            grant.seq.to_string(),
            grant.kind.clone(),
            plain(&target(grant)),
            grant.status.clone(),
            term(grant, clock),
            plain(&grant.reason),
        ]);
    }
    table(&rows)
}

/// A grant is named by its seq within the Run or by its id.
pub fn find<'a>(grants: &'a [Grant], wanted: &str) -> Result<&'a Grant> {
    let seq = wanted.trim_start_matches('#').parse::<u64>().ok();
    grants
        .iter()
        .find(|grant| grant.id == wanted || Some(grant.seq) == seq)
        .ok_or_else(|| CliError::Usage(format!("the Run has no grant {wanted}")))
}

pub async fn list(api: &mut Api, run_id: &str) -> Result<()> {
    let grants: Vec<Grant> = api.get(&["runs", run_id, "grants"], &[]).await?;
    output::text(rows(&grants, now()))?;
    Ok(())
}

pub async fn answer(api: &mut Api, run_id: &str, wanted: &str, answer: Answer) -> Result<()> {
    let grants: Vec<Grant> = api.get(&["runs", run_id, "grants"], &[]).await?;
    let grant = find(&grants, wanted)?;
    let (action, body) = match answer {
        Answer::Allow(mode) => ("allow", json!({"mode": mode.name()})),
        Answer::Deny => ("deny", json!({})),
        Answer::Revoke => ("revoke", json!({})),
    };
    let decided: Grant = api
        .post(&["runs", run_id, "grants", &grant.id, action], &body, &[])
        .await?;
    let term = term(&decided, now());
    let term = if term.is_empty() {
        term
    } else {
        format!(" ({term})")
    };
    output::line(format_args!(
        "#{} {} {} is {}{term}",
        decided.seq,
        decided.kind,
        plain(&target(&decided)),
        decided.status
    ))?;
    Ok(())
}

#[cfg(test)]
mod tests;
