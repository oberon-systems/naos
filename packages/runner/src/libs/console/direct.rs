//! naos-cli's direct attach: a TLS listener that serves a run's console past the API,
//! which still redeems every ticket, holds the claim and records the audit.

use std::collections::HashMap;
use std::fs::{self, DirBuilder, OpenOptions};
use std::io::Write;
use std::net::{IpAddr, SocketAddr};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use futures_util::{SinkExt, StreamExt};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use serde::Deserialize;
use serde_json::json;
use sha2::{Digest, Sha256};
use tokio::io::{AsyncRead, AsyncWrite};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, oneshot, watch};
use tokio::task::{JoinHandle, JoinSet};
use tokio_rustls::TlsAcceptor;
use tokio_tungstenite::tungstenite::handshake::server::{ErrorResponse, Request, Response};
use tokio_tungstenite::tungstenite::http::StatusCode;
use tokio_tungstenite::tungstenite::protocol::frame::coding::CloseCode;
use tokio_tungstenite::tungstenite::protocol::{CloseFrame, WebSocketConfig};
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::WebSocketStream;

use crate::libs::api::safe_segment;
use crate::libs::console::ship::read_at;
use crate::libs::error::AgentError;
use crate::libs::ids;

/// TLS, the websocket upgrade and the ticket all arrive within this, or the socket goes.
pub const HANDSHAKE: Duration = Duration::from_secs(5);
/// How long the API gets to redeem a ticket.
const REDEEM: Duration = Duration::from_secs(10);
const POLL: Duration = Duration::from_millis(10);
const CHUNK: usize = 64 * 1024;
const MAX_KEYS: usize = 64 * 1024;
const MAX_TEXT: usize = 1024;
const MAX_TICKET: usize = 128;
const MAX_CONNECTIONS: usize = 64;
/// Connections one address may open per window; a ticket brute force runs out of them first.
const PER_ADDRESS: u32 = 20;
const WINDOW: Duration = Duration::from_secs(10);
const RETRY: Duration = Duration::from_secs(5);
pub const MAX_DIRECT: usize = 4;
pub const DIR: &str = "direct-console";

fn runtime(err: impl std::fmt::Display) -> AgentError {
    AgentError::Runtime(format!("direct console: {err}"))
}

/// What a direct attach asks of its run's console session.
#[derive(Debug)]
pub enum Event {
    Attach {
        sid: String,
        ticket: String,
        client: mpsc::Sender<Message>,
        reply: oneshot::Sender<Result<String, String>>,
    },
    Size {
        sid: String,
        cols: u16,
        rows: u16,
        take: bool,
    },
    Keys {
        sid: String,
        keys: Vec<u8>,
    },
    End {
        sid: String,
    },
}

#[derive(Clone)]
pub struct Handle {
    pub events: mpsc::Sender<Event>,
    pub log: PathBuf,
}

/// What the heartbeat, the console sessions and the listener share.
pub struct Shared {
    port: watch::Sender<Option<u16>>,
    fingerprint: Mutex<Option<String>>,
    runs: Mutex<HashMap<String, Handle>>,
}

impl Default for Shared {
    fn default() -> Self {
        Self {
            port: watch::Sender::new(None),
            fingerprint: Mutex::new(None),
            runs: Mutex::new(HashMap::new()),
        }
    }
}

/// Takes a run's handle out of the registry when its console session ends.
pub struct Registered {
    shared: Arc<Shared>,
    run_id: String,
    events: mpsc::Sender<Event>,
}

impl Drop for Registered {
    fn drop(&mut self) {
        if let Ok(mut runs) = self.shared.runs.lock() {
            if runs
                .get(&self.run_id)
                .is_some_and(|held| held.events.same_channel(&self.events))
            {
                runs.remove(&self.run_id);
            }
        }
    }
}

impl Shared {
    /// The port the API wants the runner to listen on, `None` while direct attach is off.
    pub fn set_port(&self, port: Option<u16>) {
        self.port.send_if_modified(|held| {
            let changed = *held != port;
            *held = port;
            changed
        });
    }

    pub fn fingerprint(&self) -> Option<String> {
        self.fingerprint.lock().ok().and_then(|held| held.clone())
    }

