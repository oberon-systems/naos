use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader, Lines};
use tokio::net::unix::{OwnedReadHalf, OwnedWriteHalf};
use tokio::net::UnixStream;
use tokio::sync::{Mutex as Held, OwnedMutexGuard};

use crate::libs::error::AgentError;

// The guest syncs the upper disk before it freezes, which can take a while after a large write.
const FREEZE_TIMEOUT: Duration = Duration::from_secs(60);
const THAW_TIMEOUT: Duration = Duration::from_secs(10);

struct Link {
    lines: Lines<BufReader<OwnedReadHalf>>,
    write: OwnedWriteHalf,
}

type Port = Arc<Held<Option<Link>>>;

// QEMU serves one client on the socket, so the console's sizes and a checkpoint's freeze share
// one connection per guest.
static PORTS: LazyLock<Mutex<HashMap<PathBuf, Port>>> = LazyLock::new(Mutex::default);

fn port(socket: &Path) -> Port {
    let mut ports = PORTS
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    ports.retain(|path, _| path.exists());
    Arc::clone(ports.entry(socket.to_path_buf()).or_default())
}

async fn linked<'a>(held: &'a mut Option<Link>, socket: &Path) -> Result<&'a mut Link, AgentError> {
    if held.is_none() {
        let (read, write) = UnixStream::connect(socket).await?.into_split();
        *held = Some(Link {
            lines: BufReader::new(read).lines(),
            write,
        });
    }
    held.as_mut()
        .ok_or_else(|| AgentError::Runtime("the control port is not linked".into()))
}

async fn write(held: &mut Option<Link>, socket: &Path, line: &str) -> Result<(), AgentError> {
    let link = linked(held, socket).await?;
    link.write.write_all(format!("{line}\n").as_bytes()).await?;
    link.write.flush().await?;
    Ok(())
}

/// Tells the guest how big the viewer's grid is, and to paint its screen again on `redraw`. The
/// console carries no resize signal, so the size travels over the control port instead.
pub async fn resize(socket: &Path, cols: u16, rows: u16, redraw: bool) -> Result<(), AgentError> {
    let redraw = if redraw { ",\"redraw\":true" } else { "" };
    let line = format!("{{\"cols\":{cols},\"rows\":{rows}{redraw}}}");
    let port = port(socket);
    let mut held = port.lock().await;
    let sent = write(&mut held, socket, &line).await;
    if sent.is_err() {
        *held = None;
    }
    sent
}

/// Tells the guest the time: its clock stood still while the VM was paused.
pub async fn clock(socket: &Path, seconds: u64) -> Result<(), AgentError> {
    let port = port(socket);
    let mut held = port.lock().await;
    let sent = write(&mut held, socket, &json!({ "clock": seconds }).to_string()).await;
    if sent.is_err() {
        *held = None;
    }
    sent
}

/// The guest's upper disk held frozen, and the port with it.
pub struct Frozen {
    held: OwnedMutexGuard<Option<Link>>,
    socket: PathBuf,
    id: String,
    thawed: bool,
}

/// Asks the guest to sync and freeze its upper disk, and waits until it says it did.
pub async fn freeze(socket: &Path, id: &str) -> Result<Frozen, AgentError> {
    let mut frozen = Frozen {
        held: port(socket).lock_owned().await,
        socket: socket.to_path_buf(),
        id: id.to_owned(),
        thawed: false,
    };
    frozen.ask("freeze", "frozen", FREEZE_TIMEOUT).await?;
    Ok(frozen)
}

impl Frozen {
    pub async fn thaw(mut self) -> Result<(), AgentError> {
        self.ask("thaw", "thawed", THAW_TIMEOUT).await?;
        self.thawed = true;
        Ok(())
    }

    async fn ask(&mut self, verb: &str, wanted: &str, within: Duration) -> Result<(), AgentError> {
        let (socket, id) = (self.socket.as_path(), self.id.as_str());
        let held = &mut self.held;
        let asked = async {
            write(held, socket, &json!({ verb: id }).to_string()).await?;
            let link = linked(held, socket).await?;
            answer(&mut link.lines, wanted, id).await
        };
        tokio::time::timeout(within, asked)
            .await
            .unwrap_or_else(|_| {
                Err(AgentError::Runtime(format!(
                    "the guest did not say {wanted} in time"
                )))
            })
    }
}

