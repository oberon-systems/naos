use std::collections::BTreeMap;
use std::fmt;
use std::future::Future;
use std::time::Duration;

use reqwest::{redirect, Client, RequestBuilder, Response, StatusCode};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use url::Url;

use crate::libs::audit::Event;
use crate::libs::credentials::Credentials;
use crate::libs::error::AgentError;
use crate::libs::overlay::merge::{Decision, Outcome};
use crate::libs::overlay::Entry;
use crate::libs::placement::Placement;

const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);
// Uvicorn drops a connection idle for 5 s; reusing one at that moment fails the request.
const POOL_IDLE: Duration = Duration::from_secs(2);
// A diff can hold up to 100 000 entries.
const REPORT_TIMEOUT: Duration = Duration::from_secs(60);
const MAX_DETAIL: usize = 200;
pub(crate) const MAX_BODY: usize = 16 * 1024 * 1024;
pub const DIGEST_PREFIX: &str = "sha256:";

pub fn is_digest(value: &str) -> bool {
    value.strip_prefix(DIGEST_PREFIX).is_some_and(|hex| {
        hex.len() == 64 && hex.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    })
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum RunStatus {
    Pending,
    Starting,
    Started,
    Stopping,
    Collecting,
    WaitingMerge,
    Completed,
    Failed,
    Cancelled,
}

#[derive(Deserialize)]
pub struct IssuedToken {
    pub value: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct LeaseGrant {
    pub ttl_seconds: u64,
}

#[derive(Deserialize)]
pub struct Registration {
    pub runner_id: String,
    pub token: IssuedToken,
    pub lease: LeaseGrant,
}

#[derive(Deserialize)]
pub struct HeartbeatReply {
    pub lease: LeaseGrant,
    pub token: Option<IssuedToken>,
    /// Present while the API wants naos-cli's direct attach served on this port.
    #[serde(default)]
    pub direct_console: Option<DirectConsole>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
pub struct DirectConsole {
    pub port: u16,
}

#[derive(Debug, Clone, Serialize)]
pub struct DirectBeat {
    pub fingerprint: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ImageRef {
    pub id: String,
    pub digest: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RuntimeSpec {
    pub cpu: u32,
    pub memory_mib: u32,
    pub disk_gib: u32,
}

/// The guest tty the console socket is wired to, as the image's manifest states it.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Deserialize)]
pub enum Console {
    #[default]
    #[serde(rename = "ttyS0")]
    TtyS0,
    #[serde(rename = "hvc0")]
    Hvc0,
}

fn default_harness() -> String {
    "goose".into()
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct RunSpec {
    /// The agent the guest starts. The API leaves the default out.
    #[serde(default = "default_harness")]
    pub harness: String,
    pub image: ImageRef,
    pub runtime: RuntimeSpec,
}

/// A provider credential the API issued for one Run; it never leaves the runner.
#[derive(Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RunCredential {
    pub value: String,
    pub expires_at: u64,
}

impl fmt::Debug for RunCredential {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RunCredential")
            .field("value", &"<redacted>")
            .field("expires_at", &self.expires_at)
            .finish()
    }
}

/// Where an open checkpoint stands; the API stops naming it once it ends.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CheckpointStatus {
    Requested,
    Collecting,
    Waiting,
    #[serde(other)]
    Other,
}

/// A merge asked for while the Run keeps going.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct Checkpoint {
    pub seq: u64,
    pub status: CheckpointStatus,
    #[serde(default)]
    pub decision: Option<Decision>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct DesiredRun {
    pub id: String,
    pub status: RunStatus,
    pub spec: RunSpec,
    pub image_url: String,
    /// An API older than the virtio console sends none, and its images log in on ttyS0.
    #[serde(default)]
    pub console: Console,
    #[serde(default)]
    pub policies: BTreeMap<String, Option<serde_json::Value>>,
    #[serde(default)]
    pub credentials: BTreeMap<String, RunCredential>,
    /// What the policy grants to the agent, apart from what naos uses itself.
    #[serde(default)]
    pub secrets: BTreeMap<String, RunCredential>,
    /// The guest path of each granted secret that is also mounted, by its name.
    #[serde(default)]
    pub mounts: BTreeMap<String, String>,
    /// What to merge, once the policy or an operator decided it.
    #[serde(default)]
    pub merge: Option<Decision>,
    /// An API older than checkpoints sends none.
    #[serde(default)]
    pub checkpoint: Option<Checkpoint>,
    /// What the agent asked for and how it was answered; an older API sends none.
    #[serde(default)]
    pub grants: Vec<serde_json::Value>,
    /// The operator paused the VM; an older API sends none.
    #[serde(default)]
    pub suspended: bool,
    /// The sandbox profile the Run's a2a policy names, as the API resolved it.
    #[serde(default)]
    pub sandbox: Option<serde_json::Value>,
    /// The browser the Run's browser policy names, as the API resolved it; an older API sends none.
    #[serde(default)]
    pub browser: Option<serde_json::Value>,
    /// The open tasks other Runs handed to the agent this Run serves; an older API sends none.
    #[serde(default)]
    pub a2a_tasks: Vec<ServedTask>,
}

/// One task another Run's agent handed to the agent of a serving Run.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct ServedTask {
    pub id: String,
    pub state: String,
    pub text: String,
    #[serde(default)]
    pub data: Option<serde_json::Value>,
    #[serde(default)]
    pub cancel: bool,
    pub timeout_seconds: u64,
}

/// A task between Runs as the API holds it.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct RunTask {
    pub id: String,
    pub state: String,
    #[serde(default)]
    pub output: Option<String>,
    #[serde(default)]
    pub output_data: Option<serde_json::Value>,
    #[serde(default)]
    pub error: Option<String>,
}

/// What the runner of a serving Run says about a task it was handed.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct TaskReport {
    pub state: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub output: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

impl DesiredRun {
    pub fn granted_policies(&self) -> Vec<&str> {
        self.policies
            .iter()
            .filter(|(_, document)| document.is_some())
            .map(|(kind, _)| kind.as_str())
            .collect()
    }
}

#[derive(Debug, Clone, Deserialize)]
pub struct DesiredState {
    pub lease_id: String,
    pub runs: Vec<DesiredRun>,
    /// Every image digest the API lists; an older API sends none and nothing is dropped.
    #[serde(default)]
    pub images: Option<Vec<String>>,
    /// Every sandbox branch the runner keeps; an older API sends none and nothing is dropped.
    #[serde(default)]
    pub branches: Option<Vec<String>>,
}

/// What the runner says about one branch it keeps.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BranchReport {
    pub profile_id: Option<String>,
    pub profile_name: String,
    pub image_id: String,
    pub image_digest: String,
    pub recipe_digest: Option<String>,
    pub status: String,
    pub size_bytes: Option<u64>,
    pub exit_code: Option<i64>,
    pub log_tail: Option<String>,
    pub built_at: Option<u64>,
    pub used_at: Option<u64>,
}

