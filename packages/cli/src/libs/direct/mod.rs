//! The console straight from the runner: the api hands out a one-time ticket, the
//! runner's own certificate is pinned by the hash the api names, and no CA is asked.

use std::sync::Arc;
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::crypto::{verify_tls12_signature, verify_tls13_signature, CryptoProvider};
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::{DigitallySignedStruct, SignatureScheme};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tokio::net::TcpStream;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::Connector;

use crate::libs::api::{safe_segment, Api, Socket};
use crate::libs::error::{CliError, Result};

const CONNECT: Duration = Duration::from_secs(5);
const HANDSHAKE: Duration = Duration::from_secs(10);

#[derive(Debug, Deserialize)]
pub struct Granted {
    pub address: String,
    pub port: u16,
    pub fingerprint: String,
    pub ticket: String,
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

#[derive(Debug)]
struct Pinned {
    fingerprint: String,
    provider: Arc<CryptoProvider>,
}

impl ServerCertVerifier for Pinned {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        _now: UnixTime,
    ) -> std::result::Result<ServerCertVerified, rustls::Error> {
        if hex(&Sha256::digest(end_entity.as_ref())) == self.fingerprint {
            Ok(ServerCertVerified::assertion())
        } else {
            Err(rustls::Error::General(
                "the runner's certificate is not the one the api named".into(),
            ))
        }
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> std::result::Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls12_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> std::result::Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls13_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.provider
            .signature_verification_algorithms
            .supported_schemes()
    }
}

pub fn tls(fingerprint: &str) -> Result<Arc<rustls::ClientConfig>> {
    let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
    let verifier = Pinned {
        fingerprint: fingerprint.to_owned(),
        provider: Arc::clone(&provider),
    };
    let config = rustls::ClientConfig::builder_with_provider(provider)
        .with_protocol_versions(&[&rustls::version::TLS13])
        .map_err(|err| CliError::State(err.to_string()))?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(verifier))
        .with_no_client_auth();
    Ok(Arc::new(config))
}

fn checked(granted: &Granted) -> Result<()> {
    let address_ok = !granted.address.is_empty()
        && granted.address.len() <= 253
        && granted
            .address
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b':' | b'-'));
    let fingerprint_ok = granted.fingerprint.len() == 64
        && granted
            .fingerprint
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    if address_ok && fingerprint_ok {
        Ok(())
    } else {
        Err(CliError::State(
            "the api named no runner to attach to".into(),
        ))
    }
}

fn transport(err: impl std::fmt::Display) -> CliError {
    CliError::Transport(err.to_string())
}

/// Dials the runner, proves the ticket and waits until the runner says the attach is on.
pub async fn connect(granted: &Granted, run: &str) -> Result<Socket> {
    checked(granted)?;
    if !safe_segment(run) {
        return Err(CliError::Usage(format!("{run:?} is not an id")));
    }
    let host = if granted.address.contains(':') {
        format!("[{}]", granted.address)
    } else {
        granted.address.clone()
    };
    let url = format!("wss://{host}:{}/runs/{run}/attach", granted.port);
    let request = url.into_client_request().map_err(transport)?;
    let tcp = tokio::time::timeout(
        CONNECT,
        TcpStream::connect((granted.address.as_str(), granted.port)),
    )
    .await
    .map_err(|_| transport("the runner did not answer"))??;
    let config = WebSocketConfig::default()
        .max_message_size(Some(1 << 20))
        .max_frame_size(Some(1 << 20));
    let connector = Connector::Rustls(tls(&granted.fingerprint)?);
    let handshake = async {
        let (mut socket, _) = tokio_tungstenite::client_async_tls_with_config(
            request,
            tcp,
            Some(config),
            Some(connector),
        )
        .await
        .map_err(transport)?;
        socket
            .send(Message::text(json!({"ticket": granted.ticket}).to_string()))
            .await
            .map_err(transport)?;
        match socket.next().await {
            Some(Ok(Message::Text(text))) => {
                let answer: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
                if answer.get("attached").and_then(Value::as_bool) == Some(true) {
                    Ok(socket)
                } else {
                    Err(transport("the runner answered something else"))
                }
            }
            Some(Ok(Message::Close(Some(frame)))) => Err(CliError::Transport(format!(
                "the runner refused the attach: {}",
                frame.reason
            ))),
            _ => Err(transport("the runner closed the attach")),
        }
    };
    tokio::time::timeout(HANDSHAKE, handshake)
        .await
        .map_err(|_| transport("the runner took too long"))?
}

pub async fn grant(api: &mut Api, run: &str) -> Result<Granted> {
    api.post(&["runs", run, "attach", "direct"], &json!({}), &[])
        .await
}

#[cfg(test)]
mod tests;
