use serde_json::{json, Value};
use tokio_tungstenite::tungstenite::Message;

use super::*;
use crate::libs::testing::{connect, next_text, send, socket_server};

fn answer(side: u8, offset: u64, size: u64, data: &[u8]) -> Message {
    let mut frame = vec![side];
    frame.extend_from_slice(&offset.to_be_bytes());
    frame.extend_from_slice(&size.to_be_bytes());
    frame.extend_from_slice(data);
    Message::binary(frame)
}

fn asked(ask: &Value) -> (String, u64, u64) {
    (
        ask["side"].as_str().expect("side").to_string(),
        ask["offset"].as_u64().expect("offset"),
        ask["length"].as_u64().expect("length"),
    )
}

#[tokio::test]
async fn a_side_is_read_range_by_range_and_a_missing_one_is_absent() {
    let (base, mut accepted) = socket_server().await;
    let host: Vec<u8> = (0..300_000u32).map(|n| (n % 251) as u8).collect();
    let served = host.clone();
    let server = tokio::spawn(async move {
        let mut socket = accepted.recv().await.expect("accepted").socket;
        let mut asks = Vec::new();
        for _ in 0..2 {
            let (side, offset, length) = asked(&next_text(&mut socket).await);
            let start = usize::try_from(offset).expect("offset");
            let end = (start + usize::try_from(length).expect("length")).min(served.len());
            send(
                &mut socket,
                answer(0, offset, served.len() as u64, &served[start..end]),
            )
            .await;
            asks.push((side, offset, length));
        }
        let (side, ..) = asked(&next_text(&mut socket).await);
        send(
            &mut socket,
            Message::text(json!({"side": side, "offset": 0, "absent": true}).to_string()),
        )
        .await;
        asks
    });
    let mut client = connect(&base).await;

    let read_host = read(&mut client, "host", SHOWN).await.expect("host");
    let read_agent = read(&mut client, "agent", SHOWN).await.expect("agent");

    assert_eq!(
        read_host,
        Side::Present {
            data: host,
            size: 300_000
        }
    );
    assert_eq!(read_agent, Side::Absent);
    let asks = server.await.expect("server");
    assert_eq!(
        asks,
        [
            ("host".to_string(), 0, CHUNK),
            ("host".to_string(), CHUNK, CHUNK)
        ]
    );
}

#[tokio::test]
async fn reading_stops_at_the_cap_and_says_the_side_was_cut() {
    let (base, mut accepted) = socket_server().await;
    let server = tokio::spawn(async move {
        let mut socket = accepted.recv().await.expect("accepted").socket;
        let (_, offset, length) = asked(&next_text(&mut socket).await);
        let length = usize::try_from(length).expect("length");
        send(&mut socket, answer(1, offset, 5000, &vec![b'a'; length])).await;
        length
    });
    let mut client = connect(&base).await;

    let side = read(&mut client, "agent", 1000).await.expect("agent");

    assert!(side.truncated());
    assert_eq!(side.bytes().map(<[u8]>::len), Some(1000));
    assert_eq!(server.await.expect("server"), 1000);
}

#[tokio::test]
async fn a_refused_range_is_an_error_with_the_api_s_text() {
    let (base, mut accepted) = socket_server().await;
    tokio::spawn(async move {
        let mut socket = accepted.recv().await.expect("accepted").socket;
        next_text(&mut socket).await;
        let refused = json!({"side": "host", "offset": 0, "error": "the runner could not answer (error none)"});
        send(&mut socket, Message::text(refused.to_string())).await;
    });
    let mut client = connect(&base).await;

    let outcome = read(&mut client, "host", SHOWN).await;

    assert_eq!(
        outcome.expect_err("refused").to_string(),
        "the api answered 0: the runner could not answer (error none)"
    );
}
