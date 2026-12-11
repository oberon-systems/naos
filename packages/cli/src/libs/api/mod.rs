pub mod models;

use std::net::IpAddr;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use reqwest::header::{HeaderName, HeaderValue, CONTENT_TYPE};
use reqwest::{redirect, Client, Method, Response, StatusCode};
use serde::de::DeserializeOwned;
use serde_json::Value;
use tokio::net::TcpStream;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::{MaybeTlsStream, WebSocketStream};
use url::Url;

use crate::libs::error::{CliError, Result};
use crate::libs::sign;
use crate::libs::store::{Session, Store};
use models::Issued;

pub type Socket = WebSocketStream<MaybeTlsStream<TcpStream>>;

const PREFIX: &str = "api/v1";
const TIMEOUT: Duration = Duration::from_secs(30);
// Uvicorn drops a connection idle for 5 s; reusing one at that moment fails the request.
const POOL_IDLE: Duration = Duration::from_secs(2);
/// A credential this close to its end is renewed before the next request.
pub const RENEW_BEFORE: i64 = 300;
pub const POLL: Duration = Duration::from_secs(1);

pub fn now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| i64::try_from(elapsed.as_secs()).unwrap_or(i64::MAX))
        .unwrap_or(0)
}

/// The api a credential may go to: https, or plain http to this host only.
pub fn api_url(raw: &str) -> Option<Url> {
    let url = Url::parse(raw.trim_end_matches('/')).ok()?;
    if !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return None;
    }
    let loopback = match url.host()? {
        url::Host::Domain(name) => name == "localhost",
        url::Host::Ipv4(ip) => IpAddr::V4(ip).is_loopback(),
        url::Host::Ipv6(ip) => IpAddr::V6(ip).is_loopback(),
    };
    match url.scheme() {
        "https" => Some(url),
        "http" if loopback => Some(url),
        _ => None,
    }
}

