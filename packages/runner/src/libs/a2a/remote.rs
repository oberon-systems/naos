//! Remote A2A agents: JSON-RPC to the interface of the card an operator pinned, through a
//! network gate of their own. The credential goes in a header and never comes back out.
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use reqwest::header::{HeaderMap, HeaderName, HeaderValue, ACCEPT, AUTHORIZATION, CONTENT_TYPE};
use reqwest::{Method, StatusCode, Url};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use crate::libs::error::AgentError;
use crate::libs::ids::random_hex;
use crate::libs::mcp::{gate_for, redact};
use crate::libs::network::{GateRequest, NetworkGate, Unsecured};

pub const MAX_CARD: usize = 192 * 1024;
const MAX_ANSWER: usize = 4 * 1024 * 1024;
const CARD_TTL: Duration = Duration::from_secs(600);
const WINDOW: Duration = Duration::from_secs(60);
const MAX_REASON: usize = 500;
const REDACTED: &str = "<redacted>";
const VERSION: &str = "1.0";
const JSONRPC: &str = "JSONRPC";

/// One remote agent as the Run took it from the registry.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AgentDoc {
    pub name: String,
    pub agent: String,
    pub card_url: String,
    pub card_digest: String,
    pub interface_url: String,
    pub credential: Option<String>,
    pub auth: String,
    pub header: Option<String>,
    pub timeout_seconds: u64,
    pub max_calls_per_minute: u32,
    pub max_input_bytes: usize,
}

/// How a credential reaches the agent: as a bearer, or as the value of a named header.
#[derive(Debug, Clone, Deserialize, Default)]
pub struct Auth {
    #[serde(default)]
    pub auth: Option<String>,
    #[serde(default)]
    pub header: Option<String>,
}

pub type GateFactory = Arc<dyn Fn(&str, &Url) -> Result<NetworkGate, AgentError> + Send + Sync>;

pub fn reaching(unsecured: Arc<Unsecured>) -> GateFactory {
    Arc::new(move |run_id: &str, url: &Url| gate_for(run_id, url, &unsecured))
}

#[derive(Debug)]
pub struct RemoteAgent {
    pub doc: AgentDoc,
    interface: Url,
    card_url: Url,
    gate: NetworkGate,
    window: Mutex<(Instant, u32)>,
    card: Mutex<Option<(Instant, Value)>>,
}

fn invalid(reason: &str) -> AgentError {
    AgentError::Runtime(format!("invalid a2a policy: {reason}"))
}

fn origin(url: &Url) -> (String, Option<String>, Option<u16>) {
    (
        url.scheme().to_owned(),
        url.host_str().map(str::to_owned),
        url.port_or_known_default(),
    )
}

impl RemoteAgent {
    pub fn new(run_id: &str, doc: AgentDoc, gate: &GateFactory) -> Result<Self, AgentError> {
        let interface = Url::parse(&doc.interface_url)
            .map_err(|err| invalid(&format!("agent {}: {err}", doc.name)))?;
        let card_url = Url::parse(&doc.card_url)
            .map_err(|err| invalid(&format!("agent {}: {err}", doc.name)))?;
        if origin(&interface) != origin(&card_url) || interface.host().is_none() {
            return Err(invalid(&format!(
                "agent {} calls an interface off its card's host",
                doc.name
            )));
        }
        if doc.timeout_seconds == 0 || doc.max_calls_per_minute == 0 || doc.max_input_bytes == 0 {
            return Err(invalid(&format!("agent {} is malformed", doc.name)));
        }
        let auth = Auth {
            auth: Some(doc.auth.clone()),
            header: doc.header.clone(),
        };
        header_of(&auth, "probe").map_err(|reason| invalid(&reason))?;
        Ok(Self {
            gate: gate(run_id, &interface)?,
            interface,
            card_url,
            doc,
            window: Mutex::new((Instant::now(), 0)),
            card: Mutex::new(None),
        })
    }

    fn timeout(&self) -> Duration {
        Duration::from_secs(self.doc.timeout_seconds)
    }

    fn auth(&self) -> Auth {
        Auth {
            auth: Some(self.doc.auth.clone()),
            header: self.doc.header.clone(),
        }
    }

    fn spend(&self) -> Result<(), String> {
        let mut window = self.window.lock().expect("window");
        let now = Instant::now();
        if now.duration_since(window.0) >= WINDOW {
            *window = (now, 0);
        }
        if window.1 >= self.doc.max_calls_per_minute {
            return Err("the agent's call limit is spent; ask again in a minute".into());
        }
        window.1 += 1;
        Ok(())
    }

