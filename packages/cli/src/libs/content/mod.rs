use futures_util::{SinkExt, StreamExt};
use serde_json::Value;
use tokio_tungstenite::tungstenite::Message;

use crate::libs::api::Socket;
use crate::libs::error::{CliError, Result};

/// The most the api hands back for one ask.
pub const CHUNK: u64 = 256 * 1024;
/// A side is read up to this much for a diff on screen.
pub const SHOWN: u64 = 1 << 20;
// side byte, offset, the side's whole size
const HEAD: usize = 17;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Side {
    Absent,
    Present { data: Vec<u8>, size: u64 },
}

impl Side {
    pub fn truncated(&self) -> bool {
        matches!(self, Self::Present { data, size } if (data.len() as u64) < *size)
    }

    pub fn bytes(&self) -> Option<&[u8]> {
        match self {
            Self::Absent => None,
            Self::Present { data, .. } => Some(data),
        }
    }
}

fn code(side: &str) -> u8 {
    u8::from(side == "agent")
}

fn number(bytes: &[u8]) -> u64 {
    bytes
        .iter()
        .fold(0, |acc, byte| (acc << 8) | u64::from(*byte))
}

/// One side of an entry, read range by range until its end or `cap`.
pub async fn read(socket: &mut Socket, side: &str, cap: u64) -> Result<Side> {
    let mut data = Vec::new();
    let mut size = None;
    loop {
        let offset = data.len() as u64;
        let length = CHUNK.min(cap.saturating_sub(offset));
        if length == 0 || size.is_some_and(|size| offset >= size) {
            break;
        }
        let ask = serde_json::json!({"side": side, "offset": offset, "length": length});
        socket
            .send(Message::text(ask.to_string()))
            .await
            .map_err(|err| CliError::Transport(err.to_string()))?;
        let frame = loop {
            match socket.next().await {
                Some(Ok(Message::Binary(frame))) => break frame,
                Some(Ok(Message::Text(text))) => {
                    let answer: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
                    if answer.get("absent") == Some(&Value::Bool(true)) {
                        return Ok(Side::Absent);
                    }
                    let reason = answer
                        .get("error")
                        .and_then(Value::as_str)
                        .unwrap_or("the content was refused");
                    return Err(CliError::Api {
                        status: 0,
                        reason: reason.to_string(),
                    });
                }
                Some(Ok(Message::Close(_))) | None => {
                    return Err(CliError::Transport("the content socket closed".into()))
                }
                Some(Ok(_)) => {}
                Some(Err(err)) => return Err(CliError::Transport(err.to_string())),
            }
        };
        if frame.len() < HEAD || frame[0] != code(side) || number(&frame[1..9]) != offset {
            return Err(CliError::Transport(
                "the content answer does not match its ask".into(),
            ));
        }
        let whole = number(&frame[9..HEAD]);
        size = Some(whole);
        let piece = &frame[HEAD..];
        if piece.is_empty() {
            break;
        }
        let room = usize::try_from(cap - offset).unwrap_or(usize::MAX);
        data.extend_from_slice(&piece[..piece.len().min(room)]);
    }
    Ok(Side::Present {
        size: size.unwrap_or(0),
        data,
    })
}

#[cfg(test)]
mod tests;
