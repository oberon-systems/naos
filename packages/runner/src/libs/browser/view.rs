//! The operator's view of each running browser: the runner speaks CDP to it over vsock, sends
//! its screencast frames to the API and plays the input of whoever holds it. Raw CDP never
//! leaves the runner, and no frame or key is logged or kept.
use std::collections::HashMap;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use tokio::task::JoinHandle;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::AUTHORIZATION;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;
use tokio_vsock::VsockStream;
use url::Url;

use super::client::{get_json, VsockPort};
use super::{hold, release, vm, BROWSER_DIR, CDP_PORT};
use crate::libs::api::safe_segment;
use crate::libs::console::live::socket_base;
use crate::libs::credentials::{CredentialStore, Credentials};
use crate::libs::error::AgentError;
use crate::libs::sandbox::find_pid;

const TICK: Duration = Duration::from_secs(1);
const RETRY: Duration = Duration::from_secs(3);
const FRAME_GAP: Duration = Duration::from_millis(200);
const TARGET_CHECK: Duration = Duration::from_secs(2);
const HTTP_TIMEOUT: Duration = Duration::from_secs(5);
const MAX_FRAME: usize = 1 << 20;
const MAX_INPUT: usize = 8 * 1024;
const MAX_TEXT: usize = 4096;
const MAX_COORD: f64 = 10_000.0;

type Cdp = tokio_tungstenite::WebSocketStream<VsockStream>;

fn runtime(err: impl std::fmt::Display) -> AgentError {
    AgentError::Runtime(format!("browser view: {err}"))
}

fn config(limit: usize) -> WebSocketConfig {
    WebSocketConfig::default()
        .max_message_size(Some(limit))
        .max_frame_size(Some(limit))
}

/// Keeps one view session per running browser VM, for as long as the VM runs.
pub async fn serve(api_url: Url, store: CredentialStore, vm_dir: PathBuf) {
    let root = vm_dir.join(BROWSER_DIR);
    let mut live: HashMap<String, (String, JoinHandle<()>)> = HashMap::new();
    loop {
        if let Err(err) = keep(&api_url, &store, &root, &mut live) {
            tracing::warn!(error = %err, "browser views failed");
        }
        tokio::time::sleep(TICK).await;
    }
}

fn keep(
    api_url: &Url,
    store: &CredentialStore,
    root: &std::path::Path,
    live: &mut HashMap<String, (String, JoinHandle<()>)>,
) -> Result<(), AgentError> {
    let Some(credentials) = store.load()? else {
        return Ok(());
    };
    let running: Vec<vm::BrowserMeta> = vm::listed(root)?
        .into_iter()
        .map(|(meta, _)| meta)
        .filter(|meta| !meta.run_id.is_empty() && find_pid(&meta.id).is_some())
        .collect();
    live.retain(|id, (run_id, task)| {
        let keep = running.iter().any(|meta| &meta.id == id);
        if !keep {
            task.abort();
            release(run_id);
        }
        keep
    });
    for meta in running {
        if live.contains_key(&meta.id) {
            continue;
        }
        if !(safe_segment(&credentials.runner_id) && safe_segment(&meta.run_id)) {
            continue;
        }
        let url = format!(
            "{}/api/v1/runners/{}/runs/{}/browser",
            socket_base(api_url),
            credentials.runner_id,
            meta.run_id
        );
        let credentials = credentials.clone();
        let run_id = meta.run_id.clone();
        let cid = meta.cid;
        let task = tokio::spawn(async move {
            loop {
                match session(&url, &credentials, &run_id, cid).await {
                    Ok(()) => tracing::info!(run_id, "browser view closed"),
                    Err(err) => tracing::warn!(error = %err, run_id, "browser view failed"),
                }
                release(&run_id);
                tokio::time::sleep(RETRY).await;
            }
        });
        live.insert(meta.id, (meta.run_id, task));
    }
    Ok(())
}