    /// The pinned card, read again once it is older than CARD_TTL; any other card refuses calls.
    pub async fn card(&self, secret: Option<&str>) -> Result<Value, String> {
        if let Some((at, card)) = self.card.lock().expect("card").clone() {
            if at.elapsed() < CARD_TTL {
                return Ok(card);
            }
        }
        self.spend()?;
        let fetched = fetch(
            &self.gate,
            &self.card_url,
            self.timeout(),
            &self.auth(),
            secret,
        )
        .await
        .map_err(|err| clean(&err.to_string(), secret))?;
        if fetched.digest != self.doc.card_digest {
            *self.card.lock().expect("card") = None;
            return Err(format!(
                "the card of {} changed since an operator pinned it; ask an operator to pin it again",
                self.doc.agent
            ));
        }
        *self.card.lock().expect("card") = Some((Instant::now(), fetched.card.clone()));
        Ok(fetched.card)
    }

    pub async fn send(&self, secret: Option<&str>, message: Value) -> Result<Value, String> {
        let params = json!({"message": message, "configuration": {"returnImmediately": true}});
        let result = self.call(secret, "SendMessage", params).await?;
        if let Some(task) = result.get("task") {
            return Ok(task.clone());
        }
        // An agent may answer at once with a message and no task.
        match result.get("message") {
            Some(message) => Ok(json!({
                "status": {"state": "TASK_STATE_COMPLETED", "message": message},
            })),
            None => Err("the agent answered neither a task nor a message".into()),
        }
    }

    pub async fn get(&self, secret: Option<&str>, id: &str) -> Result<Value, String> {
        self.call(secret, "GetTask", json!({"id": id})).await
    }

    pub async fn cancel(&self, secret: Option<&str>, id: &str) -> Result<Value, String> {
        self.call(secret, "CancelTask", json!({"id": id})).await
    }

    async fn call(
        &self,
        secret: Option<&str>,
        method: &str,
        params: Value,
    ) -> Result<Value, String> {
        self.card(secret).await?;
        self.spend()?;
        let id = random_hex(8).map_err(|err| err.to_string())?;
        let body = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
        let mut headers = base_headers();
        headers.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        if let Some(secret) = secret {
            let (name, value) = header_of(&self.auth(), secret)?;
            headers.insert(name, value);
        }
        let request = GateRequest {
            method: Method::POST,
            url: self.interface.to_string(),
            headers,
            body: Some(body.to_string().into_bytes()),
            grant: None,
        };
        let response = tokio::time::timeout(self.timeout(), self.gate.send(request))
            .await
            .map_err(|_| "the agent did not answer in time".to_owned())?
            .map_err(|err| clean(&err.to_string(), secret))?;
        if matches!(
            response.status,
            StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN
        ) {
            return Err("the agent refused the credential".into());
        }
        if response.body.len() > MAX_ANSWER {
            return Err("the agent's answer is too large".into());
        }
        let mut answer: Value = serde_json::from_slice(&response.body).map_err(|_| {
            format!(
                "the agent answered {} without JSON",
                response.status.as_u16()
            )
        })?;
        if let Some(secret) = secret {
            redact(&mut answer, secret);
        }
        if let Some(error) = answer.get("error") {
            let text = error
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or("error");
            return Err(clean(
                &format!("the agent refused {method}: {text}"),
                secret,
            ));
        }
        answer
            .get_mut("result")
            .map(Value::take)
            .ok_or_else(|| format!("the agent answered {method} with no result"))
    }
}

fn base_headers() -> HeaderMap {
    let mut headers = HeaderMap::new();
    headers.insert(ACCEPT, HeaderValue::from_static("application/json"));
    headers.insert(
        HeaderName::from_static("a2a-version"),
        HeaderValue::from_static(VERSION),
    );
    headers
}

fn header_of(auth: &Auth, secret: &str) -> Result<(HeaderName, HeaderValue), String> {
    // A pasted value often ends in a newline, which no header may carry.
    let secret = secret.trim();
    let (name, value) = match (auth.auth.as_deref(), &auth.header) {
        (Some("bearer") | None, None) => (AUTHORIZATION, format!("Bearer {secret}")),
        (Some("header"), Some(header)) => (
            HeaderName::from_bytes(header.as_bytes())
                .map_err(|_| "the credential header name is malformed".to_owned())?,
            secret.to_owned(),
        ),
        _ => return Err("the agent's auth is malformed".into()),
    };
    let mut value =
        HeaderValue::from_str(&value).map_err(|_| "the credential is malformed".to_owned())?;
    value.set_sensitive(true);
    Ok((name, value))
}

