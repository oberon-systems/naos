//! Playwright MCP in the browser VM, reached over vsock: Streamable HTTP, one request per
//! connection, answers as JSON or as server-sent events.
use std::io;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio_vsock::{VsockAddr, VsockStream};

use crate::libs::error::AgentError;
use crate::libs::ids::random_hex;
use crate::libs::sandbox::client::Dial;

const MAX_ANSWER: usize = 16 * 1024 * 1024;
const MAX_HEAD: usize = 16 * 1024;
const PROTOCOL: &str = "2025-06-18";
const SESSION: &str = "mcp-session-id";
const POLL: Duration = Duration::from_secs(1);
const PROBE: Duration = Duration::from_secs(5);
const WARM: Duration = Duration::from_secs(30);

/// One port of the browser VM with this CID.
#[derive(Debug, Clone, Copy)]
pub struct VsockPort(pub u32, pub u32);

impl Dial for VsockPort {
    type Stream = VsockStream;

    async fn dial(&self) -> io::Result<VsockStream> {
        VsockStream::connect(VsockAddr::new(self.0, self.1)).await
    }
}

#[derive(Debug)]
struct Answer {
    status: u16,
    session: Option<String>,
    body: Vec<u8>,
    events: bool,
}

pub struct McpClient<D> {
    dial: D,
    session: tokio::sync::Mutex<Option<String>>,
}

impl<D: Dial> McpClient<D> {
    pub fn new(dial: D) -> Self {
        Self {
            dial,
            session: tokio::sync::Mutex::new(None),
        }
    }

    /// Waits until Playwright MCP opens a session and holds a tab of the browser; `alive` says
    /// whether waiting still makes sense.
    pub async fn ready(
        &self,
        timeout: Duration,
        alive: impl Fn() -> bool,
    ) -> Result<(), AgentError> {
        let deadline = Instant::now() + timeout;
        loop {
            let mut held = self.session.lock().await;
            let step = if held.is_none() {
                self.open(PROBE).await.map(|session| *held = Some(session))
            } else {
                match self.warm(&mut held).await {
                    Ok(()) => return Ok(()),
                    Err(err) => Err(err),
                }
            };
            match step {
                Ok(()) => {}
                Err(err) if Instant::now() >= deadline || !alive() => {
                    return Err(AgentError::Runtime(format!(
                        "the browser never answered: {err}"
                    )))
                }
                Err(_) => {
                    drop(held);
                    tokio::time::sleep(POLL).await;
                }
            }
        }
    }

    /// Calls one Playwright MCP tool and returns its result; a lost session is opened again once.
    pub async fn call_tool(
        &self,
        name: &str,
        arguments: Value,
        timeout: Duration,
    ) -> Result<Value, AgentError> {
        let mut held = self.session.lock().await;
        for _ in 0..2 {
            let session = match held.as_ref() {
                Some(session) => session.clone(),
                None => held.insert(self.open(timeout).await?).clone(),
            };
            let id = random_hex(4)?;
            let request = json!({
                "jsonrpc": "2.0", "id": id, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            });
            let answer = self.post(Some(&session), &request, timeout).await?;
            if answer.status == 404 {
                *held = None;
                continue;
            }
            return result(&answer, &id);
        }
        Err(AgentError::Runtime("the browser lost its session".into()))
    }

    // Playwright MCP connects to the browser on the first tool call; making it here keeps that
    // connect, racing the browser's own first tab, away from the agent's first call.
    async fn warm(&self, held: &mut Option<String>) -> Result<(), AgentError> {
        let Some(session) = held.clone() else {
            return Err(AgentError::Runtime("the browser has no session".into()));
        };
        let request = json!({
            "jsonrpc": "2.0", "id": "warm", "method": "tools/call",
            "params": {"name": "browser_tabs", "arguments": {"action": "list"}},
        });
        let answer = self.post(Some(&session), &request, WARM).await?;
        if answer.status == 404 {
            *held = None;
            return Err(AgentError::Runtime("the browser lost its session".into()));
        }
        let listed = result(&answer, "warm")?;
        if listed["isError"].as_bool().unwrap_or(false) {
            let text = listed.pointer("/content/0/text").and_then(Value::as_str);
            return Err(AgentError::Runtime(format!(
                "the browser has no tab yet: {}",
                text.unwrap_or_default()
                    .chars()
                    .take(300)
                    .collect::<String>()
            )));
        }
        Ok(())
    }

