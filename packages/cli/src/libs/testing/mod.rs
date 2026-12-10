use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use tokio::net::TcpListener;
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::handshake::server::{
    Callback, ErrorResponse, Request as Upgrade, Response,
};
use tokio_tungstenite::tungstenite::Message;
use wiremock::{Match, Request};

use crate::libs::api::{now, Api, Socket};
use crate::libs::sign::signature;
use crate::libs::store::{Session, Store};

pub const KEY: &str = "5ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7";
pub const CREDENTIAL: &str =
    "k1.usr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.0.99.1.ffffffffffffffffffffffffffffffff";

pub fn session(api: &str, expires_in: i64) -> Session {
    Session {
        api: api.to_string(),
        user: "alpha".into(),
        credential: CREDENTIAL.into(),
        key: KEY.into(),
        expires_at: now() + expires_in,
    }
}

/// An api client logged in to `api`, its session kept in a directory of its own.
pub fn api_at(api: &str, expires_in: i64) -> (tempfile::TempDir, Api) {
    let dir = tempfile::tempdir().expect("tempdir");
    let store = Store::at(dir.path());
    store.save(&session(api, expires_in)).expect("save");
    let mut api = Api::open(store).expect("open");
    api.poll = Duration::from_millis(5);
    (dir, api)
}

pub fn valid(
    key: &str,
    method: &str,
    target: &str,
    headers: &[(String, String)],
    body: &[u8],
) -> bool {
    let get = |name: &str| {
        headers
            .iter()
            .find(|(header, _)| header.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.as_str())
    };
    match (get("x-timestamp"), get("x-nonce"), get("x-signature")) {
        (Some(timestamp), Some(nonce), Some(signed)) => {
            signature(key, method, target, timestamp, nonce, body) == signed
                && get("x-credential").is_some()
        }
        _ => false,
    }
}

/// Matches a request only when it carries a signature the api would accept under `KEY`.
pub struct SignedBy(pub &'static str);

impl Match for SignedBy {
    fn matches(&self, request: &Request) -> bool {
        let target = match request.url.query() {
            Some(query) => format!("{}?{query}", request.url.path()),
            None => request.url.path().to_string(),
        };
        let headers: Vec<(String, String)> = request
            .headers
            .iter()
            .map(|(name, value)| {
                (
                    name.to_string(),
                    value.to_str().unwrap_or_default().to_string(),
                )
            })
            .collect();
        valid(
            self.0,
            request.method.as_str(),
            &target,
            &headers,
            &request.body,
        )
    }
}

pub struct Accepted {
    pub target: String,
    pub headers: Vec<(String, String)>,
    pub socket: tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>,
}

type Seen = (String, Vec<(String, String)>);

struct Recorder(std::sync::mpsc::Sender<Seen>);

impl Callback for Recorder {
    fn on_request(self, request: &Upgrade, response: Response) -> Result<Response, ErrorResponse> {
        let headers = request
            .headers()
            .iter()
            .map(|(name, value)| {
                (
                    name.to_string(),
                    value.to_str().unwrap_or_default().to_string(),
                )
            })
            .collect();
        let _ = self.0.send((request.uri().to_string(), headers));
        Ok(response)
    }
}

/// A websocket server on loopback that hands over each connection it accepts.
pub async fn socket_server() -> (String, mpsc::Receiver<Accepted>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let address = listener.local_addr().expect("address");
    let (sender, accepted) = mpsc::channel(4);
    tokio::spawn(async move {
        while let Ok((stream, _)) = listener.accept().await {
            let (seen_sender, seen) = std::sync::mpsc::channel();
            let callback = Recorder(seen_sender);
            let Ok(socket) = tokio_tungstenite::accept_hdr_async(stream, callback).await else {
                continue;
            };
            let (target, headers) = seen.recv().expect("handshake seen");
            if sender
                .send(Accepted {
                    target,
                    headers,
                    socket,
                })
                .await
                .is_err()
            {
                break;
            }
        }
    });
    (format!("http://{address}"), accepted)
}

pub async fn connect(base: &str) -> Socket {
    let url = base.replacen("http", "ws", 1);
    tokio_tungstenite::connect_async(url)
        .await
        .expect("connect")
        .0
}

pub async fn next_text(
    socket: &mut tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>,
) -> serde_json::Value {
    loop {
        match socket.next().await {
            Some(Ok(Message::Text(text))) => return serde_json::from_str(&text).expect("json"),
            Some(Ok(Message::Close(_))) | None => panic!("closed before a text frame"),
            Some(Ok(_)) => {}
            Some(Err(err)) => panic!("socket: {err}"),
        }
    }
}

pub async fn send(
    socket: &mut tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>,
    message: Message,
) {
    socket.send(message).await.expect("send");
}