async fn session(
    url: &str,
    credentials: &Credentials,
    run_id: &str,
    cid: u32,
) -> Result<(), AgentError> {
    let mut request = url.into_client_request().map_err(runtime)?;
    request.headers_mut().insert(
        AUTHORIZATION,
        format!("Bearer {}", credentials.token)
            .parse()
            .map_err(runtime)?,
    );
    let (mut api, _) =
        tokio_tungstenite::connect_async_with_config(request, Some(config(MAX_INPUT * 2)), false)
            .await
            .map_err(runtime)?;
    tracing::info!(run_id, "browser view open");
    let (mut cdp, mut target) = open_cdp(cid).await?;
    let mut ids = 1u64;
    let mut pending: Option<Vec<u8>> = None;
    let mut sent_at = Instant::now() - FRAME_GAP;
    let mut viewport: Option<(u64, u64)> = None;
    let mut ticker = tokio::time::interval(FRAME_GAP);
    let mut checked_at = Instant::now();
    loop {
        tokio::select! {
            message = api.next() => {
                let Some(message) = message else { return Ok(()) };
                match message.map_err(runtime)? {
                    Message::Text(text) if text.len() <= MAX_INPUT => {
                        let Ok(asked) = serde_json::from_str::<Value>(text.as_str()) else { continue };
                        match asked.get("held").and_then(Value::as_bool) {
                            Some(true) => hold(run_id, asked["user"].as_str().unwrap_or("an operator")),
                            Some(false) => release(run_id),
                            None => {}
                        }
                        if super::holder(run_id).is_none() {
                            continue;
                        }
                        for (method, params) in asked.get("input").map(commands).unwrap_or_default() {
                            ids += 1;
                            let command = json!({"id": ids, "method": method, "params": params});
                            cdp.send(Message::text(command.to_string())).await.map_err(runtime)?;
                        }
                    }
                    Message::Close(_) => return Ok(()),
                    _ => {}
                }
            }
            message = cdp.next() => {
                let Some(message) = message else {
                    return Err(runtime("the browser closed its DevTools socket"));
                };
                let Message::Text(text) = message.map_err(runtime)? else { continue };
                let Ok(event) = serde_json::from_str::<Value>(text.as_str()) else { continue };
                if event["method"] != "Page.screencastFrame" {
                    continue;
                }
                let params = &event["params"];
                ids += 1;
                let ack = json!({"id": ids, "method": "Page.screencastFrameAck", "params": {"sessionId": params["sessionId"]}});
                cdp.send(Message::text(ack.to_string())).await.map_err(runtime)?;
                let size = (
                    params.pointer("/metadata/deviceWidth").and_then(Value::as_f64).unwrap_or_default() as u64,
                    params.pointer("/metadata/deviceHeight").and_then(Value::as_f64).unwrap_or_default() as u64,
                );
                if viewport != Some(size) {
                    viewport = Some(size);
                    let told = json!({"viewport": {"width": size.0, "height": size.1}});
                    api.send(Message::text(told.to_string())).await.map_err(runtime)?;
                }
                match params["data"].as_str().and_then(decode) {
                    Some(frame) if frame.len() <= MAX_FRAME => pending = Some(frame),
                    _ => {}
                }
            }
            _ = ticker.tick() => {
                if sent_at.elapsed() >= FRAME_GAP {
                    if let Some(frame) = pending.take() {
                        api.send(Message::Binary(frame.into())).await.map_err(runtime)?;
                        sent_at = Instant::now();
                    }
                }
                // The agent may have moved to another tab; DevTools lists the page used last first.
                if checked_at.elapsed() >= TARGET_CHECK {
                    checked_at = Instant::now();
                    if let Ok(found) = page(cid).await {
                        if found != target {
                            let (moved, id) = open_cdp(cid).await?;
                            cdp = moved;
                            target = id;
                        }
                    }
                }
            }
        }
    }
}

/// The id of the page DevTools lists first, the one used last.
async fn page(cid: u32) -> Result<String, AgentError> {
    let targets = get_json(&VsockPort(cid, CDP_PORT), "/json/list", HTTP_TIMEOUT).await?;
    targets
        .as_array()
        .into_iter()
        .flatten()
        .filter(|target| target["type"] == "page")
        .filter_map(|target| target["id"].as_str())
        .find(|id| id.len() <= 64 && id.bytes().all(|b| b.is_ascii_alphanumeric()))
        .map(str::to_owned)
        .ok_or_else(|| runtime("the browser has no page"))
}

async fn open_cdp(cid: u32) -> Result<(Cdp, String), AgentError> {
    use crate::libs::sandbox::client::Dial;
    let id = page(cid).await?;
    let stream = VsockPort(cid, CDP_PORT).dial().await.map_err(runtime)?;
    let url = format!("ws://127.0.0.1:9222/devtools/page/{id}");
    let (mut cdp, _) =
        tokio_tungstenite::client_async_with_config(url, stream, Some(config(4 * MAX_FRAME)))
            .await
            .map_err(runtime)?;
    let start = json!({"id": 1, "method": "Page.startScreencast", "params": {
        "format": "jpeg", "quality": 60, "maxWidth": 1280, "maxHeight": 800,
    }});
    cdp.send(Message::text(start.to_string()))
        .await
        .map_err(runtime)?;
    Ok((cdp, id))
}

