//! The proxy a sandbox reaches over vsock: CONNECT to an https port, or a plain http request in
//! absolute form, each authorized by the network gate before the runner opens the connection.
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::Semaphore;
use tokio::task::{AbortHandle, JoinSet};
use tokio_vsock::{VsockAddr, VsockListener, VMADDR_CID_ANY};
use url::Url;

use crate::libs::error::AgentError;
use crate::libs::network::NetworkGate;

const MAX_HEAD: usize = 16 * 1024;
const MAX_CONNECTIONS: usize = 16;
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const CHUNK: usize = 16 * 1024;
const DROPPED_HEADERS: &[&str] = &[
    "host",
    "connection",
    "proxy-connection",
    "keep-alive",
    "proxy-authorization",
];

/// What one proxy lets through, and for how long a quiet connection is kept.
#[derive(Debug, Clone, Copy)]
pub struct Bounds {
    pub https_port: u16,
    pub http_port: u16,
    pub idle: Duration,
    pub max_bytes: u64,
}

impl Default for Bounds {
    fn default() -> Self {
        Self {
            https_port: 443,
            http_port: 80,
            idle: Duration::from_secs(60),
            max_bytes: 4 << 30,
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Target {
    Tunnel {
        host: String,
        port: u16,
    },
    Plain {
        host: String,
        port: u16,
        head: Vec<u8>,
    },
}

/// Serves the proxy of the sandbox with this CID on vsock port `cid`; a connection from any
/// other CID is dropped.
pub fn listen(cid: u32, gate: Arc<NetworkGate>, bounds: Bounds) -> Result<AbortHandle, AgentError> {
    let listener = VsockListener::bind(VsockAddr::new(VMADDR_CID_ANY, cid))
        .map_err(|err| AgentError::Runtime(format!("the sandbox proxy cannot listen: {err}")))?;
    let task = tokio::spawn(async move {
        let slots = Arc::new(Semaphore::new(MAX_CONNECTIONS));
        let mut connections = JoinSet::new();
        loop {
            tokio::select! {
                accepted = listener.accept() => match accepted {
                    Ok((stream, peer)) if peer.cid() == cid => {
                        let Ok(slot) = Arc::clone(&slots).try_acquire_owned() else {
                            continue;
                        };
                        let gate = Arc::clone(&gate);
                        connections.spawn(async move {
                            if let Err(err) = serve(&gate, stream, bounds).await {
                                tracing::debug!(error = %err, "sandbox proxy connection ended");
                            }
                            drop(slot);
                        });
                    }
                    Ok(_) => {}
                    Err(err) => {
                        tracing::warn!(error = %err, "the sandbox proxy stopped");
                        return;
                    }
                },
                Some(_) = connections.join_next(), if !connections.is_empty() => {}
            }
        }
    });
    Ok(task.abort_handle())
}

/// One proxied connection, from the request head to the end of the stream.
pub async fn serve<S>(gate: &NetworkGate, mut client: S, bounds: Bounds) -> Result<(), AgentError>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    let (head, rest) = read_head(&mut client, bounds.idle).await?;
    let target = match parse(&head, &bounds) {
        Ok(target) => target,
        Err(reason) => return refuse(&mut client, "400 Bad Request", reason).await,
    };
    let (protocol, host, port) = match &target {
        Target::Tunnel { host, port } => ("https", host, *port),
        Target::Plain { host, port, .. } => ("http", host, *port),
    };
    let addresses = match gate.tunnel(protocol, host, port).await {
        Ok(addresses) => addresses,
        Err(err) => return refuse(&mut client, "403 Forbidden", &err.to_string()).await,
    };
    let Some(mut upstream) = connect(&addresses).await else {
        return refuse(
            &mut client,
            "502 Bad Gateway",
            "the destination did not answer",
        )
        .await;
    };
    match target {
        Target::Tunnel { .. } => {
            client
                .write_all(b"HTTP/1.1 200 Connection established\r\n\r\n")
                .await?;
        }
        Target::Plain { head, .. } => upstream.write_all(&head).await?,
    }
    let passed = rest.len() as u64;
    if passed > bounds.max_bytes {
        return Err(AgentError::Runtime(
            "the proxied connection passed its byte cap".into(),
        ));
    }
    upstream.write_all(&rest).await?;
    splice(client, upstream, bounds, passed).await
}

async fn read_head<S: AsyncRead + Unpin>(
    client: &mut S,
    idle: Duration,
) -> Result<(Vec<u8>, Vec<u8>), AgentError> {
    let mut raw = Vec::new();
    let mut chunk = [0u8; 2048];
    loop {
        if let Some(end) = raw.windows(4).position(|window| window == b"\r\n\r\n") {
            let rest = raw.split_off(end + 4);
            return Ok((raw, rest));
        }
        if raw.len() > MAX_HEAD {
            return Err(AgentError::Runtime(
                "the proxy request head is too large".into(),
            ));
        }
        let read = tokio::time::timeout(idle, client.read(&mut chunk))
            .await
            .map_err(|_| AgentError::Runtime("the proxy request never came".into()))??;
        if read == 0 {
            return Err(AgentError::Runtime("the proxy request ended early".into()));
        }
        raw.extend_from_slice(&chunk[..read]);
    }
}

fn parse(head: &[u8], bounds: &Bounds) -> Result<Target, &'static str> {
    let mut headers = [httparse::EMPTY_HEADER; 64];
    let mut request = httparse::Request::new(&mut headers);
    match request.parse(head) {
        Ok(httparse::Status::Complete(_)) => {}
        _ => return Err("not an HTTP request"),
    }
    let (Some(method), Some(path)) = (request.method, request.path) else {
        return Err("not an HTTP request");
    };
    if method.eq_ignore_ascii_case("CONNECT") {
        let (host, port) = path.rsplit_once(':').ok_or("CONNECT names no port")?;
        if port.parse::<u16>() != Ok(bounds.https_port) {
            return Err("CONNECT reaches the https port only");
        }
        return Ok(Target::Tunnel {
            host: host.to_owned(),
            port: bounds.https_port,
        });
    }
    let url = Url::parse(path).map_err(|_| "a plain request names an absolute http URL")?;
    if url.scheme() != "http" || !url.username().is_empty() || url.password().is_some() {
        return Err("a plain request names an absolute http URL");
    }
    if url.port_or_known_default() != Some(bounds.http_port) {
        return Err("a plain request reaches the http port only");
    }
    let host = url.host_str().ok_or("the URL names no host")?.to_owned();
    // The server answers this request alone and closes, so nothing else rides on the authorization.
    let mut origin = url.path().to_owned();
    if let Some(query) = url.query() {
        origin.push('?');
        origin.push_str(query);
    }
    let authority = match url.port() {
        Some(port) => format!("{host}:{port}"),
        None => host.clone(),
    };
    let mut rewritten = format!("{method} {origin} HTTP/1.1\r\nHost: {authority}\r\n").into_bytes();
    for header in request.headers.iter() {
        if DROPPED_HEADERS
            .iter()
            .any(|name| header.name.eq_ignore_ascii_case(name))
        {
            continue;
        }
        rewritten.extend_from_slice(header.name.as_bytes());
        rewritten.extend_from_slice(b": ");
        rewritten.extend_from_slice(header.value);
        rewritten.extend_from_slice(b"\r\n");
    }
    rewritten.extend_from_slice(b"Connection: close\r\n\r\n");
    Ok(Target::Plain {
        host,
        port: bounds.http_port,
        head: rewritten,
    })
}

async fn refuse<S: AsyncWrite + Unpin>(
    client: &mut S,
    status: &str,
    reason: &str,
) -> Result<(), AgentError> {
    let body = format!("{reason}\n");
    let answer = format!(
        "HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n{body}",
        body.len()
    );
    client.write_all(answer.as_bytes()).await?;
    client.shutdown().await?;
    Ok(())
}

async fn connect(addresses: &[SocketAddr]) -> Option<TcpStream> {
    for address in addresses {
        if let Ok(Ok(stream)) =
            tokio::time::timeout(CONNECT_TIMEOUT, TcpStream::connect(address)).await
        {
            return Some(stream);
        }
    }
    None
}

/// Pipes both ways until both sides are done, either goes quiet for `idle` or `max_bytes` passed.
async fn splice<C, U>(
    client: C,
    upstream: U,
    bounds: Bounds,
    mut passed: u64,
) -> Result<(), AgentError>
where
    C: AsyncRead + AsyncWrite + Unpin,
    U: AsyncRead + AsyncWrite + Unpin,
{
    let (mut client_read, mut client_write) = tokio::io::split(client);
    let (mut upstream_read, mut upstream_write) = tokio::io::split(upstream);
    let (mut out, mut back) = (vec![0u8; CHUNK], vec![0u8; CHUNK]);
    let (mut sending, mut receiving) = (true, true);
    while sending || receiving {
        let read = tokio::time::timeout(bounds.idle, async {
            tokio::select! {
                read = client_read.read(&mut out), if sending => (true, read),
                read = upstream_read.read(&mut back), if receiving => (false, read),
            }
        })
        .await;
        let Ok((outgoing, read)) = read else {
            return Err(AgentError::Runtime(
                "the proxied connection went quiet".into(),
            ));
        };
        let read = read?;
        passed += read as u64;
        if passed > bounds.max_bytes {
            return Err(AgentError::Runtime(
                "the proxied connection passed its byte cap".into(),
            ));
        }
        match (outgoing, read) {
            (true, 0) => {
                sending = false;
                upstream_write.shutdown().await?;
            }
            (false, 0) => {
                receiving = false;
                client_write.shutdown().await?;
            }
            (true, n) => upstream_write.write_all(&out[..n]).await?,
            (false, n) => client_write.write_all(&back[..n]).await?,
        }
    }
    Ok(())
}
