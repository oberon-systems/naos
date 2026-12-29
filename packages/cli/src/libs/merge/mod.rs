pub mod pick;

use std::io::{self, BufRead};

use serde_json::{json, Value};

use crate::libs::api::models::{CheckpointSummary, Report, Review, Run};
use crate::libs::api::Api;
use crate::libs::content::{self, SHOWN};
use crate::libs::diff;
use crate::libs::error::{CliError, Result};
use crate::libs::output;
use pick::{Picker, Step};

const OPEN: [&str; 3] = ["requested", "collecting", "waiting"];

/// What the operator asked for on the command line.
#[derive(Debug, Clone, Default)]
pub struct Choice {
    pub list: bool,
    pub diff: Option<String>,
    pub all: bool,
    pub paths: Vec<String>,
    pub resolve: Vec<String>,
    pub reject: bool,
    pub interactive: bool,
}

impl Choice {
    fn decides(&self) -> bool {
        self.all || !self.paths.is_empty() || !self.resolve.is_empty()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Target {
    Final,
    Checkpoint(u64),
}

impl Target {
    fn base(self, run: &str) -> Vec<String> {
        match self {
            Self::Final => vec!["runs".into(), run.into(), "merge".into()],
            Self::Checkpoint(seq) => vec![
                "runs".into(),
                run.into(),
                "checkpoints".into(),
                seq.to_string(),
            ],
        }
    }

    fn decide(self, run: &str) -> Vec<String> {
        match self {
            Self::Final => self.base(run),
            Self::Checkpoint(_) => [self.base(run), vec!["merge".into()]].concat(),
        }
    }

    fn reject(self, run: &str) -> Vec<String> {
        [self.base(run), vec!["reject".into()]].concat()
    }

    fn content(self, run: &str, index: usize) -> Vec<String> {
        let tail = vec!["entries".into(), index.to_string(), "content".into()];
        [self.base(run), tail].concat()
    }

    fn name(self) -> String {
        match self {
            Self::Final => "the merge".into(),
            Self::Checkpoint(seq) => format!("checkpoint {seq}"),
        }
    }
}

fn borrowed(segments: &[String]) -> Vec<&str> {
    segments.iter().map(String::as_str).collect()
}

async fn load(api: &mut Api, target: Target, run: &str) -> Result<Review> {
    api.get(&borrowed(&target.base(run)), &[]).await
}

pub fn report_text(report: &Report) -> String {
    let mut out = format!(
        "applied {}, skipped {}, exported {}, backed up {}\n",
        report.applied.len(),
        report.skipped.len(),
        report.exported.len(),
        report.backed_up.len()
    );
    for path in &report.exported {
        out.push_str(&format!("  exported {path}\n"));
    }
    for path in &report.backed_up {
        out.push_str(&format!("  backed up {path}\n"));
    }
    out
}

/// The diff of one entry, read from the runner that holds its copy.
pub async fn show(
    api: &mut Api,
    target: Target,
    run: &str,
    review: &Review,
    index: usize,
) -> Result<String> {
    let entry = review
        .entries
        .as_ref()
        .and_then(|entries| entries.get(index))
        .filter(|entry| entry.readable())
        .ok_or_else(|| CliError::Usage(format!("entry {index} has no content to show")))?;
    let mut socket = api
        .socket(&borrowed(&target.content(run, index)), &[])
        .await?;
    let host = content::read(&mut socket, "host", SHOWN).await?;
    let agent = content::read(&mut socket, "agent", SHOWN).await?;
    let _ = socket.close(None).await;
    let truncated = host.truncated() || agent.truncated();
    Ok(format!(
        "{}\n{}",
        entry.path,
        diff::render(host.bytes(), agent.bytes(), truncated)
    ))
}

enum Picked {
    Decision(Value),
    Reject,
    Leave,
}

async fn interact(api: &mut Api, target: Target, run: &str, review: &Review) -> Result<Picked> {
    let entries = review.entries.clone().unwrap_or_default();
    let mut picker = Picker::new(entries, review.conflicts.clone().unwrap_or_default());
    output::text(picker.table())?;
    output::ask(pick::HELP);
    let stdin = io::stdin();
    let mut line = String::new();
    loop {
        output::ask("merge> ");
        line.clear();
        if stdin.lock().read_line(&mut line)? == 0 {
            return Ok(Picked::Leave);
        }
        match picker.step(&line) {
            Step::Show(text) => output::text(text)?,
            Step::Diff(index) => match show(api, target, run, review, index).await {
                Ok(text) => output::text(text)?,
                Err(err) => output::note(err),
            },
            Step::Merge(body, added) => {
                if !added.is_empty() {
                    output::note(format_args!(
                        "also merging what the selection needs: {}",
                        added.join(", ")
                    ));
                }
                return Ok(Picked::Decision(body));
            }
            Step::Reject => return Ok(Picked::Reject),
            Step::Quit => return Ok(Picked::Leave),
        }
    }
}

fn from_args(review: &Review, choice: &Choice) -> Result<Value> {
    let entries = review.entries.clone().unwrap_or_default();
    let mut picker = Picker::new(entries, review.conflicts.clone().unwrap_or_default());
    if choice.all {
        picker.select_all();
    } else {
        picker.select_only(&choice.paths).map_err(CliError::Usage)?;
    }
    for item in &choice.resolve {
        let (path, how) = item
            .rsplit_once('=')
            .ok_or_else(|| CliError::Usage(format!("{item} is not PATH=take|skip|export")))?;
        picker.resolve(path, how).map_err(CliError::Usage)?;
    }
    let (body, added) = picker.decision().map_err(CliError::Usage)?;
    if !added.is_empty() {
        output::note(format_args!(
            "also merging what the selection needs: {}",
            added.join(", ")
        ));
    }
    Ok(body)
}

/// Shows, decides and waits until the runner has applied the decision.
async fn review(api: &mut Api, target: Target, run: &str, choice: &Choice) -> Result<()> {
    let mut said = String::new();
    let mut decided = false;
    loop {
        let review = load(api, target, run).await?;
        if let Some(report) = &review.report {
            output::text(report_text(report))?;
            return Ok(());
        }
        let status = review.status.as_deref().unwrap_or("waiting");
        match status {
            "rejected" | "cancelled" => {
                output::line(format_args!("{} was {status}", target.name()))?;
                return Ok(());
            }
            "failed" => {
                let reason = review.reason.as_deref().unwrap_or("no reason given");
                return Err(CliError::State(format!(
                    "{} failed: {reason}",
                    target.name()
                )));
            }
            _ => {}
        }
        if let (Some(entries), true) = (&review.entries, choice.list || choice.diff.is_some()) {
            let picker = Picker::new(
                entries.clone(),
                review.conflicts.clone().unwrap_or_default(),
            );
            match &choice.diff {
                None => output::text(picker.table())?,
                Some(wanted) => {
                    let index = picker
                        .find(wanted)
                        .ok_or_else(|| CliError::Usage(format!("{wanted} is not an entry")))?;
                    output::text(show(api, target, run, &review, index).await?)?;
                }
            }
            return Ok(());
        }
        let waiting = if matches!(status, "requested" | "collecting") {
            Some("collecting the changes")
        } else if review.decision.is_some() {
            Some("waiting for the runner to apply the decision")
        } else if review.entries.is_none() {
            Some("waiting for the diff")
        } else {
            None
        };
        if let Some(what) = waiting {
            if said != what {
                output::note(format_args!("{}: {what}", target.name()));
                said = what.to_string();
            }
            tokio::time::sleep(api.poll).await;
            continue;
        }
        said.clear();
        let conflicts = review.conflicts.clone().unwrap_or_default();
        if decided && !choice.interactive {
            for conflict in &conflicts {
                output::note(format_args!(
                    "conflict on {}: {}",
                    conflict.path, conflict.reason
                ));
            }
            return Err(CliError::Usage(
                "the runner found conflicts: resolve them with --resolve PATH=take|skip|export"
                    .into(),
            ));
        }
        let picked = if choice.reject {
            Picked::Reject
        } else if choice.decides() {
            Picked::Decision(from_args(&review, choice)?)
        } else if choice.interactive {
            interact(api, target, run, &review).await?
        } else {
            let picker = Picker::new(review.entries.clone().unwrap_or_default(), conflicts);
            output::text(picker.table())?;
            return Err(CliError::Usage(
                "choose with --all, --path or --reject, or run it in a terminal".into(),
            ));
        };
        match picked {
            Picked::Decision(body) => {
                let _: Value = api.post(&borrowed(&target.decide(run)), &body, &[]).await?;
            }
            Picked::Reject => {
                let _: Value = api
                    .post(&borrowed(&target.reject(run)), &json!({}), &[])
                    .await?;
            }
            Picked::Leave => return Ok(()),
        }
        decided = true;
    }
}

/// The final merge of a stopped Run; a stop still collecting is waited for.
pub async fn final_merge(api: &mut Api, run: &str, choice: &Choice) -> Result<()> {
    let mut said = false;
    let current = loop {
        let current: Run = api.get(&["runs", run], &[]).await?;
        if !matches!(current.status.as_str(), "STOPPING" | "COLLECTING") {
            break current;
        }
        if !said {
            output::note(format_args!(
                "{run} is {}: waiting for its diff",
                current.status
            ));
            said = true;
        }
        tokio::time::sleep(api.poll).await;
    };
    match current.status.as_str() {
        "WAITING_MERGE" | "COMPLETED" => review(api, Target::Final, run, choice).await,
        "STARTED" => Err(CliError::Usage(format!(
            "{run} is still running: stop it first, or merge --now for a checkpoint"
        ))),
        status => Err(CliError::Usage(format!(
            "{run} is {status}: nothing to merge"
        ))),
    }
}

/// A merge while the Run goes on: the open checkpoint, or a new one.
pub async fn checkpoint_merge(api: &mut Api, run: &str, choice: &Choice) -> Result<()> {
    let listed: Vec<CheckpointSummary> = api.get(&["runs", run, "checkpoints"], &[]).await?;
    let seq = match listed
        .iter()
        .find(|item| OPEN.contains(&item.status.as_str()))
    {
        Some(open) => {
            output::note(format_args!("checkpoint {} is open", open.seq));
            open.seq
        }
        None => {
            let made: Review = api
                .post(&["runs", run, "checkpoints"], &json!({}), &[])
                .await?;
            let seq = made
                .seq
                .ok_or_else(|| CliError::State("the api named no checkpoint".into()))?;
            output::note(format_args!("checkpoint {seq} requested"));
            seq
        }
    };
    review(api, Target::Checkpoint(seq), run, choice).await
}

#[cfg(test)]
mod tests;