fn clean(text: &str, secret: Option<&str>) -> String {
    let text = match secret.map(str::trim).filter(|secret| !secret.is_empty()) {
        Some(secret) => text.replace(secret, REDACTED),
        None => text.to_owned(),
    };
    text.chars().take(MAX_REASON).collect()
}

/// A card as a runner read it: its digest, and the interface naos would call or why none.
#[derive(Debug)]
pub struct Fetched {
    pub card: Value,
    pub digest: String,
    pub interface_url: Option<String>,
    pub problem: Option<String>,
}

pub async fn fetch(
    gate: &NetworkGate,
    card_url: &Url,
    timeout: Duration,
    auth: &Auth,
    secret: Option<&str>,
) -> Result<Fetched, AgentError> {
    let mut headers = base_headers();
    if let Some(secret) = secret {
        let (name, value) = header_of(auth, secret).map_err(AgentError::Runtime)?;
        headers.insert(name, value);
    }
    let request = GateRequest {
        method: Method::GET,
        url: card_url.to_string(),
        headers,
        body: None,
        grant: None,
    };
    let response = tokio::time::timeout(timeout, gate.send(request))
        .await
        .map_err(|_| AgentError::Runtime("the card did not come in time".into()))??;
    if response.status != StatusCode::OK {
        return Err(AgentError::Runtime(format!(
            "the card answered {}",
            response.status.as_u16()
        )));
    }
    if response.body.len() > MAX_CARD {
        return Err(AgentError::Runtime("the card is too large".into()));
    }
    let mut card: Value = serde_json::from_slice(&response.body)
        .map_err(|_| AgentError::Runtime("the card is not JSON".into()))?;
    if !card.is_object() {
        return Err(AgentError::Runtime("the card is not a JSON object".into()));
    }
    if let Some(secret) = secret {
        redact(&mut card, secret);
    }
    let (interface_url, problem) = match interface(&card, card_url) {
        Ok(url) => (Some(url), None),
        Err(problem) => (None, Some(problem)),
    };
    Ok(Fetched {
        digest: digest(&card),
        card,
        interface_url,
        problem,
    })
}

/// The first JSON-RPC interface of A2A 1.0 the card names, on the card's own host.
fn interface(card: &Value, card_url: &Url) -> Result<String, String> {
    let interfaces = card["supportedInterfaces"].as_array().into_iter().flatten();
    for entry in interfaces {
        if entry["protocolBinding"].as_str() != Some(JSONRPC) {
            continue;
        }
        let Some(url) = entry["url"].as_str().and_then(|url| Url::parse(url).ok()) else {
            continue;
        };
        if origin(&url) != origin(card_url) {
            return Err("the card's JSON-RPC interface is on another host".into());
        }
        return Ok(url.to_string());
    }
    Err("the card names no A2A 1.0 JSON-RPC interface".into())
}

/// sha256 of the card with its keys sorted at every level and no whitespace.
pub fn digest(card: &Value) -> String {
    let canonical = sorted(card).to_string();
    format!("sha256:{}", hex(&Sha256::digest(canonical.as_bytes())))
}

fn sorted(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut out = Map::new();
            for key in keys {
                out.insert(key.clone(), sorted(&map[key]));
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.iter().map(sorted).collect()),
        other => other.clone(),
    }
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// The card fetched for the policy editor outside any Run, as the API asked for it.
pub async fn card_for_operator(
    agent: &Value,
    secret: Option<String>,
    unsecured: Arc<Unsecured>,
) -> Result<Value, AgentError> {
    let text = |key: &str| agent.get(key).and_then(Value::as_str).map(str::to_owned);
    let card_url = text("card_url")
        .and_then(|url| Url::parse(&url).ok())
        .ok_or_else(|| AgentError::Runtime("the agent has no card url".into()))?;
    let timeout = agent
        .get("timeout_seconds")
        .and_then(Value::as_u64)
        .filter(|seconds| *seconds > 0)
        .map_or(Duration::from_secs(30), Duration::from_secs);
    let auth = Auth {
        auth: text("auth"),
        header: text("header"),
    };
    let gate = gate_for(crate::libs::audit::NO_RUN, &card_url, &unsecured)?;
    let fetched = fetch(&gate, &card_url, timeout, &auth, secret.as_deref()).await?;
    Ok(json!({
        "card": fetched.card,
        "digest": fetched.digest,
        "interface_url": fetched.interface_url,
        "problem": fetched.problem,
    }))
}
