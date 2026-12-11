use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};

use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;
use tokio::net::unix::OwnedWriteHalf;
use tokio::net::UnixStream;
use tokio::sync::{mpsc, oneshot};
use tokio::task::JoinHandle;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::AUTHORIZATION;
use tokio_tungstenite::tungstenite::protocol::frame::coding::CloseCode;
use tokio_tungstenite::tungstenite::protocol::{CloseFrame, WebSocketConfig};
use tokio_tungstenite::tungstenite::Message;

// The API sends keys, sizes and range asks, none near this; tungstenite would take 64 MiB.
fn socket_config() -> WebSocketConfig {
    WebSocketConfig::default()
        .max_message_size(Some(1 << 20))
        .max_frame_size(Some(1 << 20))
}
use url::Url;

use crate::libs::api::safe_segment;
use crate::libs::console::control;
use crate::libs::console::direct::{self, Event, Handle, Shared};
use crate::libs::console::ship::read_at;
use crate::libs::credentials::Credentials;
use crate::libs::error::AgentError;
use crate::libs::qemu::VmPaths;
use crate::libs::runtime::LocalVm;

/// How often the log is looked at while the socket is up. The echo of a keystroke
/// travels back over this, so it is short; an answer of the API looks at once.
const POLL: Duration = Duration::from_millis(10);
const CHUNK: usize = 64 * 1024;
/// How long a VM waits before its socket is dialled again.
const RETRY: Duration = Duration::from_secs(5);
/// How long the guest's console is held after the last key. Letting go gives
/// `naos-runner console` on the host its turn, since the chardev serves one.
const IDLE: Duration = Duration::from_secs(30);

fn runtime(err: impl std::fmt::Display) -> AgentError {
    AgentError::Runtime(format!("console socket: {err}"))
}

/// What the API answers with: how far it holds the log, or how big the viewer's
/// grid is. Neither field arrives on every frame.
#[derive(Debug, Deserialize)]
struct Reply {
    offset: Option<u64>,
    cols: Option<u16>,
    rows: Option<u16>,
    /// A viewer took the console and wants the screen painted again, whatever its size.
    #[serde(default)]
    redraw: bool,
    /// Who holds the claim on the guest's size and keyboard; a direct attach types only then.
    owner: Option<String>,
}

/// The API's answer about one direct attach.
#[derive(Debug, Deserialize)]
struct DirectReply {
    direct: String,
    #[serde(default)]
    attached: bool,
    user: Option<String>,
    refused: Option<String>,
    driving: Option<bool>,
    cols: Option<u16>,
    rows: Option<u16>,
    #[serde(default)]
    typing: bool,
    end: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Typing {
    No,
    Asked,
    Recorded,
}

/// A direct attach as its run's session sees it. The first keys wait until the API
/// has recorded that the keyboard was taken.
struct Direct {
    client: mpsc::Sender<Message>,
    pending: Option<oneshot::Sender<Result<String, String>>>,
    typing: Typing,
    held: Vec<u8>,
}

const MAX_HELD: usize = 64 * 1024;

/// One socket per running VM, kept while the VM runs. The console report in
/// `ship.rs` is the fallback and stands down for a VM this holds.
#[derive(Default)]
pub struct Sessions {
    live: HashMap<String, JoinHandle<()>>,
    failed: HashMap<String, Instant>,
    direct: Arc<Shared>,
}

impl Sessions {
    pub fn with_direct(direct: Arc<Shared>) -> Self {
        Self {
            direct,
            ..Self::default()
        }
    }

    pub fn holds(&self, vm_id: &str) -> bool {
        self.live.get(vm_id).is_some_and(|task| !task.is_finished())
    }

    /// A socket that died is not opened again on the next tick, or a broken one
    /// would be dialled once a second forever.
    fn waiting(&self, vm_id: &str) -> bool {
        self.failed
            .get(vm_id)
            .is_some_and(|at| at.elapsed() < RETRY)
    }

