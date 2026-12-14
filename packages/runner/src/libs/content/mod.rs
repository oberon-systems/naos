use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::AUTHORIZATION;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;

// The API sends keys, sizes and range asks, none near this; tungstenite would take 64 MiB.
fn socket_config() -> WebSocketConfig {
    WebSocketConfig::default()
        .max_message_size(Some(1 << 20))
        .max_frame_size(Some(1 << 20))
}
use url::Url;

use crate::libs::a2a::remote;
use crate::libs::api::safe_segment;
use crate::libs::console::live::socket_base;
use crate::libs::credentials::{CredentialStore, Credentials};
use crate::libs::error::AgentError;
use crate::libs::ids::random_hex;
use crate::libs::mcp::server_tools;
use crate::libs::network::Unsecured;
use crate::libs::overlay::content::{self, Piece, Side};
use crate::libs::overlay::Diff;
use crate::libs::runtime::{changes_of, checkpoint_of};

/// How long a dropped socket waits before it is dialled again.
const RETRY: Duration = Duration::from_secs(5);

/// One range of one entry, as the API forwards an operator's ask.
#[derive(Debug, Deserialize)]
struct Ask {
    id: u64,
    run_id: String,
    index: usize,
    side: Side,
    offset: u64,
    length: u64,
    /// The checkpoint whose copy holds the entry; the final diff when absent.
    #[serde(default)]
    checkpoint: Option<u64>,
}

/// The tools of one registry server, as the policy editor asks for them.
#[derive(Deserialize)]
struct ToolsAsk {
    id: u64,
    tools: ToolsOf,
}

#[derive(Deserialize)]
struct ToolsOf {
    server: Value,
    credential: Option<String>,
}

async fn tools_reply(ask: ToolsAsk, unsecured: Arc<Unsecured>) -> Message {
    match server_tools(ask.tools.server, ask.tools.credential, unsecured).await {
        Ok(tools) => piece(ask.id, &Value::Array(tools)),
        Err(err) => failed(ask.id, "tools_failed", &err),
    }
}

/// The card of one registry agent, as an operator asks for it before pinning.
#[derive(Deserialize)]
struct CardAsk {
    id: u64,
    a2a_card: CardOf,
}

#[derive(Deserialize)]
struct CardOf {
    agent: Value,
    credential: Option<String>,
}

async fn card_reply(ask: CardAsk, unsecured: Arc<Unsecured>) -> Message {
    match remote::card_for_operator(&ask.a2a_card.agent, ask.a2a_card.credential, unsecured).await {
        Ok(card) => piece(ask.id, &card),
        Err(err) => failed(ask.id, "card_failed", &err),
    }
}

fn piece(id: u64, value: &Value) -> Message {
    let data = value.to_string().into_bytes();
    let mut frame = id.to_be_bytes().to_vec();
    frame.extend_from_slice(&(data.len() as u64).to_be_bytes());
    frame.extend_from_slice(&data);
    Message::Binary(frame.into())
}

fn failed(id: u64, error: &str, err: &AgentError) -> Message {
    let error_id = random_hex(8).unwrap_or_default();
    tracing::warn!(error_id, error = %err, "{error} on the content socket");
    Message::Text(
        json!({"id": id, "error": error, "error_id": error_id})
            .to_string()
            .into(),
    )
}

/// The collected changes of the Run asked last; a viewer asks many ranges of the same Run.
struct Changes {
    run_id: String,
    checkpoint: Option<u64>,
    upper: PathBuf,
    workspace: Option<PathBuf>,
    diff: Arc<Diff>,
}

fn runtime(err: impl std::fmt::Display) -> AgentError {
    AgentError::Runtime(format!("content socket: {err}"))
}

/// Keeps one socket open to the API for as long as the runner runs. The API sends the ranges
/// operators ask for down it, and the tools of a registry server the policy editor asks for; the
/// runner never listens on a port of its own.
pub async fn serve(
    api_url: Url,
    store: CredentialStore,
    vm_dir: PathBuf,
    unsecured: Arc<Unsecured>,
) {
    loop {
        match store.load() {
            Ok(Some(credentials)) => {
                match session(&api_url, &credentials, &vm_dir, &unsecured).await {
                    Ok(()) => tracing::info!("content socket closed"),
                    Err(err) => tracing::warn!(error = %err, "content socket failed"),
                }
            }
            Ok(None) => {}
            Err(err) => tracing::warn!(error = %err, "content socket has no credentials"),
        }
        tokio::time::sleep(RETRY).await;
    }
}