#[derive(Debug, Clone, Serialize)]
pub struct Transition<'a> {
    pub lease_id: &'a str,
    pub expected: RunStatus,
    pub target: RunStatus,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<&'a str>,
}

#[derive(Debug, Clone, Serialize)]
pub struct DiffReport<'a> {
    pub lease_id: &'a str,
    pub entries: &'a [Entry],
}

#[derive(Debug, Clone, Serialize)]
pub struct MergeReport<'a> {
    pub lease_id: &'a str,
    #[serde(flatten)]
    pub outcome: &'a Outcome,
}

#[derive(Debug, Clone, Serialize)]
pub struct LeaseReport<'a> {
    pub lease_id: &'a str,
}

#[derive(Debug, Clone, Serialize)]
pub struct CheckpointFailure<'a> {
    pub lease_id: &'a str,
    pub reason: &'a str,
}

#[derive(Debug, Clone, Serialize)]
pub struct EventReport<'a> {
    pub events: &'a [Event],
}

/// What every heartbeat carries besides the token.
#[derive(Debug, Clone, Serialize)]
pub struct Beat<'a> {
    pub capacity: u32,
    pub interval_seconds: u64,
    pub placement: &'a Placement,
    /// Only once the runner has a certificate, so an API without direct attach sees no new field.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub direct_console: Option<DirectBeat>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ConsoleReply {
    pub offset: u64,
    #[serde(default)]
    pub cols: Option<u16>,
    #[serde(default)]
    pub rows: Option<u16>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct EventsReply {
    pub refused: Vec<String>,
}