    async fn open(&self, timeout: Duration) -> Result<String, AgentError> {
        let request = json!({
            "jsonrpc": "2.0", "id": "init", "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "naos-runner", "version": env!("CARGO_PKG_VERSION")},
            },
        });
        let answer = self.post(None, &request, timeout).await?;
        result(&answer, "init")?;
        let session = answer
            .session
            .ok_or_else(|| AgentError::Runtime("the browser opened no session".into()))?;
        let initialized = json!({"jsonrpc": "2.0", "method": "notifications/initialized"});
        let told = self.post(Some(&session), &initialized, timeout).await?;
        if !(200..300).contains(&told.status) {
            return Err(AgentError::Runtime(format!(
                "the browser answered {} to initialized",
                told.status
            )));
        }
        Ok(session)
    }

    async fn post(
        &self,
        session: Option<&str>,
        body: &Value,
        timeout: Duration,
    ) -> Result<Answer, AgentError> {
        let body = body.to_string();
        let mut request = format!(
            "POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:8931\r\nContent-Type: application/json\r\n\
             Accept: application/json, text/event-stream\r\nMCP-Protocol-Version: {PROTOCOL}\r\n\
             Content-Length: {}\r\nConnection: close\r\n",
            body.len()
        );
        if let Some(session) = session {
            request.push_str(&format!("Mcp-Session-Id: {session}\r\n"));
        }
        request.push_str("\r\n");
        let mut raw = request.into_bytes();
        raw.extend_from_slice(body.as_bytes());
        let talk = async {
            let mut stream = self.dial.dial().await?;
            stream.write_all(&raw).await?;
            read_answer(&mut stream, MAX_ANSWER + 1).await
        };
        let answer = tokio::time::timeout(timeout, talk)
            .await
            .map_err(|_| AgentError::Runtime("the browser timed out".into()))??;
        if answer.len() > MAX_ANSWER {
            return Err(AgentError::Runtime(
                "the browser answer is too large".into(),
            ));
        }
        parse(&answer)
    }
}

/// One GET of the DevTools HTTP endpoint, answered with JSON.
pub async fn get_json<D: Dial>(
    dial: &D,
    path: &str,
    timeout: Duration,
) -> Result<Value, AgentError> {
    let request =
        format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1:9222\r\nConnection: close\r\n\r\n");
    let talk = async {
        let mut stream = dial.dial().await?;
        stream.write_all(request.as_bytes()).await?;
        read_answer(&mut stream, MAX_HEAD * 64).await
    };
    let raw = tokio::time::timeout(timeout, talk)
        .await
        .map_err(|_| AgentError::Runtime("the browser timed out".into()))??;
    let answer = parse(&raw)?;
    if answer.status != 200 {
        return Err(AgentError::Runtime(format!(
            "the browser answered {}",
            answer.status
        )));
    }
    serde_json::from_slice(&answer.body).map_err(runtime)
}

/// Reads one answer to its end: DevTools and Playwright MCP may keep the connection open after
/// it, whatever the request asked.
async fn read_answer<S: tokio::io::AsyncRead + Unpin>(
    stream: &mut S,
    limit: usize,
) -> io::Result<Vec<u8>> {
    let mut answer = Vec::new();
    let mut buffer = vec![0u8; 64 * 1024];
    while answer.len() < limit && !complete(&answer) {
        let read = stream.read(&mut buffer).await?;
        if read == 0 {
            break;
        }
        answer.extend_from_slice(&buffer[..read]);
    }
    Ok(answer)
}