async fn session(
    api_url: &Url,
    credentials: &Credentials,
    vm_dir: &Path,
    unsecured: &Arc<Unsecured>,
) -> Result<(), AgentError> {
    if !safe_segment(&credentials.runner_id) {
        return Err(AgentError::Runtime(
            "the runner id is not a safe path segment".into(),
        ));
    }
    let url = format!(
        "{}/api/v1/runners/{}/content",
        socket_base(api_url),
        credentials.runner_id
    );
    let mut request = url.as_str().into_client_request().map_err(runtime)?;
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
    tracing::info!(url, "content socket open");
    let mut kept: Option<Arc<Changes>> = None;
    while let Some(message) = socket.next().await {
        let text = match message.map_err(runtime)? {
            Message::Text(text) => text,
            Message::Close(_) => return Ok(()),
            _ => continue,
        };
        if let Ok(ask) = serde_json::from_str::<ToolsAsk>(&text) {
            let reply = tools_reply(ask, Arc::clone(unsecured)).await;
            socket.send(reply).await.map_err(runtime)?;
            continue;
        }
        if let Ok(ask) = serde_json::from_str::<CardAsk>(&text) {
            let reply = card_reply(ask, Arc::clone(unsecured)).await;
            socket.send(reply).await.map_err(runtime)?;
            continue;
        }
        let Ok(ask) = serde_json::from_str::<Ask>(&text) else {
            tracing::warn!("content socket got a frame it does not read");
            continue;
        };
        let reply = match answer(vm_dir, &mut kept, &ask).await {
            Ok(Some(piece)) => {
                let mut frame = ask.id.to_be_bytes().to_vec();
                frame.extend_from_slice(&piece.size.to_be_bytes());
                frame.extend_from_slice(&piece.data);
                Message::Binary(frame.into())
            }
            Ok(None) => Message::Text(json!({"id": ask.id, "absent": true}).to_string().into()),
            Err(err) => {
                // the VM may have moved to the archive since its changes were found
                kept = None;
                let error_id = random_hex(8).unwrap_or_default();
                tracing::warn!(error_id, run_id = ask.run_id, error = %err, "content ask failed");
                Message::Text(
                    json!({"id": ask.id, "error": "read_failed", "error_id": error_id})
                        .to_string()
                        .into(),
                )
            }
        };
        socket.send(reply).await.map_err(runtime)?;
    }
    Ok(())
}

async fn answer(
    vm_dir: &Path,
    kept: &mut Option<Arc<Changes>>,
    ask: &Ask,
) -> Result<Option<Piece>, AgentError> {
    let changes = match kept {
        Some(changes) if changes.run_id == ask.run_id && changes.checkpoint == ask.checkpoint => {
            changes.clone()
        }
        _ => {
            let (vm_dir, run_id, checkpoint) =
                (vm_dir.to_path_buf(), ask.run_id.clone(), ask.checkpoint);
            let found = tokio::task::spawn_blocking(move || locate(&vm_dir, &run_id, checkpoint))
                .await
                .map_err(runtime)??;
            kept.insert(Arc::new(found)).clone()
        }
    };
    let (side, offset, length, index) = (ask.side, ask.offset, ask.length, ask.index);
    tokio::task::spawn_blocking(move || {
        let entry = changes
            .diff
            .entries
            .get(index)
            .ok_or_else(|| AgentError::Runtime(format!("the diff has no entry {index}")))?;
        content::read(
            &changes.upper,
            changes.workspace.as_deref(),
            entry,
            side,
            offset,
            length,
        )
    })
    .await
    .map_err(runtime)?
}

fn locate(vm_dir: &Path, run_id: &str, checkpoint: Option<u64>) -> Result<Changes, AgentError> {
    let found = match checkpoint {
        Some(seq) => checkpoint_of(vm_dir, run_id, seq).map(|(paths, workspace)| {
            (
                paths.checkpoint_upper(seq),
                paths.checkpoint_diff(seq),
                workspace,
            )
        }),
        None => changes_of(vm_dir, run_id)
            .map(|(paths, workspace)| (paths.upper(), paths.diff(), workspace)),
    };
    let (upper, diff, workspace) = found.ok_or_else(|| {
        AgentError::Runtime(format!(
            "run {run_id} has no collected changes on this runner"
        ))
    })?;
    let diff = serde_json::from_slice(&fs::read(diff)?).map_err(runtime)?;
    Ok(Changes {
        run_id: run_id.to_owned(),
        checkpoint,
        upper,
        workspace,
        diff: Arc::new(diff),
    })
}

#[cfg(test)]
mod tests;