fn number(value: &Value, name: &str, bound: f64) -> Option<f64> {
    value[name]
        .as_f64()
        .filter(|number| number.is_finite() && number.abs() <= bound)
}

fn short(value: &Value, name: &str) -> Option<String> {
    value[name]
        .as_str()
        .filter(|text| !text.is_empty() && text.len() <= 32 && !text.chars().any(char::is_control))
        .map(str::to_owned)
}

/// The key codes DevTools needs to make a key act, not only type.
fn key_code(key: &str) -> Option<(u64, Option<&'static str>)> {
    Some(match key {
        "Enter" => (13, Some("\r")),
        "Backspace" => (8, None),
        "Tab" => (9, None),
        "Escape" => (27, None),
        "Delete" => (46, None),
        "ArrowLeft" => (37, None),
        "ArrowUp" => (38, None),
        "ArrowRight" => (39, None),
        "ArrowDown" => (40, None),
        "Home" => (36, None),
        "End" => (35, None),
        "PageUp" => (33, None),
        "PageDown" => (34, None),
        _ => return None,
    })
}

/// One input of the operator as the DevTools commands that play it; anything else is dropped.
pub fn commands(input: &Value) -> Vec<(&'static str, Value)> {
    let parsed = match input["type"].as_str() {
        Some("mouse") => (|| {
            let kind = match input["action"].as_str()? {
                "down" => "mousePressed",
                "up" => "mouseReleased",
                "move" => "mouseMoved",
                _ => return None,
            };
            let button = input["button"].as_str().unwrap_or("none");
            if !matches!(button, "left" | "middle" | "right" | "none") {
                return None;
            }
            let clicks = input["clicks"].as_u64().unwrap_or(0).min(3);
            Some(vec![(
                "Input.dispatchMouseEvent",
                json!({
                    "type": kind, "x": number(input, "x", MAX_COORD)?, "y": number(input, "y", MAX_COORD)?,
                    "button": button, "clickCount": clicks,
                }),
            )])
        })(),
        Some("wheel") => (|| {
            Some(vec![(
                "Input.dispatchMouseEvent",
                json!({
                    "type": "mouseWheel", "x": number(input, "x", MAX_COORD)?, "y": number(input, "y", MAX_COORD)?,
                    "deltaX": number(input, "dx", MAX_COORD)?, "deltaY": number(input, "dy", MAX_COORD)?,
                }),
            )])
        })(),
        Some("key") => (|| {
            let key = short(input, "key")?;
            let (code, text) = key_code(&key)?;
            let params = match input["action"].as_str()? {
                "down" => match text {
                    Some(text) => {
                        json!({"type": "keyDown", "key": key, "windowsVirtualKeyCode": code, "text": text})
                    }
                    None => {
                        json!({"type": "rawKeyDown", "key": key, "windowsVirtualKeyCode": code})
                    }
                },
                "up" => json!({"type": "keyUp", "key": key, "windowsVirtualKeyCode": code}),
                _ => return None,
            };
            Some(vec![("Input.dispatchKeyEvent", params)])
        })(),
        Some("text") => input["text"]
            .as_str()
            .filter(|text| !text.is_empty() && text.len() <= MAX_TEXT)
            .map(|text| vec![("Input.insertText", json!({"text": text}))]),
        _ => None,
    };
    parsed.unwrap_or_default()
}

/// Standard base64, as DevTools sends its frames.
pub fn decode(text: &str) -> Option<Vec<u8>> {
    let value = |byte: u8| -> Option<u32> {
        Some(
            match byte {
                b'A'..=b'Z' => byte - b'A',
                b'a'..=b'z' => byte - b'a' + 26,
                b'0'..=b'9' => byte - b'0' + 52,
                b'+' => 62,
                b'/' => 63,
                _ => return None,
            }
            .into(),
        )
    };
    let text = text.trim_end_matches('=').as_bytes();
    let mut out = Vec::with_capacity(text.len() / 4 * 3 + 2);
    for chunk in text.chunks(4) {
        let mut bits = 0u32;
        for (at, byte) in chunk.iter().enumerate() {
            bits |= value(*byte)? << (18 - 6 * at);
        }
        let bytes = bits.to_be_bytes();
        match chunk.len() {
            4 => out.extend_from_slice(&bytes[1..4]),
            3 => out.extend_from_slice(&bytes[1..3]),
            2 => out.push(bytes[1]),
            _ => return None,
        }
    }
    Some(out)
}