    pub fn register(self: &Arc<Self>, run_id: &str, handle: Handle) -> Registered {
        let events = handle.events.clone();
        if let Ok(mut runs) = self.runs.lock() {
            runs.insert(run_id.to_owned(), handle);
        }
        Registered {
            shared: Arc::clone(self),
            run_id: run_id.to_owned(),
            events,
        }
    }

    fn handle(&self, run_id: &str) -> Option<Handle> {
        self.runs.lock().ok()?.get(run_id).cloned()
    }
}

/// The runner's own certificate, made on the first listen and kept: naos-cli pins its hash.
pub fn certificate(
    dir: &Path,
) -> Result<(CertificateDer<'static>, PrivateKeyDer<'static>), AgentError> {
    let cert_path = dir.join("cert.der");
    let key_path = dir.join("key.der");
    if cert_path.exists() && key_path.exists() {
        let cert = fs::read(&cert_path)?;
        let key = fs::read(&key_path)?;
        return Ok((
            CertificateDer::from(cert),
            PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key)),
        ));
    }
    DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
    let made =
        rcgen::generate_simple_self_signed(vec!["naos-runner".to_owned()]).map_err(runtime)?;
    let key = made.signing_key.serialize_der();
    let cert = made.cert.der().to_vec();
    for (path, bytes, mode) in [(&key_path, &key, 0o600), (&cert_path, &cert, 0o644)] {
        let mut file = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(mode)
            .open(path)?;
        file.write_all(bytes)?;
        file.sync_all()?;
    }
    Ok((
        CertificateDer::from(cert),
        PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key)),
    ))
}

pub fn fingerprint_of(cert: &CertificateDer<'_>) -> String {
    ids::hex(&Sha256::digest(cert.as_ref()))
}

fn acceptor(dir: &Path, shared: &Shared) -> Result<TlsAcceptor, AgentError> {
    let (cert, key) = certificate(dir)?;
    let fingerprint = fingerprint_of(&cert);
    let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
    let config = rustls::ServerConfig::builder_with_provider(provider)
        .with_protocol_versions(&[&rustls::version::TLS13])
        .map_err(runtime)?
        .with_no_client_auth()
        .with_single_cert(vec![cert], key)
        .map_err(runtime)?;
    if let Ok(mut held) = shared.fingerprint.lock() {
        *held = Some(fingerprint);
    }
    Ok(TlsAcceptor::from(Arc::new(config)))
}

/// Listens while the API says so, on the port it names, and stops every attach when it says no.
pub async fn serve(shared: Arc<Shared>, dir: PathBuf) {
    let mut wanted = shared.port.subscribe();
    let mut listening: Option<(u16, JoinHandle<()>)> = None;
    loop {
        let port = *wanted.borrow_and_update();
        if listening.as_ref().map(|(held, _)| *held) != port {
            if let Some((_, task)) = listening.take() {
                task.abort();
                tracing::info!("direct console stopped");
            }
            if let Some(port) = port {
                match start(&shared, &dir, port).await {
                    Ok(task) => {
                        tracing::info!(port, "direct console listening");
                        listening = Some((port, task));
                    }
                    Err(err) => tracing::warn!(error = %err, port, "direct console cannot listen"),
                }
            }
        }
        let retry = port.is_some() && listening.is_none();
        tokio::select! {
            changed = wanted.changed() => if changed.is_err() { return },
            () = tokio::time::sleep(RETRY), if retry => {}
        }
    }
}

async fn start(shared: &Arc<Shared>, dir: &Path, port: u16) -> Result<JoinHandle<()>, AgentError> {
    let tls = acceptor(dir, shared)?;
    let listener = TcpListener::bind(SocketAddr::from(([0, 0, 0, 0], port))).await?;
    Ok(tokio::spawn(accept(listener, tls, Arc::clone(shared))))
}

