use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, Clone, Deserialize)]
pub struct Issued {
    pub credential: String,
    pub key: String,
    pub expires_at: i64,
    pub must_change: bool,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Me {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub features: Vec<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct RunnerRef {
    pub name: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct MergeSummary {
    pub changed: u64,
    pub conflicts: u64,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Run {
    pub id: String,
    pub seq: u64,
    pub status: String,
    #[serde(default)]
    pub status_reason: Option<String>,
    #[serde(default)]
    pub runner: Option<RunnerRef>,
    #[serde(default)]
    pub merge: Option<MergeSummary>,
    #[serde(default)]
    pub suspended_at: Option<i64>,
    pub created_at: i64,
}

impl Run {
    /// A suspended Run is STARTED to the api, with its VM paused.
    pub fn shown_status(&self) -> &str {
        if self.suspended_at.is_some() {
            "SUSPENDED"
        } else {
            &self.status
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
pub struct ActiveRun {
    pub id: String,
    pub status: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Profile {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub active_run: Option<ActiveRun>,
    #[serde(default)]
    pub runs_total: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Image {
    pub id: String,
    pub version: String,
    pub digest: String,
    #[serde(default)]
    pub name: Option<String>,
    pub created_at: i64,
    #[serde(default)]
    pub tags: Vec<String>,
}

impl Image {
    /// An image the API states no tags for boots agents, as every image did before tags.
    pub fn boots_agents(&self) -> bool {
        self.tags.is_empty() || self.tags.iter().any(|tag| tag == "agent")
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct Entry {
    pub path: String,
    pub change: String,
    pub kind: String,
    #[serde(default)]
    pub from: Option<String>,
    #[serde(default)]
    pub size: Option<u64>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub sensitive: bool,
    #[serde(default)]
    pub skipped_before: bool,
}

impl Entry {
    pub fn live(&self) -> bool {
        self.change != "rejected"
    }

    pub fn readable(&self) -> bool {
        self.live() && self.kind == "file"
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct Conflict {
    pub path: String,
    pub reason: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
pub struct Report {
    #[serde(default)]
    pub applied: Vec<String>,
    #[serde(default)]
    pub skipped: Vec<String>,
    #[serde(default)]
    pub exported: Vec<String>,
    #[serde(default)]
    pub backed_up: Vec<String>,
}

/// The final merge of a Run and a checkpoint read the same way.
#[derive(Debug, Clone, Deserialize)]
pub struct Review {
    #[serde(default)]
    pub seq: Option<u64>,
    #[serde(default)]
    pub status: Option<String>,
    #[serde(default)]
    pub entries: Option<Vec<Entry>>,
    #[serde(default)]
    pub decision: Option<Value>,
    #[serde(default)]
    pub conflicts: Option<Vec<Conflict>>,
    #[serde(default)]
    pub report: Option<Report>,
    #[serde(default)]
    pub reason: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct CheckpointSummary {
    pub seq: u64,
    pub status: String,
}