    pub fn keep(
        &mut self,
        api_url: &Url,
        credentials: &Credentials,
        vm_dir: &Path,
        running: &[LocalVm],
    ) {
        // A dropped JoinHandle detaches its task, so one whose VM left is aborted.
        self.live.retain(|vm_id, task| {
            let keep = !task.is_finished() && running.iter().any(|vm| &vm.vm_id == vm_id);
            if !keep {
                task.abort();
            }
            keep
        });
        self.failed
            .retain(|vm_id, _| running.iter().any(|vm| &vm.vm_id == vm_id));
        for vm in running {
            if self.live.contains_key(&vm.vm_id) {
                continue;
            }
            if self.waiting(&vm.vm_id) {
                continue;
            }
            let Some(url) = socket_url(api_url, &credentials.runner_id, &vm.run_id) else {
                tracing::warn!(vm_id = %vm.vm_id, "the VM's run id is not a safe path segment");
                continue;
            };
            let paths = VmPaths::new(vm_dir.join(&vm.vm_id));
            let credentials = credentials.clone();
            let run_id = vm.run_id.clone();
            let vm_id = vm.vm_id.clone();
            let shared = Arc::clone(&self.direct);
            self.failed.insert(vm_id.clone(), Instant::now());
            self.live.insert(
                vm_id,
                tokio::spawn(async move {
                    match session(&url, credentials, &run_id, paths, POLL, shared).await {
                        Ok(()) => tracing::info!(run_id, "console socket closed"),
                        Err(err) => tracing::warn!(error = %err, run_id, "console socket failed"),
                    }
                }),
            );
        }
    }
}

/// The same host with a websocket scheme. Built by hand because `Url::set_scheme`
/// refuses some of these swaps outright.
pub fn socket_base(api_url: &Url) -> String {
    let base = api_url.as_str().trim_end_matches('/');
    match base.strip_prefix("https") {
        Some(rest) => format!("wss{rest}"),
        None => match base.strip_prefix("http") {
            Some(rest) => format!("ws{rest}"),
            None => base.to_string(),
        },
    }
}

fn socket_url(api_url: &Url, runner_id: &str, run_id: &str) -> Option<String> {
    let base = socket_base(api_url);
    (safe_segment(runner_id) && safe_segment(run_id))
        .then(|| format!("{base}/api/v1/runners/{runner_id}/runs/{run_id}/console"))
}

/// Ships the log as it grows and writes back whatever the driver types. The VM's
/// console socket is opened on the first key, so a run nobody types into leaves
/// it free for `naos-runner console`.
async fn session(
    url: &str,
    credentials: Credentials,
    run_id: &str,
    paths: VmPaths,
    poll: Duration,
    shared: Arc<Shared>,
) -> Result<(), AgentError> {
    let mut request = url.into_client_request().map_err(runtime)?;
    request.headers_mut().insert(
        AUTHORIZATION,
        format!("Bearer {}", credentials.token)
            .parse()
            .map_err(runtime)?,
    );
    let (mut socket, _) =
        tokio_tungstenite::connect_async_with_config(request, Some(socket_config()), false)
            .await
            .map_err(runtime)?;
    tracing::info!(run_id, url, "console socket open");

    let mut offset: u64 = 0;
    let mut sent = false;
    // held open while the keys keep coming: connecting for every one of them loses
    // bytes and trips over the chardev's backlog
    let mut to_vm: Option<Keyboard> = None;
    let mut typed_at = Instant::now();
    let mut size: Option<(u16, u16)> = None;
    let mut buffer = vec![0u8; CHUNK];
    let mut ticker = tokio::time::interval(poll);
    let (events_sender, mut events) = mpsc::channel(64);
    let _registered = shared.register(
        run_id,
        Handle {
            events: events_sender,
            log: paths.console_log(),
        },
    );
    let mut directs: HashMap<String, Direct> = HashMap::new();
    let mut owner: Option<String> = None;
    loop {
        tokio::select! {
            message = socket.next() => {
                let Some(message) = message else { return Ok(()) };
                match message.map_err(runtime)? {
                    Message::Text(text) => {
                        let value: Value = serde_json::from_str(text.as_str()).map_err(runtime)?;
                        if value.get("direct").is_some() {
                            let answer: DirectReply = serde_json::from_value(value).map_err(runtime)?;
                            answered(answer, &mut directs, owner.as_deref(), &mut to_vm, &paths, run_id).await;
                            continue;
                        }
                        let reply: Reply = serde_json::from_value(value).map_err(runtime)?;
                        if let Some(held) = reply.owner {
                            owner = (!held.is_empty()).then_some(held);
                        }
                        if let Some(held) = reply.offset {
                            offset = held;
                            sent = false;
                            ticker.reset_immediately();
                        }
                        if let (Some(cols), Some(rows)) = (reply.cols, reply.rows) {
                            if size == Some((cols, rows)) && !reply.redraw {
                                tracing::debug!(run_id, cols, rows, "guest already has this size");
                            } else {
                                match control::resize(&paths.control(), cols, rows, reply.redraw).await {
                                    Ok(()) => {
                                        tracing::info!(run_id, cols, rows, "guest told its size");
                                        size = Some((cols, rows));
                                    }
                                    Err(err) => {
                                        tracing::warn!(error = %err, run_id, "console stays its size");
                                    }
                                }
                            }
                        }
                    }
                    Message::Binary(keys) => {
                        typed_at = Instant::now();
                        if let Err(err) = type_in(&mut to_vm, &paths, &keys).await {
                            // The guest's console is one socket and someone else may hold
                            // it; that loses the keys, and never the session.
                            tracing::warn!(error = %err, run_id, "the keys did not reach the guest");
                            to_vm = None;
                        }
                    }
                    Message::Close(_) => return Ok(()),
                    _ => {}
                }
            }
            Some(event) = events.recv() => {
                if let Some(frame) = asked(event, &mut directs, owner.as_deref()) {
                    socket.send(Message::text(frame.to_string())).await.map_err(runtime)?;
                }
                for (sid, keys) in typed(&mut directs, owner.as_deref()) {
                    typed_at = Instant::now();
                    if let Err(err) = type_in(&mut to_vm, &paths, &keys).await {
                        tracing::warn!(error = %err, run_id, sid, "the keys did not reach the guest");
                        to_vm = None;
                    }
                }
            }
            _ = ticker.tick(), if !sent => {
                if to_vm.is_some() && typed_at.elapsed() > IDLE {
                    to_vm = None;
                }
                let read = read_at(&paths.console_log(), offset, &mut buffer)?;
                if read > 0 {
                    let mut frame = offset.to_be_bytes().to_vec();
                    frame.extend_from_slice(&buffer[..read]);
                    socket.send(Message::Binary(frame.into())).await.map_err(runtime)?;
                    sent = true;
                }
            }
        }
    }
}

/// What a direct attach asks, turned into the frame the API is sent, if any.
fn asked(
    event: Event,
    directs: &mut HashMap<String, Direct>,
    owner: Option<&str>,
) -> Option<Value> {
    match event {
        Event::Attach {
            sid,
            ticket,
            client,
            reply,
        } => {
            if directs.len() >= direct::MAX_DIRECT {
                let _ = reply.send(Err("too many direct attaches on this run".into()));
                return None;
            }
            directs.insert(
                sid.clone(),
                Direct {
                    client,
                    pending: Some(reply),
                    typing: Typing::No,
                    held: Vec::new(),
                },
            );
            Some(json!({"direct": sid, "ticket": ticket}))
        }
        Event::Size {
            sid,
            cols,
            rows,
            take,
        } => directs
            .contains_key(&sid)
            .then(|| json!({"direct": sid, "cols": cols, "rows": rows, "take": take})),
        Event::Keys { sid, keys } => {
            let held = directs.get_mut(&sid)?;
            // keys typed while another viewer drives go nowhere, as they would through the API
            if owner != Some(sid.as_str()) || held.pending.is_some() {
                return None;
            }
            if held.held.len() + keys.len() <= MAX_HELD {
                held.held.extend_from_slice(&keys);
            }
            (held.typing == Typing::No).then(|| {
                held.typing = Typing::Asked;
                json!({"direct": sid, "typing": true})
            })
        }
        Event::End { sid } => directs
            .remove(&sid)
            .map(|_| json!({"direct": sid, "end": true})),
    }
}

/// The keys of every direct attach that drives and whose taking the API has recorded.
fn typed(directs: &mut HashMap<String, Direct>, owner: Option<&str>) -> Vec<(String, Vec<u8>)> {
    directs
        .iter_mut()
        .filter(|(sid, held)| {
            held.typing == Typing::Recorded && !held.held.is_empty() && owner == Some(sid.as_str())
        })
        .map(|(sid, held)| (sid.clone(), std::mem::take(&mut held.held)))
        .collect()
}

async fn answered(
    answer: DirectReply,
    directs: &mut HashMap<String, Direct>,
    owner: Option<&str>,
    to_vm: &mut Option<Keyboard>,
    paths: &VmPaths,
    run_id: &str,
) {
    let sid = answer.direct;
    let Some(held) = directs.get_mut(&sid) else {
        return;
    };
    if let Some(reason) = answer.refused {
        if let Some(reply) = held.pending.take() {
            let _ = reply.send(Err(reason));
        }
        directs.remove(&sid);
        return;
    }
    if let Some(reason) = answer.end {
        let frame = CloseFrame {
            code: CloseCode::Policy,
            reason: reason.into(),
        };
        let _ = held.client.try_send(Message::Close(Some(frame)));
        directs.remove(&sid);
        return;
    }
    if answer.attached {
        if let Some(reply) = held.pending.take() {
            let _ = reply.send(Ok(answer.user.unwrap_or_default()));
        }
    }
    if let (Some(driving), Some(cols), Some(rows)) = (answer.driving, answer.cols, answer.rows) {
        let frame = json!({"driving": driving, "cols": cols, "rows": rows});
        let _ = held.client.try_send(Message::text(frame.to_string()));
    }
    if answer.typing {
        held.typing = Typing::Recorded;
        if owner == Some(sid.as_str()) && !held.held.is_empty() {
            let keys = std::mem::take(&mut held.held);
            if let Err(err) = type_in(to_vm, paths, &keys).await {
                tracing::warn!(error = %err, run_id, sid, "the keys did not reach the guest");
                *to_vm = None;
            }
        }
    }
}

/// The guest's console socket held for typing. QEMU sends the console to every
/// client, so what comes back is drained: left unread it fills the socket and
/// QEMU stalls the guest's serial output. The log already carries all of it.
struct Keyboard {
    keys: OwnedWriteHalf,
    drain: JoinHandle<()>,
}

impl Keyboard {
    async fn open(paths: &VmPaths) -> Result<Self, AgentError> {
        let (mut echo, keys) = UnixStream::connect(paths.console()).await?.into_split();
        let drain = tokio::spawn(async move {
            let _ = tokio::io::copy(&mut echo, &mut tokio::io::sink()).await;
        });
        Ok(Self { keys, drain })
    }
}

impl Drop for Keyboard {
    fn drop(&mut self) {
        self.drain.abort();
    }
}

/// Writes the keys into the VM's console socket, opening it on the first one.
async fn type_in(
    to_vm: &mut Option<Keyboard>,
    paths: &VmPaths,
    keys: &[u8],
) -> Result<(), AgentError> {
    let keyboard = match to_vm {
        Some(keyboard) => keyboard,
        None => to_vm.insert(Keyboard::open(paths).await?),
    };
    keyboard.keys.write_all(keys).await?;
    keyboard.keys.flush().await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn the_next_frame_follows_the_answer_of_the_api_without_a_tick() {
        let dir = tempfile::tempdir().expect("dir");
        let paths = VmPaths::new(dir.path().to_path_buf());
        std::fs::write(paths.console_log(), vec![b'x'; CHUNK + 1]).expect("log");
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let url = format!("ws://{}/console", listener.local_addr().expect("addr"));
        let credentials = Credentials {
            runner_id: "rnr_alpha".into(),
            token: "alpha-token".into(),
        };
        let hour = Duration::from_secs(3600);
        let shipping = tokio::spawn(async move {
            session(&url, credentials, "run_alpha", paths, hour, Arc::default()).await
        });
        let (stream, _) = listener.accept().await.expect("accept");
        let mut api = tokio_tungstenite::accept_async(stream)
            .await
            .expect("handshake");

        let first = api.next().await.expect("frame").expect("frame").into_data();
        assert_eq!(first.len(), 8 + CHUNK);
        let answer = format!("{{\"offset\":{CHUNK}}}");
        api.send(Message::Text(answer.into()))
            .await
            .expect("answer");
        let second = tokio::time::timeout(Duration::from_secs(5), api.next())
            .await
            .expect("the next frame waited for the tick")
            .expect("frame")
            .expect("frame")
            .into_data();
        assert_eq!(second[..8], (CHUNK as u64).to_be_bytes());
        assert_eq!(&second[8..], b"x");
        shipping.abort();
    }

    #[tokio::test]
    async fn the_guest_is_told_to_redraw_even_when_its_size_holds() {
        use tokio::io::AsyncBufReadExt;

        let dir = tempfile::tempdir().expect("dir");
        let paths = VmPaths::new(dir.path().to_path_buf());
        let guest = tokio::net::UnixListener::bind(paths.control()).expect("control");
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let url = format!("ws://{}/console", listener.local_addr().expect("addr"));
        let credentials = Credentials {
            runner_id: "rnr_alpha".into(),
            token: "alpha-token".into(),
        };
        let hour = Duration::from_secs(3600);
        let shipping = tokio::spawn(async move {
            session(&url, credentials, "run_alpha", paths, hour, Arc::default()).await
        });
        let (stream, _) = listener.accept().await.expect("accept");
        let mut api = tokio_tungstenite::accept_async(stream)
            .await
            .expect("handshake");

        for frame in [
            r#"{"cols":80,"rows":24}"#,
            r#"{"cols":80,"rows":24}"#,
            r#"{"cols":80,"rows":24,"redraw":true}"#,
        ] {
            api.send(Message::Text(frame.into())).await.expect("size");
        }
        let (control, _) = guest.accept().await.expect("accept");
        let mut lines = tokio::io::BufReader::new(control).lines();
        let mut told = Vec::new();
        for _ in 0..2 {
            let line = tokio::time::timeout(Duration::from_secs(5), lines.next_line())
                .await
                .expect("the guest was not told")
                .expect("read")
                .expect("line");
            told.push(line);
        }

        assert_eq!(
            told,
            vec![
                r#"{"cols":80,"rows":24}"#.to_owned(),
                r#"{"cols":80,"rows":24,"redraw":true}"#.to_owned()
            ]
        );
        shipping.abort();
    }
}
