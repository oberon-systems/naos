use std::time::Duration;

use futures_util::StreamExt;
use serde_json::{json, Value};
use tokio::sync::{mpsc, oneshot};
use tokio_tungstenite::tungstenite::Message;

use super::*;
use crate::libs::testing::{connect, next_text, send, socket_server};

type Served = tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>;

const LONG: Duration = Duration::from_secs(3600);

async fn next_binary(socket: &mut Served) -> Vec<u8> {
    loop {
        match socket.next().await {
            Some(Ok(Message::Binary(data))) => return data.to_vec(),
            Some(Ok(Message::Ping(_) | Message::Pong(_))) => {}
            other => panic!("expected keys, got {other:?}"),
        }
    }
}

fn frame(cols: u16, rows: u16, take: bool) -> Value {
    json!({"cols": cols, "rows": rows, "view": "terminal", "take": take})
}

#[tokio::test]
async fn keys_reach_the_guest_output_reaches_the_screen_and_ctrl_bracket_detaches() {
    let (base, mut accepted) = socket_server().await;
    let (first_sent, first) = oneshot::channel();
    let (lost_sent, lost) = oneshot::channel();
    let (typed_sent, typed) = oneshot::channel();
    let (sized_sent, sized) = oneshot::channel();
    let server = tokio::spawn(async move {
        let mut socket = accepted.recv().await.expect("accepted").socket;
        assert_eq!(next_text(&mut socket).await, frame(100, 30, true));
        send(&mut socket, Message::binary(b"$ ".to_vec())).await;
        send(
            &mut socket,
            Message::text(json!({"driving": true, "cols": 100, "rows": 30}).to_string()),
        )
        .await;
        first_sent.send(()).expect("signal");
        assert_eq!(next_binary(&mut socket).await, b"ls\r");
        send(
            &mut socket,
            Message::text(json!({"driving": false, "cols": 90, "rows": 20}).to_string()),
        )
        .await;
        lost_sent.send(()).expect("signal");
        assert_eq!(next_text(&mut socket).await, frame(100, 30, true));
        assert_eq!(next_binary(&mut socket).await, b"pwd");
        typed_sent.send(()).expect("signal");
        assert_eq!(next_text(&mut socket).await, frame(120, 40, false));
        sized_sent.send(()).expect("signal");
        assert_eq!(next_binary(&mut socket).await, b"q");
        loop {
            match socket.next().await {
                Some(Ok(Message::Close(_))) | None => break,
                Some(Ok(Message::Binary(data))) => panic!("sent after the detach: {data:?}"),
                _ => {}
            }
        }
    });
    let client = connect(&base).await;
    let (key_sender, keys) = mpsc::channel(8);
    let (size_sender, sizes) = mpsc::channel(8);
    let typist = tokio::spawn(async move {
        first.await.expect("first");
        key_sender.send(b"ls\r".to_vec()).await.expect("keys");
        lost.await.expect("lost");
        tokio::time::sleep(Duration::from_millis(100)).await;
        key_sender.send(b"pwd".to_vec()).await.expect("keys");
        typed.await.expect("typed");
        size_sender.send((120, 40)).await.expect("size");
        sized.await.expect("sized");
        key_sender
            .send(b"q\x1dpoweroff\r".to_vec())
            .await
            .expect("keys");
        (key_sender, size_sender)
    });
    let mut screen = Vec::new();

    let ended = session(client, keys, sizes, (100, 30), &mut screen, LONG)
        .await
        .expect("session");

    assert_eq!(ended, Ended::Detached);
    assert_eq!(screen, b"$ ");
    server.await.expect("server");
    drop(typist.await.expect("typist"));
}

#[tokio::test]
async fn the_claim_is_kept_and_a_closed_console_ends_the_session() {
    let (base, mut accepted) = socket_server().await;
    let server = tokio::spawn(async move {
        let mut socket = accepted.recv().await.expect("accepted").socket;
        assert_eq!(next_text(&mut socket).await, frame(80, 24, true));
        assert_eq!(next_text(&mut socket).await, frame(80, 24, false));
        socket.close(None).await.expect("close");
    });
    let client = connect(&base).await;
    let (_key_sender, keys) = mpsc::channel(1);
    let (_size_sender, sizes) = mpsc::channel(1);
    let mut screen = Vec::new();

    let ended = session(
        client,
        keys,
        sizes,
        (80, 24),
        &mut screen,
        Duration::from_millis(20),
    )
    .await
    .expect("session");

    assert_eq!(ended, Ended::Closed);
    server.await.expect("server");
}

#[test]
fn the_size_frame_names_the_terminal_view() {
    let Message::Text(text) = size_frame((132, 43), true) else {
        panic!("not text");
    };

    assert_eq!(
        serde_json::from_str::<Value>(&text).expect("json"),
        frame(132, 43, true)
    );
}
