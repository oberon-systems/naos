use std::sync::Arc;

use futures_util::{SinkExt, StreamExt};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use serde_json::Value;
use sha2::{Digest, Sha256};
use tokio::net::TcpListener;
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::protocol::frame::coding::CloseCode;
use tokio_tungstenite::tungstenite::protocol::CloseFrame;
use tokio_tungstenite::tungstenite::Message;

use super::*;

enum Answer {
    Attached,
    Other,
    Refused(&'static str),
}

struct Runner {
    port: u16,
    fingerprint: String,
    tickets: mpsc::Receiver<Value>,
}

async fn runner(answer: Answer) -> Runner {
    let made =
        rcgen::generate_simple_self_signed(vec!["naos-runner".to_owned()]).expect("certificate");
    let cert = CertificateDer::from(made.cert.der().to_vec());
    let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(made.signing_key.serialize_der()));
    let fingerprint = hex(&Sha256::digest(cert.as_ref()));
    let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
    let config = rustls::ServerConfig::builder_with_provider(provider)
        .with_protocol_versions(&[&rustls::version::TLS13])
        .expect("versions")
        .with_no_client_auth()
        .with_single_cert(vec![cert], key)
        .expect("config");
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(config));
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let port = listener.local_addr().expect("address").port();
    let (seen, tickets) = mpsc::channel(4);
    tokio::spawn(async move {
        let (tcp, _) = listener.accept().await.expect("accept");
        let Ok(tls) = acceptor.accept(tcp).await else {
            return;
        };
        let mut socket = tokio_tungstenite::accept_async(tls).await.expect("upgrade");
        if let Some(Ok(Message::Text(text))) = socket.next().await {
            seen.send(serde_json::from_str(&text).expect("json"))
                .await
                .expect("seen");
        }
        let reply = match answer {
            Answer::Attached => Message::text(r#"{"attached": true}"#),
            Answer::Other => Message::text(r#"{"attached": "maybe"}"#),
            Answer::Refused(reason) => Message::Close(Some(CloseFrame {
                code: CloseCode::Policy,
                reason: reason.into(),
            })),
        };
        let _ = socket.send(reply).await;
        while let Some(Ok(_)) = socket.next().await {}
    });
    Runner {
        port,
        fingerprint,
        tickets,
    }
}

fn granted(runner: &Runner) -> Granted {
    Granted {
        address: "127.0.0.1".to_owned(),
        port: runner.port,
        fingerprint: runner.fingerprint.clone(),
        ticket: "t-1_A".to_owned(),
    }
}

#[tokio::test]
async fn the_ticket_reaches_the_runner_whose_certificate_the_api_named() {
    let mut runner = runner(Answer::Attached).await;

    let attached = connect(&granted(&runner), "run_alpha").await;

    assert!(attached.is_ok());
    assert_eq!(
        runner.tickets.recv().await,
        Some(serde_json::json!({"ticket": "t-1_A"}))
    );
}

#[tokio::test]
async fn another_certificate_gets_no_ticket() {
    let mut runner = runner(Answer::Attached).await;
    let mut wrong = granted(&runner);
    wrong.fingerprint = "0".repeat(64);

    let refused = connect(&wrong, "run_alpha").await;

    assert!(matches!(refused, Err(CliError::Transport(_))));
    assert!(runner.tickets.recv().await.is_none());
}

#[tokio::test]
async fn the_runner_refusal_is_shown_with_its_reason() {
    let runner = runner(Answer::Refused("the ticket was refused")).await;

    let refused = connect(&granted(&runner), "run_alpha").await;

    let Err(CliError::Transport(reason)) = refused else {
        panic!("the attach went through")
    };
    assert!(reason.contains("the ticket was refused"), "{reason}");
}

#[tokio::test]
async fn an_answer_other_than_attached_is_not_an_attach() {
    let runner = runner(Answer::Other).await;

    assert!(connect(&granted(&runner), "run_alpha").await.is_err());
}

#[tokio::test]
async fn a_grant_out_of_shape_is_not_dialed() {
    let runner = runner(Answer::Attached).await;
    let base = granted(&runner);
    let mut cases = Vec::new();
    for address in ["", "alpha/../x", "alpha beta", "a@example.com"] {
        cases.push(Granted {
            address: address.to_owned(),
            ..granted(&runner)
        });
    }
    for fingerprint in ["", "F".repeat(64).as_str(), "f".repeat(63).as_str()] {
        cases.push(Granted {
            fingerprint: fingerprint.to_owned(),
            ..granted(&runner)
        });
    }

    for case in cases {
        assert!(matches!(
            connect(&case, "run_alpha").await,
            Err(CliError::State(_))
        ));
    }
    assert!(matches!(
        connect(&base, "../admin").await,
        Err(CliError::Usage(_))
    ));
}
