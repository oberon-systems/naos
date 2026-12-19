//! Runs as peers: a task of this Run's agent goes through the API to a Run serving the name it
//! asks for, and the tasks a serving Run was handed go to naos-a2ad in its guest.
use std::collections::HashMap;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::watch;

use crate::libs::api::{HttpApi, RunTask, ServedTask, TaskReport};
use crate::libs::credentials::{CredentialStore, Credentials};
use crate::libs::error::AgentError;
use crate::libs::sandbox::client::{self, Client, Dial};

pub const SUBMITTED: &str = "submitted";
pub const WORKING: &str = "working";
pub const COMPLETED: &str = "completed";
pub const FAILED: &str = "failed";
pub const CANCELED: &str = "canceled";
pub const MAX_OUTPUT: usize = 64 * 1024;
const MAX_ERROR: usize = 1024;
const POLL: Duration = Duration::from_secs(1);
const NOT_SERVING: &str = "the run serves no agent: it started before its a2a policy served one";

pub type Answer<'a, T> = Pin<Box<dyn Future<Output = Result<T, AgentError>> + Send + 'a>>;

/// The API routes of the tasks between Runs, as this runner reaches them.
pub trait RunTasks: Send + Sync {
    fn send<'a>(
        &'a self,
        run_id: &'a str,
        peer: &'a str,
        text: &'a str,
        data: Option<&'a Value>,
    ) -> Answer<'a, RunTask>;

    fn read<'a>(&'a self, run_id: &'a str, task_id: &'a str) -> Answer<'a, RunTask>;

    fn cancel<'a>(&'a self, run_id: &'a str, task_id: &'a str) -> Answer<'a, RunTask>;

    fn report<'a>(
        &'a self,
        run_id: &'a str,
        task_id: &'a str,
        report: &'a TaskReport,
    ) -> Answer<'a, RunTask>;
}

/// A runtime built without the API: no task leaves it.
pub struct Unreachable;

fn unreachable<'a, T: 'a>() -> Answer<'a, T> {
    Box::pin(async { Err(AgentError::Runtime("this runner reaches no api".into())) })
}

impl RunTasks for Unreachable {
    fn send<'a>(
        &'a self,
        _: &'a str,
        _: &'a str,
        _: &'a str,
        _: Option<&'a Value>,
    ) -> Answer<'a, RunTask> {
        unreachable()
    }

    fn read<'a>(&'a self, _: &'a str, _: &'a str) -> Answer<'a, RunTask> {
        unreachable()
    }

    fn cancel<'a>(&'a self, _: &'a str, _: &'a str) -> Answer<'a, RunTask> {
        unreachable()
    }

    fn report<'a>(&'a self, _: &'a str, _: &'a str, _: &'a TaskReport) -> Answer<'a, RunTask> {
        unreachable()
    }
}

/// The API as the runner's own credentials reach it, read again on every call.
pub struct ApiTasks {
    api: HttpApi,
    store: CredentialStore,
}

impl ApiTasks {
    pub fn new(api: HttpApi, store: CredentialStore) -> Self {
        Self { api, store }
    }

    fn credentials(&self) -> Result<Credentials, AgentError> {
        self.store.load()?.ok_or(AgentError::Unauthorized)
    }
}

impl RunTasks for ApiTasks {
    fn send<'a>(
        &'a self,
        run_id: &'a str,
        peer: &'a str,
        text: &'a str,
        data: Option<&'a Value>,
    ) -> Answer<'a, RunTask> {
        Box::pin(async move {
            let credentials = self.credentials()?;
            self.api
                .send_task(&credentials, run_id, peer, text, data)
                .await
        })
    }

    fn read<'a>(&'a self, run_id: &'a str, task_id: &'a str) -> Answer<'a, RunTask> {
        Box::pin(async move {
            let credentials = self.credentials()?;
            self.api.read_task(&credentials, run_id, task_id).await
        })
    }

    fn cancel<'a>(&'a self, run_id: &'a str, task_id: &'a str) -> Answer<'a, RunTask> {
        Box::pin(async move {
            let credentials = self.credentials()?;
            self.api.cancel_task(&credentials, run_id, task_id).await
        })
    }

    fn report<'a>(
        &'a self,
        run_id: &'a str,
        task_id: &'a str,
        report: &'a TaskReport,
    ) -> Answer<'a, RunTask> {
        Box::pin(async move {
            let credentials = self.credentials()?;
            self.api
                .report_task(&credentials, run_id, task_id, report)
                .await
        })
    }
}

/// What the agent reads when the API refused a task between Runs.
pub fn refusal(err: &AgentError, served: &str) -> String {
    let detail = match err {
        AgentError::Conflict(detail) | AgentError::Api { detail, .. } => detail.as_str(),
        _ => return err.to_string(),
    };
    let code = serde_json::from_str::<Value>(detail)
        .ok()
        .and_then(|body| body["error"].as_str().map(str::to_owned))
        .unwrap_or_default();
    match code.as_str() {
        "a2a_run_unserved" => format!("no started run serves {served}"),
        "a2a_run_unaccepted" => {
            format!("the runs serving {served} do not accept the a2a policy of this run")
        }
        "a2a_run_busy" => format!("every run serving {served} is busy; try again later"),
        "a2a_tasks_too_many" => "this run has as many open tasks as its a2a policy allows".into(),
        "a2a_peer_unknown" => "the a2a policy of this run names no such peer".into(),
        "a2a_run_not_started" => "this run is not started".into(),
        "a2a_task_not_found" => "the api holds no such task".into(),
        _ => err.to_string(),
    }
}

