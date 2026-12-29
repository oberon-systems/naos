use std::io::{self, IsTerminal, Read, Write};
use std::thread;
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use rustix::termios::{self, OptionalActions, Termios};
use serde_json::{json, Value};
use tokio::signal::unix::{signal, SignalKind};
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::Message;

use crate::libs::api::{Api, Socket};
use crate::libs::direct;
use crate::libs::error::{CliError, Result};
use crate::libs::output;

pub const DETACH: u8 = 0x1d;
pub const VIEW: &str = "terminal";
/// A claim the api does not hear about for fifteen seconds ages out.
pub const CLAIM_EVERY: Duration = Duration::from_secs(5);
const BUFFER: usize = 4096;
const COLS: (u16, u16) = (20, 500);
const ROWS: (u16, u16) = (5, 200);
const FALLBACK: (u16, u16) = (80, 24);

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Ended {
    Detached,
    Closed,
}

fn terminal(err: impl std::fmt::Display) -> CliError {
    CliError::Terminal(err.to_string())
}

struct RawMode(Termios);

impl RawMode {
    fn enter() -> Result<Option<Self>> {
        let stdin = io::stdin();
        if !stdin.is_terminal() {
            return Ok(None);
        }
        let saved = termios::tcgetattr(&stdin).map_err(terminal)?;
        let mut raw = saved.clone();
        raw.make_raw();
        termios::tcsetattr(&stdin, OptionalActions::Now, &raw).map_err(terminal)?;
        Ok(Some(Self(saved)))
    }
}

impl Drop for RawMode {
    fn drop(&mut self) {
        let _ = termios::tcsetattr(io::stdin(), OptionalActions::Now, &self.0);
    }
}

pub fn grid() -> (u16, u16) {
    let (cols, rows) = termios::tcgetwinsize(io::stdout())
        .map(|size| (size.ws_col, size.ws_row))
        .unwrap_or(FALLBACK);
    if cols == 0 || rows == 0 {
        return FALLBACK;
    }
    (cols.clamp(COLS.0, COLS.1), rows.clamp(ROWS.0, ROWS.1))
}

pub fn size_frame((cols, rows): (u16, u16), take: bool) -> Message {
    Message::text(json!({"cols": cols, "rows": rows, "view": VIEW, "take": take}).to_string())
}

async fn send(socket: &mut Socket, message: Message) -> Result<()> {
    socket
        .send(message)
        .await
        .map_err(|err| CliError::Transport(err.to_string()))
}

/// Carries the guest's output to `out` and the keys to the guest until Ctrl-] or
/// the socket's end. Keys typed while another viewer drives take the keyboard back first.
pub async fn session(
    mut socket: Socket,
    mut keys: mpsc::Receiver<Vec<u8>>,
    mut sizes: mpsc::Receiver<(u16, u16)>,
    mut size: (u16, u16),
    out: &mut (impl Write + Send),
    claim_every: Duration,
) -> Result<Ended> {
    send(&mut socket, size_frame(size, true)).await?;
    let mut driving = true;
    let mut keep = tokio::time::interval(claim_every);
    keep.tick().await;
    let ended = loop {
        tokio::select! {
            message = socket.next() => match message {
                Some(Ok(Message::Binary(data))) => {
                    out.write_all(&data)?;
                    out.flush()?;
                }
                Some(Ok(Message::Text(text))) => {
                    let answer: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
                    if let Some(now) = answer.get("driving").and_then(Value::as_bool) {
                        driving = now;
                    }
                }
                Some(Ok(Message::Close(_))) | None | Some(Err(_)) => break Ended::Closed,
                Some(Ok(_)) => {}
            },
            typed = keys.recv() => {
                let Some(chunk) = typed else { break Ended::Detached };
                let (sent, detach) = match chunk.iter().position(|byte| *byte == DETACH) {
                    Some(at) => (&chunk[..at], true),
                    None => (&chunk[..], false),
                };
                if !sent.is_empty() {
                    if !driving {
                        send(&mut socket, size_frame(size, true)).await?;
                        driving = true;
                    }
                    send(&mut socket, Message::binary(sent.to_vec())).await?;
                }
                if detach {
                    break Ended::Detached;
                }
            },
            Some(grid) = sizes.recv() => {
                size = grid;
                send(&mut socket, size_frame(size, false)).await?;
            },
            _ = keep.tick() => send(&mut socket, size_frame(size, false)).await?,
        }
    };
    let _ = socket.close(None).await;
    Ok(ended)
}

fn read_keys(sender: mpsc::Sender<Vec<u8>>) {
    let mut stdin = io::stdin().lock();
    let mut buffer = [0u8; BUFFER];
    while let Ok(read) = stdin.read(&mut buffer) {
        if read == 0 || sender.blocking_send(buffer[..read].to_vec()).is_err() {
            break;
        }
    }
}

/// How the console is reached: past the api to the runner, through the api, or the first
/// that works.
#[derive(Debug, Clone, Copy, PartialEq, Eq, clap::ValueEnum)]
pub enum Via {
    Auto,
    Direct,
    Api,
}

async fn through_api(api: &mut Api, run: &str) -> Result<Socket> {
    api.socket(&["runs", run, "attach"], &[("replay", "none".into())])
        .await
}

async fn straight(api: &mut Api, run: &str) -> Result<Socket> {
    let granted = direct::grant(api, run).await?;
    direct::connect(&granted, run).await
}

async fn opened(api: &mut Api, run: &str, via: Via) -> Result<Socket> {
    match via {
        Via::Api => through_api(api, run).await,
        Via::Direct => straight(api, run).await,
        Via::Auto => match straight(api, run).await {
            Ok(socket) => Ok(socket),
            // a runner that takes no direct attach is the usual case, not worth a word
            Err(CliError::Api { status: 409, .. }) => through_api(api, run).await,
            Err(err) => {
                output::note(format_args!(
                    "naos-cli: no direct attach ({err}); attaching through the api"
                ));
                through_api(api, run).await
            }
        },
    }
}

pub async fn attach(api: &mut Api, run: &str, via: Via) -> Result<Ended> {
    let socket = opened(api, run, via).await?;
    let (key_sender, keys) = mpsc::channel(64);
    let (size_sender, sizes) = mpsc::channel(4);
    let mut winch = signal(SignalKind::window_change())?;
    tokio::spawn(async move {
        while winch.recv().await.is_some() {
            if size_sender.send(grid()).await.is_err() {
                break;
            }
        }
    });
    output::note(format_args!("attached to {run}, detach with Ctrl-]"));
    let raw = RawMode::enter()?;
    thread::spawn(move || read_keys(key_sender));
    let mut stdout = io::stdout();
    let ended = session(socket, keys, sizes, grid(), &mut stdout, CLAIM_EVERY).await;
    drop(raw);
    match &ended {
        Ok(Ended::Detached) => output::note(format_args!("\r\ndetached from {run}")),
        Ok(Ended::Closed) => output::note(format_args!("\r\nthe console of {run} closed")),
        Err(_) => output::note(""),
    }
    ended
}

#[cfg(test)]
mod tests;