/// Admits an address for one more connection in its window.
fn admitted(recent: &mut HashMap<IpAddr, (Instant, u32)>, address: IpAddr, now: Instant) -> bool {
    if recent.len() > 4096 {
        recent.retain(|_, (since, _)| now.duration_since(*since) < WINDOW);
    }
    let entry = recent.entry(address).or_insert((now, 0));
    if now.duration_since(entry.0) >= WINDOW {
        *entry = (now, 0);
    }
    entry.1 += 1;
    entry.1 <= PER_ADDRESS
}

pub async fn accept(listener: TcpListener, tls: TlsAcceptor, shared: Arc<Shared>) {
    // Dropped with this task, so turning direct attach off ends every connection.
    let mut connections = JoinSet::new();
    let mut recent = HashMap::new();
    loop {
        let (stream, peer) = match listener.accept().await {
            Ok(accepted) => accepted,
            Err(err) => {
                tracing::warn!(error = %err, "direct console accept failed");
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            }
        };
        while connections.try_join_next().is_some() {}
        if connections.len() >= MAX_CONNECTIONS || !admitted(&mut recent, peer.ip(), Instant::now())
        {
            tracing::debug!(%peer, "direct console connection refused");
            continue;
        }
        let tls = tls.clone();
        let shared = Arc::clone(&shared);
        connections.spawn(async move {
            if let Err(err) = connection(stream, tls, shared).await {
                tracing::info!(%peer, error = %err, "direct console attach ended");
            }
        });
    }
}

fn socket_config() -> WebSocketConfig {
    WebSocketConfig::default()
        .max_message_size(Some(MAX_KEYS + 1024))
        .max_frame_size(Some(MAX_KEYS + 1024))
}