// Dropped before the thaw, a failure or a cancelled wait included, it closes the connection,
// and the guest thaws on that.
impl Drop for Frozen {
    fn drop(&mut self) {
        if !self.thawed {
            *self.held = None;
        }
    }
}

async fn answer(
    lines: &mut Lines<BufReader<OwnedReadHalf>>,
    wanted: &str,
    id: &str,
) -> Result<(), AgentError> {
    while let Some(line) = lines.next_line().await? {
        let Ok(reply) = serde_json::from_str::<Value>(&line) else {
            continue;
        };
        if reply.get(wanted).and_then(Value::as_str) == Some(id) {
            return Ok(());
        }
        if reply.get("failed").and_then(Value::as_str) == Some(id) {
            return Err(AgentError::Runtime(format!(
                "the guest could not do {wanted}"
            )));
        }
    }
    Err(AgentError::Runtime(
        "the guest closed its control port".into(),
    ))
}

#[cfg(test)]
mod tests {
    use tokio::net::UnixListener;

    use super::*;

    #[tokio::test]
    async fn a_size_waits_for_the_thaw_and_goes_over_the_same_connection() {
        let dir = tempfile::tempdir().expect("dir");
        let socket = dir.path().join("control.sock");
        let guest = UnixListener::bind(&socket).expect("bind");
        let serving = tokio::spawn(async move {
            let (stream, _) = guest.accept().await.expect("accept");
            let (read, mut write) = stream.into_split();
            let mut lines = BufReader::new(read).lines();
            let mut seen = Vec::new();
            while let Ok(Some(line)) = lines.next_line().await {
                let asked: Value = serde_json::from_str(&line).expect("json");
                for (verb, answer) in [("freeze", "frozen"), ("thaw", "thawed")] {
                    if let Some(id) = asked.get(verb) {
                        let reply = format!("{}\n", json!({ answer: id }));
                        write.write_all(reply.as_bytes()).await.expect("answer");
                    }
                }
                seen.push(line);
                if seen.len() == 3 {
                    return seen;
                }
            }
            seen
        });

        let frozen = freeze(&socket, "checkpoint-1").await.expect("frozen");
        let sizing = tokio::spawn({
            let socket = socket.clone();
            async move { resize(&socket, 80, 24, false).await }
        });
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert!(
            !sizing.is_finished(),
            "the size went out while the guest was frozen"
        );
        frozen.thaw().await.expect("thawed");
        sizing.await.expect("join").expect("sized");

        assert_eq!(
            serving.await.expect("guest"),
            vec![
                r#"{"freeze":"checkpoint-1"}"#,
                r#"{"thaw":"checkpoint-1"}"#,
                r#"{"cols":80,"rows":24}"#,
            ]
        );
    }

    #[tokio::test]
    async fn a_freeze_dropped_without_a_thaw_lets_go_of_the_port() {
        let dir = tempfile::tempdir().expect("dir");
        let socket = dir.path().join("control.sock");
        let guest = UnixListener::bind(&socket).expect("bind");
        let serving = tokio::spawn(async move {
            let (stream, _) = guest.accept().await.expect("accept");
            let (read, mut write) = stream.into_split();
            let mut lines = BufReader::new(read).lines();
            lines.next_line().await.expect("read").expect("freeze");
            write
                .write_all(b"{\"frozen\":\"checkpoint-2\"}\n")
                .await
                .expect("answer");
            lines.next_line().await.expect("read")
        });

        drop(freeze(&socket, "checkpoint-2").await.expect("frozen"));

        let after = tokio::time::timeout(Duration::from_secs(5), serving)
            .await
            .expect("the port stayed open")
            .expect("guest");
        assert_eq!(after, None);
    }

    #[tokio::test]
    async fn a_freeze_cancelled_before_the_answer_lets_go_of_the_port() {
        let dir = tempfile::tempdir().expect("dir");
        let socket = dir.path().join("control.sock");
        let guest = UnixListener::bind(&socket).expect("bind");

        let asking = tokio::spawn({
            let socket = socket.clone();
            async move { freeze(&socket, "checkpoint-3").await.map(drop) }
        });
        let (stream, _) = guest.accept().await.expect("accept");
        let mut lines = BufReader::new(stream).lines();
        lines.next_line().await.expect("read").expect("freeze");
        asking.abort();

        let after = tokio::time::timeout(Duration::from_secs(5), lines.next_line())
            .await
            .expect("the port stayed open");
        assert!(matches!(after, Ok(None)));
    }
}
