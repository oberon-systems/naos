use std::sync::Arc;
use std::time::Duration;

use futures_util::StreamExt;
use tokio::sync::Notify;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::AUTHORIZATION;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;
use url::Url;

use crate::libs::api::safe_segment;
use crate::libs::console::live::socket_base;
use crate::libs::credentials::{CredentialStore, Credentials};
use crate::libs::error::AgentError;

/// How long a dropped socket waits before it is dialled again.
const RETRY: Duration = Duration::from_secs(5);

fn runtime(err: impl std::fmt::Display) -> AgentError {
    AgentError::Runtime(format!("wake socket: {err}"))
}

/// Keeps one socket open to the API, which says "wake" whenever what this runner should run
/// may have changed, so a new Run starts at once rather than at the next heartbeat.
pub async fn serve(api_url: Url, store: CredentialStore, wake: Arc<Notify>) {
    loop {
        match store.load() {
            Ok(Some(credentials)) => {
                let url = format!(
                    "{}/api/v1/runners/{}/wake",
                    socket_base(&api_url),
                    credentials.runner_id
                );
                match session(&url, &credentials, &wake).await {
                    Ok(()) => tracing::info!("wake socket closed"),
                    Err(err) => tracing::warn!(error = %err, "wake socket failed"),
                }
            }
            Ok(None) => {}
            Err(err) => tracing::warn!(error = %err, "wake socket has no credentials"),
        }
        tokio::time::sleep(RETRY).await;
    }
}

async fn session(url: &str, credentials: &Credentials, wake: &Notify) -> Result<(), AgentError> {
    if !safe_segment(&credentials.runner_id) {
        return Err(runtime("the runner id is not a safe path segment"));
    }
    let mut request = url.into_client_request().map_err(runtime)?;
    request.headers_mut().insert(
        AUTHORIZATION,
        format!("Bearer {}", credentials.token)
            .parse()
            .map_err(runtime)?,
    );
    let config = WebSocketConfig::default()
        .max_message_size(Some(1024))
        .max_frame_size(Some(1024));
    let (mut socket, _) =
        tokio_tungstenite::connect_async_with_config(request, Some(config), false)
            .await
            .map_err(runtime)?;
    // A wake sent while the socket was down is lost, so a fresh socket counts as one.
    wake.notify_one();
    while let Some(message) = socket.next().await {
        match message.map_err(runtime)? {
            Message::Text(_) => wake.notify_one(),
            Message::Close(_) => return Ok(()),
            _ => {}
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use futures_util::SinkExt;

    #[tokio::test]
    async fn a_wake_from_the_api_wakes_the_runner() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let url = format!("ws://{}/wake", listener.local_addr().expect("addr"));
        let credentials = Credentials {
            runner_id: "rnr_alpha".into(),
            token: "alpha-token".into(),
        };
        let wake = Arc::new(Notify::new());
        let held = Arc::clone(&wake);
        let socket = tokio::spawn(async move { session(&url, &credentials, &held).await });
        let (stream, _) = listener.accept().await.expect("accept");
        let mut api = tokio_tungstenite::accept_async(stream)
            .await
            .expect("handshake");
        let second = Duration::from_secs(5);

        tokio::time::timeout(second, wake.notified())
            .await
            .expect("a fresh socket wakes the runner");
        api.send(Message::Text("wake".into())).await.expect("wake");
        tokio::time::timeout(second, wake.notified())
            .await
            .expect("the wake reached the runner");
        api.close(None).await.expect("close");
        let closed = tokio::time::timeout(second, socket).await.expect("ended");
        assert!(closed.expect("join").is_ok());
    }
}