pub trait Api {
    fn register(
        &self,
        name: &str,
        placement: &Placement,
        enrollment_token: &str,
    ) -> impl Future<Output = Result<Registration, AgentError>> + Send;

    fn heartbeat(
        &self,
        credentials: &Credentials,
        beat: &Beat<'_>,
    ) -> impl Future<Output = Result<HeartbeatReply, AgentError>> + Send;

    fn desired(
        &self,
        credentials: &Credentials,
    ) -> impl Future<Output = Result<DesiredState, AgentError>> + Send;

    fn transition(
        &self,
        credentials: &Credentials,
        run_id: &str,
        transition: &Transition<'_>,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    fn report_diff(
        &self,
        credentials: &Credentials,
        run_id: &str,
        report: &DiffReport<'_>,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    fn report_merge(
        &self,
        credentials: &Credentials,
        run_id: &str,
        report: &MergeReport<'_>,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    fn report_events(
        &self,
        credentials: &Credentials,
        events: &[Event],
    ) -> impl Future<Output = Result<EventsReply, AgentError>> + Send;

    /// Says the runner took the checkpoint on; repeating it is harmless.
    fn checkpoint_collecting(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        report: &LeaseReport<'_>,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    fn report_checkpoint_diff(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        report: &DiffReport<'_>,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    fn report_checkpoint_merge(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        report: &MergeReport<'_>,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    fn fail_checkpoint(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        report: &CheckpointFailure<'_>,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    /// Appends console output at `offset`; the reply is how far the API now holds it.
    fn report_console(
        &self,
        credentials: &Credentials,
        run_id: &str,
        offset: u64,
        data: &[u8],
    ) -> impl Future<Output = Result<ConsoleReply, AgentError>> + Send;

    fn report_branch(
        &self,
        credentials: &Credentials,
        key: &str,
        report: &BranchReport,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;
}

pub struct HttpApi {
    client: Client,
    base: Url,
}

fn transport(err: reqwest::Error) -> AgentError {
    AgentError::Transport(err.without_url().to_string())
}

/// An id the API handed out, fit to sit in a URL path as one segment.
pub fn safe_segment(segment: &str) -> bool {
    !segment.is_empty()
        && segment
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_')
}

impl HttpApi {
    pub fn new(base: Url) -> Result<Self, AgentError> {
        let client = Client::builder()
            .redirect(redirect::Policy::none())
            .no_proxy()
            .https_only(base.scheme() == "https")
            .user_agent(concat!("naos-runner/", env!("CARGO_PKG_VERSION")))
            .timeout(REQUEST_TIMEOUT)
            .pool_idle_timeout(POOL_IDLE)
            .build()
            .map_err(|err| AgentError::Transport(err.to_string()))?;
        Ok(Self { client, base })
    }

    fn url(&self, segments: &[&str]) -> Result<Url, AgentError> {
        for segment in segments {
            if !safe_segment(segment) {
                return Err(AgentError::Api {
                    status: 0,
                    detail: format!("refusing unsafe path segment {segment:?}"),
                });
            }
        }
        let path = format!("api/v1/runners/{}", segments.join("/"));
        self.base
            .join(&path)
            .map_err(|err| AgentError::Config(err.to_string()))
    }

    async fn send<T: DeserializeOwned>(request: RequestBuilder) -> Result<T, AgentError> {
        let response = request.send().await.map_err(transport)?;
        if !response.status().is_success() {
            return Err(Self::failure(response).await);
        }
        let body = capped(response, MAX_BODY).await?;
        serde_json::from_slice(&body).map_err(|err| AgentError::Transport(err.to_string()))
    }

    async fn checkpoint(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        step: &str,
        body: &impl Serialize,
        timeout: Duration,
    ) -> Result<(), AgentError> {
        let seq = seq.to_string();
        let segments = [
            credentials.runner_id.as_str(),
            "runs",
            run_id,
            "checkpoints",
            &seq,
            step,
        ];
        let request = self
            .client
            .post(self.url(&segments)?)
            .bearer_auth(&credentials.token)
            .timeout(timeout)
            .json(body);
        Self::send::<serde_json::Value>(request).await.map(|_| ())
    }

    fn task_url(
        &self,
        credentials: &Credentials,
        run_id: &str,
        tail: &[&str],
    ) -> Result<Url, AgentError> {
        let mut segments = vec![credentials.runner_id.as_str(), "runs", run_id, "a2a"];
        segments.extend_from_slice(tail);
        self.url(&segments)
    }

    /// Hands a task of this Run's agent to the agent another Run serves under `peer`'s name.
    pub async fn send_task(
        &self,
        credentials: &Credentials,
        run_id: &str,
        peer: &str,
        text: &str,
        data: Option<&serde_json::Value>,
    ) -> Result<RunTask, AgentError> {
        let request = self
            .client
            .post(self.task_url(credentials, run_id, &["tasks"])?)
            .bearer_auth(&credentials.token)
            .json(&serde_json::json!({"peer": peer, "text": text, "data": data}));
        Self::send(request).await
    }

    pub async fn read_task(
        &self,
        credentials: &Credentials,
        run_id: &str,
        task_id: &str,
    ) -> Result<RunTask, AgentError> {
        let request = self
            .client
            .get(self.task_url(credentials, run_id, &["tasks", task_id])?)
            .bearer_auth(&credentials.token);
        Self::send(request).await
    }

    pub async fn cancel_task(
        &self,
        credentials: &Credentials,
        run_id: &str,
        task_id: &str,
    ) -> Result<RunTask, AgentError> {
        let request = self
            .client
            .post(self.task_url(credentials, run_id, &["tasks", task_id, "cancel"])?)
            .bearer_auth(&credentials.token);
        Self::send(request).await
    }

    /// Says where a task the serving Run was handed stands; an ended task stays as it ended.
    pub async fn report_task(
        &self,
        credentials: &Credentials,
        run_id: &str,
        task_id: &str,
        report: &TaskReport,
    ) -> Result<RunTask, AgentError> {
        let request = self
            .client
            .put(self.task_url(credentials, run_id, &["served", task_id])?)
            .bearer_auth(&credentials.token)
            .json(report);
        Self::send(request).await
    }

    async fn failure(response: Response) -> AgentError {
        let status = response.status();
        let body = capped(response, MAX_DETAIL * 4).await.unwrap_or_default();
        let mut detail = String::from_utf8_lossy(&body).into_owned();
        detail.truncate(detail.floor_char_boundary(MAX_DETAIL));
        match status {
            StatusCode::UNAUTHORIZED => AgentError::Unauthorized,
            StatusCode::CONFLICT => AgentError::Conflict(detail),
            _ => AgentError::Api {
                status: status.as_u16(),
                detail,
            },
        }
    }
}

impl Api for HttpApi {
    async fn register(
        &self,
        name: &str,
        placement: &Placement,
        enrollment_token: &str,
    ) -> Result<Registration, AgentError> {
        let request = self
            .client
            .post(self.url(&["register"])?)
            .bearer_auth(enrollment_token)
            .json(&serde_json::json!({ "name": name, "placement": placement }));
        Self::send(request).await
    }

    async fn heartbeat(
        &self,
        credentials: &Credentials,
        beat: &Beat<'_>,
    ) -> Result<HeartbeatReply, AgentError> {
        let request = self
            .client
            .post(self.url(&[&credentials.runner_id, "heartbeat"])?)
            .bearer_auth(&credentials.token)
            .json(beat);
        Self::send(request).await
    }

    async fn desired(&self, credentials: &Credentials) -> Result<DesiredState, AgentError> {
        let request = self
            .client
            .get(self.url(&[&credentials.runner_id, "runs"])?)
            .bearer_auth(&credentials.token);
        Self::send(request).await
    }

    async fn transition(
        &self,
        credentials: &Credentials,
        run_id: &str,
        transition: &Transition<'_>,
    ) -> Result<(), AgentError> {
        let request = self
            .client
            .post(self.url(&[&credentials.runner_id, "runs", run_id, "transition"])?)
            .bearer_auth(&credentials.token)
            .json(transition);
        Self::send::<serde_json::Value>(request).await.map(|_| ())
    }

    async fn report_diff(
        &self,
        credentials: &Credentials,
        run_id: &str,
        report: &DiffReport<'_>,
    ) -> Result<(), AgentError> {
        let request = self
            .client
            .post(self.url(&[&credentials.runner_id, "runs", run_id, "diff"])?)
            .bearer_auth(&credentials.token)
            .timeout(REPORT_TIMEOUT)
            .json(report);
        Self::send::<serde_json::Value>(request).await.map(|_| ())
    }

    async fn report_merge(
        &self,
        credentials: &Credentials,
        run_id: &str,
        report: &MergeReport<'_>,
    ) -> Result<(), AgentError> {
        let request = self
            .client
            .post(self.url(&[&credentials.runner_id, "runs", run_id, "merge"])?)
            .bearer_auth(&credentials.token)
            .json(report);
        Self::send::<serde_json::Value>(request).await.map(|_| ())
    }

    async fn report_events(
        &self,
        credentials: &Credentials,
        events: &[Event],
    ) -> Result<EventsReply, AgentError> {
        let request = self
            .client
            .post(self.url(&[&credentials.runner_id, "events"])?)
            .bearer_auth(&credentials.token)
            .timeout(REPORT_TIMEOUT)
            .json(&EventReport { events });
        Self::send(request).await
    }

    async fn checkpoint_collecting(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        report: &LeaseReport<'_>,
    ) -> Result<(), AgentError> {
        self.checkpoint(
            credentials,
            run_id,
            seq,
            "collecting",
            report,
            REQUEST_TIMEOUT,
        )
        .await
    }

    async fn report_checkpoint_diff(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        report: &DiffReport<'_>,
    ) -> Result<(), AgentError> {
        self.checkpoint(credentials, run_id, seq, "diff", report, REPORT_TIMEOUT)
            .await
    }

    async fn report_checkpoint_merge(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        report: &MergeReport<'_>,
    ) -> Result<(), AgentError> {
        self.checkpoint(credentials, run_id, seq, "merge", report, REQUEST_TIMEOUT)
            .await
    }

    async fn fail_checkpoint(
        &self,
        credentials: &Credentials,
        run_id: &str,
        seq: u64,
        report: &CheckpointFailure<'_>,
    ) -> Result<(), AgentError> {
        self.checkpoint(credentials, run_id, seq, "fail", report, REQUEST_TIMEOUT)
            .await
    }

    async fn report_branch(
        &self,
        credentials: &Credentials,
        key: &str,
        report: &BranchReport,
    ) -> Result<(), AgentError> {
        let response = self
            .client
            .put(self.url(&[&credentials.runner_id, "branches", key])?)
            .bearer_auth(&credentials.token)
            .timeout(REPORT_TIMEOUT)
            .json(report)
            .send()
            .await
            .map_err(transport)?;
        if !response.status().is_success() {
            return Err(Self::failure(response).await);
        }
        Ok(())
    }

    async fn report_console(
        &self,
        credentials: &Credentials,
        run_id: &str,
        offset: u64,
        data: &[u8],
    ) -> Result<ConsoleReply, AgentError> {
        let mut url = self.url(&[&credentials.runner_id, "runs", run_id, "console"])?;
        url.query_pairs_mut()
            .append_pair("offset", &offset.to_string());
        let request = self
            .client
            .post(url)
            .bearer_auth(&credentials.token)
            .header(reqwest::header::CONTENT_TYPE, "application/octet-stream")
            .body(data.to_vec());
        Self::send(request).await
    }
}

#[cfg(test)]
mod tests;

/// Reads at most `limit` bytes and fails past them, so no answer of the API is held whole.
async fn capped(mut response: Response, limit: usize) -> Result<Vec<u8>, AgentError> {
    let mut body = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(transport)? {
        if body.len() + chunk.len() > limit {
            return Err(AgentError::Transport(format!(
                "the api answered more than {limit} bytes"
            )));
        }
        body.extend_from_slice(&chunk);
    }
    Ok(body)
}