/// Whether the bytes hold a whole HTTP answer: its head and the body it announces.
pub(crate) fn complete(raw: &[u8]) -> bool {
    let mut headers = [httparse::EMPTY_HEADER; 32];
    let mut response = httparse::Response::new(&mut headers);
    let Ok(httparse::Status::Complete(head)) = response.parse(raw) else {
        return false;
    };
    if matches!(response.code, Some(100..=199 | 204 | 304)) {
        return true;
    }
    let header = |name: &str| {
        response
            .headers
            .iter()
            .find(|header| header.name.eq_ignore_ascii_case(name))
            .and_then(|header| std::str::from_utf8(header.value).ok())
            .map(str::trim)
    };
    if header("transfer-encoding").is_some_and(|value| value.eq_ignore_ascii_case("chunked")) {
        return chunks_end(&raw[head..]);
    }
    match header("content-length").and_then(|value| value.parse::<usize>().ok()) {
        Some(length) => raw.len() - head >= length,
        None => false,
    }
}

fn chunks_end(mut raw: &[u8]) -> bool {
    loop {
        let Some(line) = raw.windows(2).position(|pair| pair == b"\r\n") else {
            return false;
        };
        let size = std::str::from_utf8(&raw[..line])
            .ok()
            .and_then(|size| usize::from_str_radix(size.split(';').next()?.trim(), 16).ok());
        let Some(size) = size else {
            return true;
        };
        raw = &raw[line + 2..];
        if size == 0 {
            return raw.windows(2).any(|pair| pair == b"\r\n");
        }
        let Some(rest) = raw.get(size + 2..) else {
            return false;
        };
        raw = rest;
    }
}

fn runtime(err: impl std::fmt::Display) -> AgentError {
    AgentError::Runtime(format!("the browser answered no JSON: {err}"))
}

fn parse(raw: &[u8]) -> Result<Answer, AgentError> {
    let mut headers = [httparse::EMPTY_HEADER; 32];
    let mut response = httparse::Response::new(&mut headers);
    let head = match response.parse(&raw[..raw.len().min(MAX_HEAD)]) {
        Ok(httparse::Status::Complete(head)) => head,
        _ => return Err(AgentError::Runtime("the browser answered no HTTP".into())),
    };
    let header = |name: &str| {
        response
            .headers
            .iter()
            .find(|header| header.name.eq_ignore_ascii_case(name))
            .and_then(|header| std::str::from_utf8(header.value).ok())
            .map(str::trim)
    };
    let chunked =
        header("transfer-encoding").is_some_and(|value| value.eq_ignore_ascii_case("chunked"));
    let events = header("content-type").is_some_and(|value| value.starts_with("text/event-stream"));
    let session = header(SESSION).map(str::to_owned);
    let mut body = raw[head..].to_vec();
    if chunked {
        body = unchunk(&body)?;
    } else if let Some(length) = header("content-length").and_then(|value| value.parse().ok()) {
        body.truncate(length);
    }
    Ok(Answer {
        status: response.code.unwrap_or_default(),
        session,
        body,
        events,
    })
}

fn unchunk(mut raw: &[u8]) -> Result<Vec<u8>, AgentError> {
    let broken = || AgentError::Runtime("the browser answer has broken chunks".into());
    let mut body = Vec::new();
    loop {
        let line = raw
            .windows(2)
            .position(|pair| pair == b"\r\n")
            .ok_or_else(broken)?;
        let size = std::str::from_utf8(&raw[..line]).map_err(|_| broken())?;
        let size = usize::from_str_radix(size.split(';').next().unwrap_or_default().trim(), 16)
            .map_err(|_| broken())?;
        raw = &raw[line + 2..];
        if size == 0 {
            return Ok(body);
        }
        // An answer cut at the end of its stream still carries every whole chunk before the cut.
        let Some(chunk) = raw.get(..size) else {
            body.extend_from_slice(raw);
            return Ok(body);
        };
        body.extend_from_slice(chunk);
        raw = raw.get(size + 2..).unwrap_or_default();
        if raw.is_empty() {
            return Ok(body);
        }
    }
}

