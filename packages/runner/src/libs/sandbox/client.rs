//! The runner's side of a sandbox's A2A agent: JSON-RPC over HTTP on a vsock stream, one
//! request per connection.
use std::future::Future;
use std::io;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio_vsock::{VsockAddr, VsockStream};

use crate::libs::error::AgentError;
use crate::libs::ids::random_hex;

pub const A2A_PORT: u32 = 5000;
pub const CARD_PATH: &str = "/.well-known/agent-card.json";
const MAX_ANSWER: usize = 4 * 1024 * 1024;
const EXCHANGE_TIMEOUT: Duration = Duration::from_secs(60);
const POLL: Duration = Duration::from_secs(1);
pub const COMPLETED: &str = "TASK_STATE_COMPLETED";
const TERMINAL: &[&str] = &[
    COMPLETED,
    "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_REJECTED",
];

pub trait Dial: Send + Sync {
    type Stream: AsyncRead + AsyncWrite + Unpin + Send;

    fn dial(&self) -> impl Future<Output = io::Result<Self::Stream>> + Send;
}

/// The agent of the sandbox with this CID.
#[derive(Debug, Clone, Copy)]
pub struct Vsock(pub u32);

impl Dial for Vsock {
    type Stream = VsockStream;

    async fn dial(&self) -> io::Result<VsockStream> {
        VsockStream::connect(VsockAddr::new(self.0, A2A_PORT)).await
    }
}

pub struct Client<D> {
    dial: D,
}

impl<D: Dial> Client<D> {
    pub fn new(dial: D) -> Self {
        Self { dial }
    }

    pub async fn card(&self) -> Result<Value, AgentError> {
        let request =
            format!("GET {CARD_PATH} HTTP/1.1\r\nHost: sandbox\r\nConnection: close\r\n\r\n");
        self.exchange(request.into_bytes()).await
    }

    /// Posts one JSON-RPC request as it is and returns the whole answer, error included.
    pub async fn rpc(&self, body: &Value) -> Result<Value, AgentError> {
        let body = body.to_string();
        let mut request = format!(
            "POST / HTTP/1.1\r\nHost: sandbox\r\nContent-Type: application/json\r\n\
             A2A-Version: 1.0\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        )
        .into_bytes();
        request.extend_from_slice(body.as_bytes());
        self.exchange(request).await
    }

    pub async fn call(&self, method: &str, params: Value) -> Result<Value, AgentError> {
        let id = random_hex(4)?;
        let answer = self
            .rpc(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
            .await?;
        if let Some(error) = answer.get("error") {
            return Err(AgentError::Runtime(format!("sandbox {method}: {error}")));
        }
        answer
            .get("result")
            .cloned()
            .ok_or_else(|| AgentError::Runtime(format!("sandbox {method} answered no result")))
    }

    /// Hands the agent one task and returns it as it stands once accepted.
    pub async fn send(&self, data: Value) -> Result<Value, AgentError> {
        let message = json!({
            "role": "ROLE_USER",
            "messageId": random_hex(8)?,
            "parts": [{"data": data}],
        });
        self.send_message(message).await
    }

    /// Hands the agent one whole message; a message id it saw before answers with that task.
    pub async fn send_message(&self, message: Value) -> Result<Value, AgentError> {
        let params = json!({"message": message, "configuration": {"returnImmediately": true}});
        let mut result = self.call("SendMessage", params).await?;
        result
            .get_mut("task")
            .map(Value::take)
            .ok_or_else(|| AgentError::Runtime("sandbox SendMessage answered no task".into()))
    }

    pub async fn get(&self, id: &str) -> Result<Value, AgentError> {
        self.call("GetTask", json!({"id": id})).await
    }

    pub async fn cancel(&self, id: &str) -> Result<Value, AgentError> {
        self.call("CancelTask", json!({"id": id})).await
    }

    /// Waits for the task to end; one still running at the deadline is canceled.
    pub async fn finish(&self, task: Value, timeout: Duration) -> Result<Value, AgentError> {
        let id = task["id"]
            .as_str()
            .ok_or_else(|| AgentError::Runtime("sandbox task has no id".into()))?
            .to_owned();
        let deadline = Instant::now() + timeout;
        let mut task = task;
        while !TERMINAL.contains(&state(&task)) {
            if Instant::now() >= deadline {
                return self.cancel(&id).await;
            }
            tokio::time::sleep(POLL).await;
            task = self.get(&id).await?;
        }
        Ok(task)
    }

    /// Waits until the agent answers with its card; `alive` says whether waiting still makes sense.
    pub async fn ready(
        &self,
        timeout: Duration,
        alive: impl Fn() -> bool,
    ) -> Result<Value, AgentError> {
        let deadline = Instant::now() + timeout;
        loop {
            match self.card().await {
                Ok(card) => return Ok(card),
                Err(err) if Instant::now() >= deadline || !alive() => {
                    return Err(AgentError::Runtime(format!(
                        "the sandbox agent never answered: {err}"
                    )))
                }
                Err(_) => tokio::time::sleep(POLL).await,
            }
        }
    }

    async fn exchange(&self, request: Vec<u8>) -> Result<Value, AgentError> {
        let talk = async {
            let mut stream = self.dial.dial().await?;
            stream.write_all(&request).await?;
            let mut raw = Vec::new();
            (&mut stream)
                .take(MAX_ANSWER as u64 + 1)
                .read_to_end(&mut raw)
                .await?;
            Ok::<_, io::Error>(raw)
        };
        let raw = tokio::time::timeout(EXCHANGE_TIMEOUT, talk)
            .await
            .map_err(|_| AgentError::Runtime("the sandbox agent timed out".into()))??;
        if raw.len() > MAX_ANSWER {
            return Err(AgentError::Runtime(
                "the sandbox answer is too large".into(),
            ));
        }
        parse(&raw)
    }
}

pub fn state(task: &Value) -> &str {
    task.pointer("/status/state")
        .and_then(Value::as_str)
        .unwrap_or_default()
}

/// The text of a task's output artifact.
pub fn output(task: &Value) -> String {
    task["artifacts"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|artifact| artifact["artifactId"] == "output")
        .flat_map(|artifact| artifact["parts"].as_array().into_iter().flatten())
        .filter_map(|part| part["text"].as_str())
        .collect()
}

pub fn exit_code(task: &Value) -> Option<i64> {
    task.pointer("/metadata/exitCode").and_then(Value::as_i64)
}

fn parse(raw: &[u8]) -> Result<Value, AgentError> {
    let mut headers = [httparse::EMPTY_HEADER; 32];
    let mut response = httparse::Response::new(&mut headers);
    let head = match response.parse(raw) {
        Ok(httparse::Status::Complete(head)) => head,
        _ => return Err(AgentError::Runtime("the sandbox answered no HTTP".into())),
    };
    let mut body = &raw[head..];
    let length = response
        .headers
        .iter()
        .find(|header| header.name.eq_ignore_ascii_case("content-length"))
        .and_then(|header| std::str::from_utf8(header.value).ok()?.trim().parse().ok());
    if let Some(length) = length {
        body = body
            .get(..length)
            .ok_or_else(|| AgentError::Runtime("the sandbox answer ended early".into()))?;
    }
    let status = response.code.unwrap_or_default();
    let value: Value = serde_json::from_slice(body)
        .map_err(|err| AgentError::Runtime(format!("the sandbox answered {status}: {err}")))?;
    if status != 200 {
        return Err(AgentError::Runtime(format!(
            "the sandbox answered {status}: {value}"
        )));
    }
    Ok(value)
}