/// The A2A state of a task the API holds.
pub fn a2a_state(state: &str) -> &'static str {
    match state {
        SUBMITTED => "TASK_STATE_SUBMITTED",
        WORKING => "TASK_STATE_WORKING",
        COMPLETED => "TASK_STATE_COMPLETED",
        CANCELED => "TASK_STATE_CANCELED",
        _ => "TASK_STATE_FAILED",
    }
}

/// One served task as this runner handed it to the guest.
struct Held {
    guest: String,
    canceled: bool,
    ended: bool,
}

/// Hands the tasks the API lists for a serving Run to its guest and reports where they stand,
/// until the runner lets go of the Run. Without a guest every task fails.
pub async fn serve<D: Dial>(
    run_id: String,
    guest: Option<Client<D>>,
    api: Arc<dyn RunTasks>,
    mut wanted: watch::Receiver<Vec<ServedTask>>,
) {
    let mut held: HashMap<String, Held> = HashMap::new();
    loop {
        let tasks = wanted.borrow_and_update().clone();
        pass(&run_id, guest.as_ref(), api.as_ref(), &tasks, &mut held).await;
        tokio::select! {
            changed = wanted.changed() => if changed.is_err() { return },
            () = tokio::time::sleep(POLL) => {}
        }
    }
}

async fn pass<D: Dial>(
    run_id: &str,
    guest: Option<&Client<D>>,
    api: &dyn RunTasks,
    tasks: &[ServedTask],
    held: &mut HashMap<String, Held>,
) {
    // A task the API no longer lists was ended there: the caller canceled it or went away.
    let gone: Vec<String> = held
        .iter()
        .filter(|(id, _)| !tasks.iter().any(|task| task.id == **id))
        .map(|(id, _)| id.clone())
        .collect();
    for id in gone {
        let Some(entry) = held.remove(&id) else {
            continue;
        };
        if let (Some(guest), false) = (guest, entry.ended) {
            let _ = guest.cancel(&entry.guest).await;
        }
    }
    for task in tasks {
        if let Err(err) = step(run_id, guest, api, task, held).await {
            tracing::debug!(run_id, task_id = %task.id, error = %err, "a served task did not move on");
        }
    }
}

async fn step<D: Dial>(
    run_id: &str,
    guest: Option<&Client<D>>,
    api: &dyn RunTasks,
    task: &ServedTask,
    held: &mut HashMap<String, Held>,
) -> Result<(), AgentError> {
    if held.get(&task.id).is_some_and(|entry| entry.ended) {
        return Ok(());
    }
    let Some(guest) = guest else {
        let report = TaskReport {
            state: FAILED.into(),
            output: None,
            error: Some(NOT_SERVING.into()),
        };
        api.report(run_id, &task.id, &report).await?;
        held.insert(
            task.id.clone(),
            Held {
                guest: String::new(),
                canceled: false,
                ended: true,
            },
        );
        return Ok(());
    };
    let view = match held.get_mut(&task.id) {
        None => {
            let view = guest.send_message(message(task)).await?;
            let id = view["id"]
                .as_str()
                .ok_or_else(|| AgentError::Runtime("the guest task has no id".into()))?;
            held.insert(
                task.id.clone(),
                Held {
                    guest: id.to_owned(),
                    canceled: false,
                    ended: false,
                },
            );
            view
        }
        Some(entry) if task.cancel && !entry.canceled => {
            entry.canceled = true;
            match guest.cancel(&entry.guest).await {
                Ok(view) => view,
                Err(_) => guest.get(&entry.guest).await?,
            }
        }
        Some(entry) => guest.get(&entry.guest).await?,
    };
    let Some(entry) = held.get_mut(&task.id) else {
        return Ok(());
    };
    match ended(&view) {
        Some(report) => {
            api.report(run_id, &task.id, &report).await?;
            entry.ended = true;
        }
        None if task.state == SUBMITTED => {
            let report = TaskReport {
                state: WORKING.into(),
                output: None,
                error: None,
            };
            api.report(run_id, &task.id, &report).await?;
        }
        None => {}
    }
    Ok(())
}

/// The message naos-a2ad takes: its id is the API's, so a resend after a restart is the same task.
fn message(task: &ServedTask) -> Value {
    let mut parts = vec![json!({"text": task.text})];
    if let Some(data) = &task.data {
        parts.push(json!({"data": data}));
    }
    json!({
        "role": "ROLE_USER",
        "messageId": task.id,
        "parts": parts,
        "metadata": {"timeoutSeconds": task.timeout_seconds},
    })
}

/// The report of a task the guest ended; none while it runs.
fn ended(view: &Value) -> Option<TaskReport> {
    let state = match client::state(view) {
        "TASK_STATE_COMPLETED" => COMPLETED,
        "TASK_STATE_CANCELED" => CANCELED,
        "TASK_STATE_FAILED" | "TASK_STATE_REJECTED" | "" => FAILED,
        _ => return None,
    };
    let output = client::output(view);
    let note = view
        .pointer("/status/message/parts/0/text")
        .and_then(Value::as_str)
        .filter(|note| !note.is_empty());
    Some(TaskReport {
        state: state.into(),
        output: (!output.is_empty()).then(|| tail(&output, MAX_OUTPUT)),
        error: if state == COMPLETED {
            None
        } else {
            Some(head(note.unwrap_or("the agent gave no reason"), MAX_ERROR))
        },
    })
}

pub fn head(text: &str, limit: usize) -> String {
    text[..text.floor_char_boundary(limit)].to_owned()
}

pub fn tail(text: &str, limit: usize) -> String {
    text[text.ceil_char_boundary(text.len().saturating_sub(limit))..].to_owned()
}

#[cfg(test)]
pub(crate) mod tests;