/// `/runs/{run_id}/attach`, the same path the API serves the attach at.
fn run_of(path: &str) -> Option<String> {
    let run_id = path.strip_prefix("/runs/")?.strip_suffix("/attach")?;
    safe_segment(run_id).then(|| run_id.to_owned())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Ticket {
    ticket: String,
}

#[derive(Deserialize)]
struct Size {
    cols: u16,
    rows: u16,
    #[serde(default)]
    take: bool,
}

async fn close<S: AsyncRead + AsyncWrite + Unpin>(socket: &mut WebSocketStream<S>, reason: &str) {
    let frame = CloseFrame {
        code: CloseCode::Policy,
        reason: reason.to_owned().into(),
    };
    let _ = socket.close(Some(frame)).await;
}

/// Ends the attach with its session however the connection goes, aborts included.
struct Attached {
    events: mpsc::Sender<Event>,
    sid: String,
}

impl Drop for Attached {
    fn drop(&mut self) {
        let _ = self.events.try_send(Event::End {
            sid: std::mem::take(&mut self.sid),
        });
    }
}

// tungstenite's upgrade callback fixes the error type to a whole response.
#[allow(clippy::result_large_err)]
async fn opened<S: AsyncRead + AsyncWrite + Unpin>(
    stream: S,
) -> Result<(WebSocketStream<S>, String, String), AgentError> {
    let mut run = None;
    let callback = |request: &Request, response: Response| match run_of(request.uri().path()) {
        Some(run_id) => {
            run = Some(run_id);
            Ok(response)
        }
        None => {
            let mut refused = ErrorResponse::new(None);
            *refused.status_mut() = StatusCode::NOT_FOUND;
            Err(refused)
        }
    };
    let mut socket =
        tokio_tungstenite::accept_hdr_async_with_config(stream, callback, Some(socket_config()))
            .await
            .map_err(runtime)?;
    let run_id = run.ok_or_else(|| runtime("no run in the path"))?;
    let ticket = match socket.next().await {
        Some(Ok(Message::Text(text))) if text.len() <= MAX_TEXT => {
            serde_json::from_str::<Ticket>(text.as_str())
                .ok()
                .map(|asked| asked.ticket)
        }
        _ => None,
    };
    match ticket {
        Some(ticket)
            if !ticket.is_empty()
                && ticket.len() <= MAX_TICKET
                && ticket
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_') =>
        {
            Ok((socket, run_id, ticket))
        }
        _ => {
            close(&mut socket, "the first frame is the ticket").await;
            Err(runtime("no ticket"))
        }
    }
}

pub async fn connection(
    stream: TcpStream,
    tls: TlsAcceptor,
    shared: Arc<Shared>,
) -> Result<(), AgentError> {
    let handshake = async {
        let stream = tls.accept(stream).await?;
        opened(stream).await
    };
    let (mut socket, run_id, ticket) = tokio::time::timeout(HANDSHAKE, handshake)
        .await
        .map_err(|_| runtime("the handshake took too long"))??;
    attach(&mut socket, &shared, &run_id, ticket).await
}

pub async fn attach<S: AsyncRead + AsyncWrite + Unpin>(
    socket: &mut WebSocketStream<S>,
    shared: &Shared,
    run_id: &str,
    ticket: String,
) -> Result<(), AgentError> {
    let Some(handle) = shared.handle(run_id) else {
        close(socket, "this runner holds no live console for the run").await;
        return Err(runtime("no live console for the run"));
    };
    let sid = format!("dc_{}", ids::random_hex(16)?);
    let (client, mut to_client) = mpsc::channel(64);
    let (reply, replied) = oneshot::channel();
    let asked = Event::Attach {
        sid: sid.clone(),
        ticket,
        client,
        reply,
    };
    if handle.events.send(asked).await.is_err() {
        close(socket, "the console session ended").await;
        return Err(runtime("the console session ended"));
    }
    let _attached = Attached {
        events: handle.events.clone(),
        sid: sid.clone(),
    };
    let user = match tokio::time::timeout(REDEEM, replied).await {
        Ok(Ok(Ok(user))) => user,
        Ok(Ok(Err(reason))) => {
            close(socket, &reason).await;
            return Err(runtime(reason));
        }
        _ => {
            close(socket, "the api did not answer").await;
            return Err(runtime("the api did not answer the ticket"));
        }
    };
    tracing::info!(run_id, user, "direct console attached");
    socket
        .send(Message::text(json!({"attached": true}).to_string()))
        .await
        .map_err(runtime)?;
    // From the live end: the guest repaints once the client takes the size.
    let mut offset = fs::metadata(&handle.log).map_or(0, |meta| meta.len());
    let mut buffer = vec![0u8; CHUNK];
    let mut ticker = tokio::time::interval(POLL);
    loop {
        tokio::select! {
            message = socket.next() => match message {
                Some(Ok(Message::Binary(keys))) => {
                    if keys.len() > MAX_KEYS {
                        close(socket, "keys frame too large").await;
                        return Ok(());
                    }
                    let event = Event::Keys { sid: sid.clone(), keys: keys.to_vec() };
                    if handle.events.send(event).await.is_err() {
                        break;
                    }
                }
                Some(Ok(Message::Text(text))) => {
                    if text.len() > MAX_TEXT {
                        continue;
                    }
                    if let Ok(size) = serde_json::from_str::<Size>(text.as_str()) {
                        let event = Event::Size { sid: sid.clone(), cols: size.cols, rows: size.rows, take: size.take };
                        if handle.events.send(event).await.is_err() {
                            break;
                        }
                    }
                }
                Some(Ok(Message::Close(_)) | Err(_)) | None => return Ok(()),
                Some(Ok(_)) => {}
            },
            told = to_client.recv() => match told {
                Some(Message::Close(frame)) => {
                    let _ = socket.close(frame).await;
                    return Ok(());
                }
                Some(message) => socket.send(message).await.map_err(runtime)?,
                None => break,
            },
            _ = ticker.tick() => {
                let read = read_at(&handle.log, offset, &mut buffer)?;
                if read > 0 {
                    socket.send(Message::binary(buffer[..read].to_vec())).await.map_err(runtime)?;
                    offset += read as u64;
                }
            }
        }
    }
    close(socket, "the console session ended").await;
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::PermissionsExt;

    use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
    use rustls::crypto::{verify_tls12_signature, verify_tls13_signature, CryptoProvider};
    use rustls::pki_types::{ServerName, UnixTime};
    use rustls::{DigitallySignedStruct, SignatureScheme};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio_tungstenite::tungstenite::client::IntoClientRequest;
    use tokio_tungstenite::{Connector, MaybeTlsStream};

    use super::*;

    type Client = WebSocketStream<MaybeTlsStream<TcpStream>>;
    const WAIT: Duration = Duration::from_secs(5);

    #[derive(Debug)]
    struct Pinned(String, Arc<CryptoProvider>);

    impl ServerCertVerifier for Pinned {
        fn verify_server_cert(
            &self,
            end_entity: &CertificateDer<'_>,
            _: &[CertificateDer<'_>],
            _: &ServerName<'_>,
            _: &[u8],
            _: UnixTime,
        ) -> Result<ServerCertVerified, rustls::Error> {
            if fingerprint_of(end_entity) == self.0 {
                Ok(ServerCertVerified::assertion())
            } else {
                Err(rustls::Error::General("another certificate".into()))
            }
        }

        fn verify_tls12_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, rustls::Error> {
            verify_tls12_signature(
                message,
                cert,
                dss,
                &self.1.signature_verification_algorithms,
            )
        }

        fn verify_tls13_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, rustls::Error> {
            verify_tls13_signature(
                message,
                cert,
                dss,
                &self.1.signature_verification_algorithms,
            )
        }

        fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
            self.1.signature_verification_algorithms.supported_schemes()
        }
    }

    fn pinned(fingerprint: &str, version: &'static rustls::SupportedProtocolVersion) -> Connector {
        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        let verifier = Pinned(fingerprint.to_owned(), Arc::clone(&provider));
        let config = rustls::ClientConfig::builder_with_provider(provider)
            .with_protocol_versions(&[version])
            .unwrap()
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(verifier))
            .with_no_client_auth();
        Connector::Rustls(Arc::new(config))
    }

    struct Listening {
        address: SocketAddr,
        shared: Arc<Shared>,
        fingerprint: String,
        _dir: tempfile::TempDir,
    }

    async fn listening() -> Listening {
        let dir = tempfile::tempdir().unwrap();
        let shared = Arc::new(Shared::default());
        let tls = acceptor(&dir.path().join(DIR), &shared).unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        tokio::spawn(accept(listener, tls, Arc::clone(&shared)));
        let fingerprint = shared.fingerprint().unwrap();
        Listening {
            address,
            shared,
            fingerprint,
            _dir: dir,
        }
    }

    async fn dial(
        at: &Listening,
        path: &str,
        version: &'static rustls::SupportedProtocolVersion,
    ) -> Result<Client, tokio_tungstenite::tungstenite::Error> {
        let tcp = TcpStream::connect(at.address).await?;
        let request =
            format!("wss://127.0.0.1:{}{path}", at.address.port()).into_client_request()?;
        let connector = pinned(&at.fingerprint, version);
        tokio_tungstenite::client_async_tls_with_config(request, tcp, None, Some(connector))
            .await
            .map(|(socket, _)| socket)
    }

    struct Session {
        events: mpsc::Receiver<Event>,
        log: PathBuf,
        _registered: Registered,
        _dir: tempfile::TempDir,
    }

    fn session(shared: &Arc<Shared>, run_id: &str) -> Session {
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("console.log");
        fs::write(&log, b"before\n").unwrap();
        let (events, received) = mpsc::channel(16);
        let registered = shared.register(
            run_id,
            Handle {
                events,
                log: log.clone(),
            },
        );
        Session {
            events: received,
            log,
            _registered: registered,
            _dir: dir,
        }
    }

    async fn next_event(session: &mut Session) -> Event {
        tokio::time::timeout(WAIT, session.events.recv())
            .await
            .expect("no event in time")
            .expect("the events ended")
    }

    async fn next_message(client: &mut Client) -> Message {
        tokio::time::timeout(WAIT, client.next())
            .await
            .expect("no message in time")
            .expect("the socket ended")
            .expect("the socket failed")
    }

    async fn closed_with(client: &mut Client) -> String {
        loop {
            match next_message(client).await {
                Message::Close(Some(frame)) => return frame.reason.to_string(),
                Message::Close(None) => return String::new(),
                _ => {}
            }
        }
    }

    async fn attached(
        at: &Listening,
        session: &mut Session,
    ) -> (Client, String, mpsc::Sender<Message>) {
        let mut client = dial(at, "/runs/run_alpha/attach", &rustls::version::TLS13)
            .await
            .unwrap();
        client
            .send(Message::text(r#"{"ticket": "t-1_A"}"#))
            .await
            .unwrap();
        let Event::Attach {
            sid,
            ticket,
            client: to_client,
            reply,
        } = next_event(session).await
        else {
            panic!("the first event is not the attach")
        };
        assert_eq!(ticket, "t-1_A");
        reply.send(Ok("admin".to_owned())).unwrap();
        (client, sid, to_client)
    }

    #[tokio::test]
    async fn an_attach_relays_the_live_log_the_keys_and_the_size_then_ends() {
        let at = listening().await;
        let mut session = session(&at.shared, "run_alpha");

        let (mut client, sid, to_client) = attached(&at, &mut session).await;

        assert!(sid.starts_with("dc_") && sid.len() == 35);
        assert_eq!(
            next_message(&mut client).await,
            Message::text(r#"{"attached":true}"#)
        );
        OpenOptions::new()
            .append(true)
            .open(&session.log)
            .unwrap()
            .write_all(b"after\n")
            .unwrap();
        assert_eq!(
            next_message(&mut client).await,
            Message::binary(b"after\n".to_vec())
        );
        client
            .send(Message::binary(b"ls\r".to_vec()))
            .await
            .unwrap();
        assert!(
            matches!(next_event(&mut session).await, Event::Keys { keys, .. } if keys == b"ls\r")
        );
        client
            .send(Message::text(r#"{"cols": 80, "rows": 24, "take": true}"#))
            .await
            .unwrap();
        assert!(matches!(
            next_event(&mut session).await,
            Event::Size {
                cols: 80,
                rows: 24,
                take: true,
                ..
            }
        ));
        to_client.send(Message::text("driving")).await.unwrap();
        assert_eq!(next_message(&mut client).await, Message::text("driving"));
        client.close(None).await.unwrap();
        assert!(
            matches!(next_event(&mut session).await, Event::End { sid: ended } if ended == sid)
        );
    }

    #[tokio::test]
    async fn a_refused_ticket_closes_with_the_reason_of_the_api() {
        let at = listening().await;
        let mut session = session(&at.shared, "run_alpha");
        let mut client = dial(&at, "/runs/run_alpha/attach", &rustls::version::TLS13)
            .await
            .unwrap();
        client
            .send(Message::text(r#"{"ticket": "t"}"#))
            .await
            .unwrap();

        let Event::Attach { reply, .. } = next_event(&mut session).await else {
            panic!("the first event is not the attach")
        };
        reply
            .send(Err("the ticket was refused".to_owned()))
            .unwrap();

        assert_eq!(closed_with(&mut client).await, "the ticket was refused");
    }

    #[tokio::test]
    async fn a_first_frame_that_is_not_a_ticket_reaches_no_session() {
        let at = listening().await;
        let mut session = session(&at.shared, "run_alpha");

        for frame in [
            Message::binary(b"ls\r".to_vec()),
            Message::text(r#"{"cols": 80, "rows": 24}"#),
            Message::text(r#"{"ticket": "a b"}"#),
            Message::text(r#"{"ticket": "t", "user": "admin"}"#),
            Message::text(format!(r#"{{"ticket": "{}"}}"#, "t".repeat(MAX_TICKET + 1))),
        ] {
            let mut client = dial(&at, "/runs/run_alpha/attach", &rustls::version::TLS13)
                .await
                .unwrap();
            client.send(frame).await.unwrap();
            assert_eq!(
                closed_with(&mut client).await,
                "the first frame is the ticket"
            );
        }

        assert!(session.events.try_recv().is_err());
    }

    #[tokio::test]
    async fn only_the_attach_path_of_a_run_upgrades() {
        let at = listening().await;

        for path in [
            "/",
            "/runs/run_alpha",
            "/runs/../attach",
            "/runs/a/b/attach",
            "/runs//attach",
        ] {
            assert!(
                dial(&at, path, &rustls::version::TLS13).await.is_err(),
                "{path}"
            );
        }
    }

    #[tokio::test]
    async fn a_run_without_a_live_console_here_is_refused() {
        let at = listening().await;
        let mut client = dial(&at, "/runs/run_beta/attach", &rustls::version::TLS13)
            .await
            .unwrap();
        client
            .send(Message::text(r#"{"ticket": "t"}"#))
            .await
            .unwrap();

        assert_eq!(
            closed_with(&mut client).await,
            "this runner holds no live console for the run"
        );
    }

    #[tokio::test]
    async fn an_oversized_keys_frame_ends_the_attach() {
        let at = listening().await;
        let mut session = session(&at.shared, "run_alpha");
        let (mut client, _, _to_client) = attached(&at, &mut session).await;
        next_message(&mut client).await;

        client
            .send(Message::binary(vec![b'x'; MAX_KEYS + 1]))
            .await
            .unwrap();

        assert_eq!(closed_with(&mut client).await, "keys frame too large");
        assert!(matches!(next_event(&mut session).await, Event::End { .. }));
    }

    #[tokio::test]
    async fn tls_older_than_1_3_and_plain_tcp_get_nowhere() {
        let at = listening().await;
        let mut session = session(&at.shared, "run_alpha");

        assert!(dial(&at, "/runs/run_alpha/attach", &rustls::version::TLS12)
            .await
            .is_err());
        let mut plain = TcpStream::connect(at.address).await.unwrap();
        plain
            .write_all(b"GET /runs/run_alpha/attach HTTP/1.1\r\nHost: alpha\r\n\r\n")
            .await
            .unwrap();
        let mut answer = Vec::new();
        let read = tokio::time::timeout(WAIT, plain.read_to_end(&mut answer)).await;

        assert!(matches!(read, Ok(Ok(_)) | Ok(Err(_))));
        assert!(!answer.starts_with(b"HTTP/1.1 101"));
        assert!(session.events.try_recv().is_err());
    }

    #[test]
    fn the_certificate_is_made_once_and_its_key_is_kept_private() {
        let dir = tempfile::tempdir().unwrap();
        let held = dir.path().join(DIR);

        let (first, _) = certificate(&held).unwrap();
        let (again, _) = certificate(&held).unwrap();

        assert_eq!(fingerprint_of(&first), fingerprint_of(&again));
        let mode = |path: &Path| fs::metadata(path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&held), 0o700);
        assert_eq!(mode(&held.join("key.der")), 0o600);
        assert_eq!(mode(&held.join("cert.der")), 0o644);
    }

    #[test]
    fn an_address_is_admitted_a_few_times_a_window() {
        let mut recent = HashMap::new();
        let now = Instant::now();
        let alpha = IpAddr::from([192, 0, 2, 1]);
        let beta = IpAddr::from([192, 0, 2, 2]);

        assert!((0..PER_ADDRESS).all(|_| admitted(&mut recent, alpha, now)));
        assert!(!admitted(&mut recent, alpha, now));
        assert!(admitted(&mut recent, beta, now));
        assert!(admitted(&mut recent, alpha, now + WINDOW));
    }

    #[test]
    fn a_registration_leaves_with_its_own_session_only() {
        let shared = Arc::new(Shared::default());
        let first = session(&shared, "run_alpha");
        let second = session(&shared, "run_alpha");

        drop(first);
        assert!(shared.handle("run_alpha").is_some());
        drop(second);
        assert!(shared.handle("run_alpha").is_none());
    }

    #[tokio::test]
    async fn the_listener_follows_the_port_the_api_names() {
        let dir = tempfile::tempdir().unwrap();
        let shared = Arc::new(Shared::default());
        let port = TcpListener::bind("127.0.0.1:0")
            .await
            .unwrap()
            .local_addr()
            .unwrap()
            .port();
        tokio::spawn(serve(Arc::clone(&shared), dir.path().join(DIR)));
        let reachable = || async move { TcpStream::connect(("127.0.0.1", port)).await.is_ok() };
        let settle = |want: bool| async move {
            for _ in 0..200 {
                if reachable().await == want {
                    return true;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            false
        };

        assert!(shared.fingerprint().is_none());
        shared.set_port(Some(port));
        assert!(settle(true).await);
        assert!(shared.fingerprint().is_some());
        shared.set_port(None);
        assert!(settle(false).await);
    }
}