/// An id the api handed out, fit to sit in a path as one segment.
pub fn safe_segment(segment: &str) -> bool {
    !segment.is_empty()
        && segment.len() <= 128
        && segment
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn safe_value(value: &str) -> bool {
    value.len() <= 128
        && value
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
}

fn client(base: &Url) -> Result<Client> {
    Client::builder()
        .redirect(redirect::Policy::none())
        .no_proxy()
        .https_only(base.scheme() == "https")
        .user_agent(concat!("naos-cli/", env!("CARGO_PKG_VERSION")))
        .timeout(TIMEOUT)
        .pool_idle_timeout(POOL_IDLE)
        .build()
        .map_err(|err| CliError::Transport(err.to_string()))
}

fn transport(err: reqwest::Error) -> CliError {
    CliError::Transport(err.without_url().to_string())
}

/// The api's error answer, as it carries it: a code and its id, or a hand-written refusal.
async fn refused(response: Response) -> CliError {
    let status = response.status();
    let body: Value = response.json().await.unwrap_or(Value::Null);
    let reason = match (body.get("error"), body.get("error_id"), body.get("detail")) {
        (Some(Value::String(code)), Some(Value::String(id)), _) => format!("{code} (error {id})"),
        (_, _, Some(Value::String(detail))) => detail.clone(),
        (_, _, Some(Value::Array(_))) => "the request was not valid".into(),
        _ => status.canonical_reason().unwrap_or("refused").into(),
    };
    CliError::Api {
        status: status.as_u16(),
        reason,
    }
}

pub fn join(base: &Url, segments: &[&str], query: &[(&str, String)]) -> Result<Url> {
    let mut path = base.path().trim_end_matches('/').to_string();
    path.push('/');
    path.push_str(PREFIX);
    for segment in segments {
        if !safe_segment(segment) {
            return Err(CliError::Usage(format!("{segment:?} is not an id")));
        }
        path.push('/');
        path.push_str(segment);
    }
    let mut url = base.clone();
    url.set_path(&path);
    let mut pairs = Vec::new();
    for (name, value) in query {
        if !safe_value(value) {
            return Err(CliError::Usage(format!(
                "{value:?} is not a value for {name}"
            )));
        }
        pairs.push(format!("{name}={value}"));
    }
    url.set_query((!pairs.is_empty()).then(|| pairs.join("&")).as_deref());
    Ok(url)
}

/// Signed as sent: the path and the query of the url the request goes to.
fn target(url: &Url) -> String {
    match url.query() {
        Some(query) => format!("{}?{query}", url.path()),
        None => url.path().to_string(),
    }
}

pub async fn login(base: &Url, user: &str, password: &str) -> Result<Issued> {
    let url = join(base, &["auth", "login"], &[])?;
    let body = serde_json::json!({"name": user, "password": password});
    let response = client(base)?
        .post(url)
        .json(&body)
        .send()
        .await
        .map_err(transport)?;
    if !response.status().is_success() {
        return Err(refused(response).await);
    }
    response.json().await.map_err(transport)
}

pub struct Api {
    http: Client,
    base: Url,
    store: Store,
    session: Session,
    pub poll: Duration,
}

impl Api {
    pub fn open(store: Store) -> Result<Self> {
        let session = store.load()?.ok_or(CliError::LoggedOut)?;
        let base = api_url(&session.api).ok_or_else(|| {
            CliError::State(format!(
                "{} is not an api this client talks to",
                session.api
            ))
        })?;
        Ok(Self {
            http: client(&base)?,
            base,
            store,
            session,
            poll: POLL,
        })
    }

    pub fn session(&self) -> &Session {
        &self.session
    }

    pub fn url(&self, segments: &[&str], query: &[(&str, String)]) -> Result<Url> {
        join(&self.base, segments, query)
    }

    async fn signed(
        &self,
        method: Method,
        url: Url,
        body: Vec<u8>,
        extra: &[(&str, String)],
    ) -> Result<Response> {
        let headers = sign::headers(
            &self.session.credential,
            &self.session.key,
            method.as_str(),
            &target(&url),
            &body,
            now(),
        )?;
        let mut request = self.http.request(method, url);
        for (name, value) in headers.iter().chain(extra.iter()) {
            request = request.header(*name, value);
        }
        if !body.is_empty() {
            request = request.header(CONTENT_TYPE, "application/json").body(body);
        }
        request.send().await.map_err(transport)
    }

    /// A credential close to its end is swapped for a new one, up to twelve hours after the login.
    async fn fresh(&mut self) -> Result<()> {
        let left = self.session.expires_at - now();
        if left <= 0 {
            return Err(CliError::Ended);
        }
        if left > RENEW_BEFORE {
            return Ok(());
        }
        let url = self.url(&["auth", "credential"], &[])?;
        let response = self.signed(Method::POST, url, Vec::new(), &[]).await?;
        if response.status() == StatusCode::UNAUTHORIZED {
            return Err(CliError::Ended);
        }
        if !response.status().is_success() {
            return Err(refused(response).await);
        }
        let issued: Issued = response.json().await.map_err(transport)?;
        self.session.credential = issued.credential;
        self.session.key = issued.key;
        self.session.expires_at = issued.expires_at;
        self.store.save(&self.session)
    }

    pub async fn call(
        &mut self,
        method: Method,
        segments: &[&str],
        query: &[(&str, String)],
        body: Option<&Value>,
        extra: &[(&str, String)],
    ) -> Result<Response> {
        self.fresh().await?;
        let url = self.url(segments, query)?;
        let raw = match body {
            Some(value) => {
                serde_json::to_vec(value).map_err(|err| CliError::State(err.to_string()))?
            }
            None => Vec::new(),
        };
        let response = self.signed(method, url, raw, extra).await?;
        if response.status() == StatusCode::UNAUTHORIZED {
            return Err(CliError::Ended);
        }
        if !response.status().is_success() {
            return Err(refused(response).await);
        }
        Ok(response)
    }

    pub async fn get<T: DeserializeOwned>(
        &mut self,
        segments: &[&str],
        query: &[(&str, String)],
    ) -> Result<T> {
        let response = self.call(Method::GET, segments, query, None, &[]).await?;
        response.json().await.map_err(transport)
    }

    pub async fn post<T: DeserializeOwned>(
        &mut self,
        segments: &[&str],
        body: &Value,
        extra: &[(&str, String)],
    ) -> Result<T> {
        let response = self
            .call(Method::POST, segments, &[], Some(body), extra)
            .await?;
        response.json().await.map_err(transport)
    }

    /// Ends every credential of the user on the api; the local file goes either way.
    pub async fn logout(&mut self) -> Result<()> {
        let outcome = self
            .call(Method::POST, &["auth", "logout"], &[], None, &[])
            .await;
        self.store.remove()?;
        outcome.map(|_| ())
    }

    pub async fn socket(&mut self, segments: &[&str], query: &[(&str, String)]) -> Result<Socket> {
        self.fresh().await?;
        let url = self.url(segments, query)?;
        let signed = sign::headers(
            &self.session.credential,
            &self.session.key,
            "GET",
            &target(&url),
            b"",
            now(),
        )?;
        let mut socket_url = url.clone();
        let scheme = if url.scheme() == "https" { "wss" } else { "ws" };
        socket_url
            .set_scheme(scheme)
            .map_err(|()| CliError::State("the api url has no socket form".into()))?;
        let mut request = socket_url
            .as_str()
            .into_client_request()
            .map_err(|err| CliError::Transport(err.to_string()))?;
        for (name, value) in signed {
            let value =
                HeaderValue::from_str(&value).map_err(|err| CliError::State(err.to_string()))?;
            request
                .headers_mut()
                .insert(HeaderName::from_static(name), value);
        }
        let config = WebSocketConfig::default()
            .max_message_size(Some(1 << 20))
            .max_frame_size(Some(1 << 20));
        let (socket, _) =
            tokio_tungstenite::connect_async_with_config(request, Some(config), false)
                .await
                .map_err(|err| match err {
                    tokio_tungstenite::tungstenite::Error::Http(response) => CliError::Api {
                        status: response.status().as_u16(),
                        reason: "the socket was refused".into(),
                    },
                    other => CliError::Transport(other.to_string()),
                })?;
        Ok(socket)
    }
}

#[cfg(test)]
mod tests;