/// The JSON-RPC answer to `id`, the only one its events or its body are searched for.
fn result(answer: &Answer, id: &str) -> Result<Value, AgentError> {
    if !(200..300).contains(&answer.status) {
        return Err(AgentError::Runtime(format!(
            "the browser answered {}",
            answer.status
        )));
    }
    let messages: Vec<Value> = if answer.events {
        String::from_utf8_lossy(&answer.body)
            .replace("\r\n", "\n")
            .split("\n\n")
            .filter_map(|event| {
                let data: Vec<&str> = event
                    .lines()
                    .filter_map(|line| line.strip_prefix("data:"))
                    .map(|line| line.strip_prefix(' ').unwrap_or(line))
                    .collect();
                serde_json::from_str(&data.join("\n")).ok()
            })
            .collect()
    } else {
        serde_json::from_slice(&answer.body).into_iter().collect()
    };
    let message = messages
        .into_iter()
        .find(|message| message["id"] == json!(id))
        .ok_or_else(|| AgentError::Runtime("the browser sent no answer".into()))?;
    if let Some(error) = message.get("error") {
        let text = error["message"].as_str().unwrap_or("an error");
        return Err(AgentError::Runtime(format!(
            "the browser refused the call: {}",
            text.chars().take(300).collect::<String>()
        )));
    }
    message
        .get("result")
        .cloned()
        .ok_or_else(|| AgentError::Runtime("the browser answered no result".into()))
}

#[cfg(test)]
pub(crate) mod fake {
    use std::collections::VecDeque;
    use std::sync::{Arc, Mutex};

    use tokio::io::{duplex, AsyncReadExt, AsyncWriteExt, DuplexStream};

    use super::*;

    /// One stream handed out once, for a server that answers and keeps it open.
    pub struct Open(pub Mutex<Option<DuplexStream>>);

    impl Dial for Open {
        type Stream = DuplexStream;

        async fn dial(&self) -> io::Result<DuplexStream> {
            self.0
                .lock()
                .expect("open")
                .take()
                .ok_or_else(|| io::Error::other("dialed twice"))
        }
    }

    /// Playwright MCP as a list of raw HTTP answers, one per connection.
    #[derive(Clone, Default)]
    pub struct Scripted {
        answers: Arc<Mutex<VecDeque<Vec<u8>>>>,
        pub requests: Arc<Mutex<Vec<String>>>,
    }

    impl Scripted {
        pub fn answer(&self, raw: impl Into<Vec<u8>>) {
            self.answers.lock().expect("answers").push_back(raw.into());
        }

        /// The answers that open a session: initialize, then the initialized notification.
        pub fn opened(&self) {
            let init =
                json!({"jsonrpc": "2.0", "id": "init", "result": {"protocolVersion": PROTOCOL}});
            self.answer(format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nMcp-Session-Id: alpha\r\n\r\nevent: message\ndata: {init}\n\n"
            ));
            self.answer("HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n");
        }

        /// One tool result, as an event whose id is filled in from the request.
        pub fn result(&self, result: Value) {
            let mut raw = b"RESULT ".to_vec();
            raw.extend_from_slice(result.to_string().as_bytes());
            self.answer(raw);
        }
    }

    impl Dial for Scripted {
        type Stream = DuplexStream;

        async fn dial(&self) -> io::Result<DuplexStream> {
            let (near, mut far) = duplex(1 << 22);
            let answer = self.answers.lock().expect("answers").pop_front();
            let requests = Arc::clone(&self.requests);
            tokio::spawn(async move {
                let mut raw = vec![0u8; 1 << 16];
                let read = far.read(&mut raw).await.unwrap_or(0);
                let request = String::from_utf8_lossy(&raw[..read]).into_owned();
                requests.lock().expect("requests").push(request.clone());
                let Some(mut answer) = answer else { return };
                if let Some(result) = answer.strip_prefix(b"RESULT ") {
                    let body = request.split("\r\n\r\n").nth(1).unwrap_or_default();
                    let id = serde_json::from_str::<Value>(body)
                        .map(|body| body["id"].clone())
                        .unwrap_or_default();
                    let result: Value = serde_json::from_slice(result).expect("result");
                    let event = json!({"jsonrpc": "2.0", "id": id, "result": result}).to_string();
                    let data = format!("event: message\ndata: {event}\n\n");
                    answer = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n{:x}\r\n{data}\r\n0\r\n\r\n",
                        data.len()
                    )
                    .into_bytes();
                }
                let _ = far.write_all(&answer).await;
                let _ = far.shutdown().await;
            });
            Ok(near)
        }
    }
}
