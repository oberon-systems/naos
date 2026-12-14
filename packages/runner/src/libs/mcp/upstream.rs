//! External MCP servers named by the Run's mcp policy, reached over Streamable HTTP through a gate of their own.
use std::collections::BTreeMap;
use std::fmt;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use reqwest::header::{HeaderMap, HeaderValue, ACCEPT, AUTHORIZATION, CONTENT_TYPE};
use reqwest::{Method, StatusCode, Url};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::runtime::Handle;
use tokio::sync::watch;

use super::rules::Rules;
use super::{CALL_TIMEOUT, PROTOCOL_VERSIONS};
use crate::libs::api::RunCredential;
use crate::libs::audit;
use crate::libs::error::{unparsed, AgentError};
use crate::libs::network::{GateRequest, NetworkGate, Unsecured};

const WINDOW: Duration = Duration::from_secs(60);
const MAX_PAGES: usize = 10;
const SESSION_HEADER: &str = "mcp-session-id";
const VERSION_HEADER: &str = "mcp-protocol-version";
const REDACTED: &str = "<redacted>";
const MAX_REASON: usize = 200;
const CLOSE_POLL: Duration = Duration::from_millis(50);

type GateFactory = Box<dyn Fn(&str, &Url) -> Result<NetworkGate, AgentError> + Send + Sync>;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct PolicyDoc {
    servers: Vec<ServerDoc>,
    rules: Vec<Value>,
    #[serde(default)]
    secrets: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ServerDoc {
    name: String,
    url: String,
    credential: Option<String>,
    timeout_seconds: u64,
    max_calls_per_minute: u32,
}

/// Why an upstream operation was refused, in the audit vocabulary of the broker.
#[derive(Debug)]
pub struct Failure {
    pub category: &'static str,
    pub reason: String,
}

impl Failure {
    fn denied(reason: &str) -> Self {
        Self {
            category: "denied",
            reason: reason.to_owned(),
        }
    }

    fn credential(reason: &str) -> Self {
        Self {
            category: "credential",
            reason: reason.to_owned(),
        }
    }

    fn provider(reason: String) -> Self {
        Self {
            category: "provider",
            reason,
        }
    }
}

#[derive(Debug, Clone)]
struct Handshake {
    session: Option<String>,
    version: String,
}

#[derive(Debug)]
pub struct Upstream {
    pub name: String,
    pub timeout: Duration,
    url: String,
    credential: Option<String>,
    max_calls: u32,
    window: Mutex<(Instant, u32)>,
    network: NetworkGate,
    handshake: Mutex<Option<Handshake>>,
    next_id: AtomicU64,
}

impl Upstream {
    fn parse(run_id: &str, doc: ServerDoc, gate: &GateFactory) -> Result<Self, AgentError> {
        let url = Url::parse(&doc.url).map_err(|err| invalid(&format!("{}: {err}", doc.name)))?;
        if url.host().is_none() || !url.username().is_empty() || url.password().is_some() {
            return Err(invalid(&format!("{} has no usable host", doc.name)));
        }
        if doc.name.contains("__") || doc.timeout_seconds == 0 || doc.max_calls_per_minute == 0 {
            return Err(invalid(&format!("server {:?} is malformed", doc.name)));
        }
        let network = gate(run_id, &url)?;
        Ok(Self {
            name: doc.name,
            timeout: Duration::from_secs(doc.timeout_seconds),
            url: doc.url,
            credential: doc.credential,
            max_calls: doc.max_calls_per_minute,
            window: Mutex::new((Instant::now(), 0)),
            network,
            handshake: Mutex::new(None),
            next_id: AtomicU64::new(1),
        })
    }

    fn same(&self, doc: &ServerDoc) -> bool {
        self.name == doc.name
            && self.url == doc.url
            && self.credential == doc.credential
            && self.timeout == Duration::from_secs(doc.timeout_seconds)
            && self.max_calls == doc.max_calls_per_minute
    }

    /// Ends the session a removed server still holds; the answer does not matter.
    async fn close(&self, bearer: Option<String>) {
        let held = self.handshake.lock().expect("handshake").take();
        let Some(session) = held.and_then(|handshake| handshake.session) else {
            return;
        };
        let mut headers = HeaderMap::new();
        if let Ok(session) = HeaderValue::from_str(&session) {
            headers.insert(SESSION_HEADER, session);
        }
        let bearer =
            bearer.and_then(|secret| HeaderValue::from_str(&format!("Bearer {secret}")).ok());
        if let Some(mut bearer) = bearer {
            bearer.set_sensitive(true);
            headers.insert(AUTHORIZATION, bearer);
        }
        let request = GateRequest {
            method: Method::DELETE,
            url: self.url.clone(),
            headers,
            body: None,
            grant: None,
        };
        let _ = tokio::time::timeout(self.timeout, self.network.send(request)).await;
    }

    fn spend(&self) -> Result<(), Failure> {
        let mut window = self.window.lock().expect("window");
        let now = Instant::now();
        if now.duration_since(window.0) >= WINDOW {
            *window = (now, 0);
        }
        if window.1 >= self.max_calls {
            return Err(Failure::denied("rate limit"));
        }
        window.1 += 1;
        Ok(())
    }
}

/// What one mcp document grants. A request takes it whole, so it ends under the policy it began with.
#[derive(Debug, Default)]
pub struct Policy {
    document: Option<Value>,
    servers: Vec<Arc<Upstream>>,
    rules: Rules,
    granted: Vec<String>,
}

impl Policy {
    /// A server or a rule that `kept` already holds unchanged stays the same object, budget and all.
    fn build(
        run_id: &str,
        document: Option<&Value>,
        gate: &GateFactory,
        kept: &Self,
    ) -> Result<Self, AgentError> {
        let Some(value) = document else {
            return Ok(Self::default());
        };
        let doc: PolicyDoc =
            serde_json::from_value(value.clone()).map_err(|err| invalid(unparsed(&err)))?;
        let servers = doc
            .servers
            .into_iter()
            .map(
                |server| match kept.servers.iter().find(|held| held.same(&server)) {
                    Some(held) => Ok(Arc::clone(held)),
                    None => Upstream::parse(run_id, server, gate).map(Arc::new),
                },
            )
            .collect::<Result<_, AgentError>>()?;
        Ok(Self {
            document: Some(value.clone()),
            servers,
            rules: kept.rules.succeed(&doc.rules)?,
            granted: doc.secrets,
        })
    }

    /// The names the policy grants to the agent; a credential naos uses itself is never among them.
    pub fn granted(&self) -> &[String] {
        &self.granted
    }

    pub fn servers(&self) -> &[Arc<Upstream>] {
        &self.servers
    }

    pub fn server(&self, name: &str) -> Option<&Upstream> {
        let found = self.servers.iter().find(|server| server.name == name)?;
        Some(found)
    }

    pub fn rules(&self) -> &Rules {
        &self.rules
    }

    pub fn has_resources(&self) -> bool {
        self.servers
            .iter()
            .any(|server| self.rules.lists_resources(&server.name))
    }

    /// The server a URI routes to with the prefix and rule that allow it, or the rule that denies it.
    /// The API refuses overlapping allow prefixes, so at most one server can match.
    pub fn resource(&self, uri: &str) -> Result<(&Upstream, &str, usize), Option<usize>> {
        let mut denied = None;
        for server in &self.servers {
            match self.rules.resource(&server.name, uri) {
                Ok((prefix, rule)) => return Ok((server, prefix, rule)),
                Err(rule) => denied = denied.or(rule),
            }
        }
        Err(denied)
    }
}

/// The mcp policy one Run holds now and the credentials the API last issued for it.
pub struct McpGate {
    run_id: String,
    gate: GateFactory,
    policy: Mutex<Arc<Policy>>,
    changes: watch::Sender<()>,
    credentials: Mutex<BTreeMap<String, RunCredential>>,
    secrets: Mutex<BTreeMap<String, RunCredential>>,
    grants: Mutex<Vec<Value>>,
}

impl fmt::Debug for McpGate {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("McpGate")
            .field("run_id", &self.run_id)
            .field("policy", &self.policy())
            .finish_non_exhaustive()
    }
}

impl McpGate {
    #[cfg(test)]
    pub fn from_snapshot(run_id: &str, document: Option<&Value>) -> Result<Self, AgentError> {
        Self::reaching(run_id, document, Arc::default())
    }

    /// Each server gets a gate of its own: https to its host only, or plain http to its literal
    /// address when this runner allows it.
    pub fn reaching(
        run_id: &str,
        document: Option<&Value>,
        unsecured: Arc<Unsecured>,
    ) -> Result<Self, AgentError> {
        let gate = move |run_id: &str, url: &Url| gate_for(run_id, url, &unsecured);
        Self::build(run_id, document, Box::new(gate))
    }

    fn build(
        run_id: &str,
        document: Option<&Value>,
        gate: GateFactory,
    ) -> Result<Self, AgentError> {
        let policy = Policy::build(run_id, document, &gate, &Policy::default())?;
        Ok(Self {
            run_id: run_id.to_owned(),
            gate,
            policy: Mutex::new(Arc::new(policy)),
            changes: watch::channel(()).0,
            credentials: Mutex::new(BTreeMap::new()),
            secrets: Mutex::new(BTreeMap::new()),
            grants: Mutex::new(Vec::new()),
        })
    }

    /// The Run's requests as the API last answered them, for the agent's grants__list.
    pub fn grants(&self) -> Value {
        Value::Array(self.grants.lock().expect("grants").clone())
    }

    pub fn answered(&self, grants: &[Value]) {
        grants.clone_into(&mut self.grants.lock().expect("grants"));
    }

    pub fn policy(&self) -> Arc<Policy> {
        Arc::clone(&self.policy.lock().expect("policy"))
    }

    /// Fires after every replaced policy, so a session can tell the agent to list again.
    pub fn changes(&self) -> watch::Receiver<()> {
        self.changes.subscribe()
    }

    /// Swaps in the policy of a changed document; one that cannot be read grants nothing.
    pub fn replace(&self, document: Option<&Value>) {
        let held = self.policy();
        if held.document.as_ref() == document {
            return;
        }
        let built = Policy::build(&self.run_id, document, &self.gate, &held);
        let next = match built {
            Ok(next) => {
                audit::mcp_policy_configured(&self.run_id);
                next
            }
            Err(err) => {
                tracing::warn!(run_id = %self.run_id, error = %err, "the new mcp policy grants nothing");
                audit::mcp_rejected(&self.run_id, "invalid policy");
                Policy {
                    document: document.cloned(),
                    ..Policy::default()
                }
            }
        };
        for server in &held.servers {
            if !next.servers.iter().any(|kept| Arc::ptr_eq(kept, server)) {
                self.retire(server);
            }
        }
        *self.policy.lock().expect("policy") = Arc::new(next);
        self.changes.send_replace(());
    }

    /// Closes the session of a server this gate lets go, with the credential it still holds.
    fn retire(&self, server: &Arc<Upstream>) {
        let Ok(runtime) = Handle::try_current() else {
            return;
        };
        let bearer = self.bearer(server).ok().flatten();
        let server = Arc::clone(server);
        // A call in flight still holds the server and may yet open its session, so the
        // session is looked at and closed only once that call ended.
        runtime.spawn(async move {
            let idle = async {
                while Arc::strong_count(&server) > 1 {
                    tokio::time::sleep(CLOSE_POLL).await;
                }
            };
            let _ = tokio::time::timeout(CALL_TIMEOUT, idle).await;
            server.close(bearer).await;
        });
    }

    /// Ends the Run on this gate: its sessions are closed, and it grants and holds nothing after.
    pub fn close(&self) {
        let held = std::mem::take(&mut *self.policy.lock().expect("policy"));
        for server in &held.servers {
            self.retire(server);
        }
        drop(held);
        self.refresh(&BTreeMap::new(), &BTreeMap::new());
        self.changes.send_replace(());
    }

    pub fn refresh(
        &self,
        credentials: &BTreeMap<String, RunCredential>,
        secrets: &BTreeMap<String, RunCredential>,
    ) {
        let mut held = self.credentials.lock().expect("credentials");
        if !held.keys().eq(credentials.keys()) {
            let names: Vec<&str> = credentials.keys().map(String::as_str).collect();
            audit::mcp_credentials_updated(&self.run_id, &names.join(","));
        }
        *held = credentials.clone();
        *self.secrets.lock().expect("secrets") = secrets.clone();
    }

    /// Holds one credential for a listing that serves no Run, so no Run's audit sees it.
    pub fn lend(&self, name: &str, credential: RunCredential) {
        *self.credentials.lock().expect("credentials") =
            BTreeMap::from([(name.to_owned(), credential)]);
    }

    /// The value of a secret the policy grants, the API issued and that has not expired.
    pub fn secret(&self, policy: &Policy, name: &str) -> Option<String> {
        if !policy.granted.iter().any(|granted| granted == name) {
            return None;
        }
        let secrets = self.secrets.lock().expect("secrets");
        let secret = secrets
            .get(name)
            .filter(|secret| secret.expires_at > now())?;
        Some(secret.value.clone())
    }

    /// Whether the policy lets the agent read this secret at any time, so it may be mounted too.
    pub fn mountable(&self, name: &str) -> bool {
        let policy = self.policy();
        policy.granted.iter().any(|granted| granted == name)
            && policy
                .rules
                .always_allows("secrets", "get", &json!({ "name": name }))
    }

    /// The issued values of these secrets that may be mounted under the policy of this moment,
    /// and the token of the Run's subscription, which its secret mounts without a grant.
    pub fn mounted<'a>(
        &self,
        names: impl IntoIterator<Item = &'a String>,
        subscription: Option<&str>,
    ) -> BTreeMap<String, RunCredential> {
        let names = names
            .into_iter()
            .filter(|name| self.mountable(name) || subscription == Some(name.as_str()));
        let secrets = self.secrets.lock().expect("secrets");
        names
            .filter_map(|name| Some((name.clone(), secrets.get(name)?.clone())))
            .collect()
    }

    pub async fn list_tools(
        &self,
        policy: &Policy,
        upstream: &Upstream,
    ) -> Result<Vec<Value>, Failure> {
        let listed = self.list(upstream, "tools/list", "tools").await?;
        Ok(listed
            .into_iter()
            .filter_map(|mut tool| {
                let name = tool.get("name")?.as_str()?.to_owned();
                policy.rules.could_allow(&upstream.name, &name).then(|| {
                    tool["name"] = json!(format!("{}__{name}", upstream.name));
                    tool
                })
            })
            .collect())
    }

    pub async fn call_tool(
        &self,
        upstream: &Upstream,
        tool: &str,
        arguments: Value,
    ) -> Result<Value, Failure> {
        let result = self
            .rpc(
                upstream,
                "tools/call",
                json!({ "name": tool, "arguments": arguments }),
            )
            .await?;
        if !result.is_object() {
            return Err(Failure::provider(
                "server returned a malformed result".into(),
            ));
        }
        Ok(result)
    }

    pub async fn list_resources(
        &self,
        policy: &Policy,
        upstream: &Upstream,
    ) -> Result<Vec<Value>, Failure> {
        let listed = self.list(upstream, "resources/list", "resources").await?;
        Ok(listed
            .into_iter()
            .filter(|resource| {
                resource
                    .get("uri")
                    .and_then(Value::as_str)
                    .is_some_and(|uri| policy.rules.resource(&upstream.name, uri).is_ok())
            })
            .collect())
    }

    pub async fn read_resource(&self, upstream: &Upstream, uri: &str) -> Result<Value, Failure> {
        self.rpc(upstream, "resources/read", json!({ "uri": uri }))
            .await
    }

    async fn list(
        &self,
        upstream: &Upstream,
        method: &str,
        field: &str,
    ) -> Result<Vec<Value>, Failure> {
        let mut items = Vec::new();
        let mut cursor: Option<String> = None;
        for _ in 0..MAX_PAGES {
            let params = cursor.map_or_else(|| json!({}), |cursor| json!({ "cursor": cursor }));
            let page = self.rpc(upstream, method, params).await?;
            let Some(listed) = page.get(field).and_then(Value::as_array) else {
                return Err(Failure::provider(format!("server returned no {field}")));
            };
            items.extend(listed.iter().cloned());
            cursor = page
                .get("nextCursor")
                .and_then(Value::as_str)
                .map(str::to_owned);
            if cursor.is_none() {
                break;
            }
        }
        Ok(items)
    }

    /// Every answer is redacted here, so no path to the guest can carry the credential back.
    async fn rpc(
        &self,
        upstream: &Upstream,
        method: &str,
        params: Value,
    ) -> Result<Value, Failure> {
        // Each request is charged, every page of a listing included; the cached handshake is not.
        upstream.spend()?;
        let bearer = self.bearer(upstream)?;
        let outcome = self
            .exchange(upstream, bearer.as_deref(), method, params)
            .await;
        match (outcome, bearer) {
            (Ok(mut value), Some(secret)) => {
                redact(&mut value, &secret);
                Ok(value)
            }
            // Cut only once redacted, so a cut inside the bearer leaves no part of it behind.
            (Err(mut failure), bearer) => {
                if let Some(secret) = bearer {
                    failure.reason = failure.reason.replace(&secret, REDACTED);
                }
                failure.reason = failure.reason.chars().take(MAX_REASON).collect();
                Err(failure)
            }
            (outcome, None) => outcome,
        }
    }

    fn bearer(&self, upstream: &Upstream) -> Result<Option<String>, Failure> {
        let Some(name) = &upstream.credential else {
            return Ok(None);
        };
        let credentials = self.credentials.lock().expect("credentials");
        let credential = credentials
            .get(name)
            .ok_or_else(|| Failure::credential("credential unavailable"))?;
        if credential.expires_at <= now() {
            return Err(Failure::credential("credential expired"));
        }
        // A pasted value often ends in a newline, which no header may carry.
        Ok(Some(credential.value.trim().to_owned()))
    }

    async fn exchange(
        &self,
        upstream: &Upstream,
        bearer: Option<&str>,
        method: &str,
        params: Value,
    ) -> Result<Value, Failure> {
        let handshake = self.handshake(upstream, bearer).await?;
        match self
            .request(upstream, bearer, Some(&handshake), method, params.clone())
            .await
        {
            Err(Refusal::Expired) => {
                *upstream.handshake.lock().expect("handshake") = None;
                let handshake = self.handshake(upstream, bearer).await?;
                self.request(upstream, bearer, Some(&handshake), method, params)
                    .await
                    .map_err(Failure::from)
            }
            outcome => outcome.map_err(Failure::from),
        }
    }

    async fn handshake(
        &self,
        upstream: &Upstream,
        bearer: Option<&str>,
    ) -> Result<Handshake, Failure> {
        let cached = upstream.handshake.lock().expect("handshake").clone();
        if let Some(handshake) = cached {
            return Ok(handshake);
        }
        let params = json!({
            "protocolVersion": PROTOCOL_VERSIONS[0],
            "capabilities": {},
            "clientInfo": { "name": "naos", "version": env!("CARGO_PKG_VERSION") },
        });
        let (result, session) = self
            .post(upstream, bearer, None, "initialize", Some(params))
            .await
            .map_err(Failure::from)?;
        let version = result
            .and_then(|result| result.get("protocolVersion").cloned())
            .and_then(|version| version.as_str().map(str::to_owned))
            .filter(|version| PROTOCOL_VERSIONS.contains(&version.as_str()))
            .ok_or_else(|| Failure::provider("server negotiated no supported protocol".into()))?;
        let handshake = Handshake { session, version };
        self.post(
            upstream,
            bearer,
            Some(&handshake),
            "notifications/initialized",
            None,
        )
        .await
        .map_err(Failure::from)?;
        *upstream.handshake.lock().expect("handshake") = Some(handshake.clone());
        Ok(handshake)
    }

    async fn request(
        &self,
        upstream: &Upstream,
        bearer: Option<&str>,
        handshake: Option<&Handshake>,
        method: &str,
        params: Value,
    ) -> Result<Value, Refusal> {
        let (result, _) = self
            .post(upstream, bearer, handshake, method, Some(params))
            .await?;
        result.ok_or_else(|| Refusal::Failed(Failure::provider("server sent no result".into())))
    }

    /// One Streamable HTTP POST; a message without params is a notification and expects no body.
    async fn post(
        &self,
        upstream: &Upstream,
        bearer: Option<&str>,
        handshake: Option<&Handshake>,
        method: &str,
        params: Option<Value>,
    ) -> Result<(Option<Value>, Option<String>), Refusal> {
        let id = params
            .is_some()
            .then(|| upstream.next_id.fetch_add(1, Ordering::Relaxed));
        let mut message = json!({ "jsonrpc": "2.0", "method": method });
        if let (Some(id), Some(params)) = (id, params) {
            message["id"] = json!(id);
            message["params"] = params;
        }
        let mut headers = HeaderMap::new();
        headers.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        headers.insert(
            ACCEPT,
            HeaderValue::from_static("application/json, text/event-stream"),
        );
        if let Some(secret) = bearer {
            let mut value = HeaderValue::from_str(&format!("Bearer {secret}"))
                .map_err(|_| Refusal::Failed(Failure::credential("credential is malformed")))?;
            value.set_sensitive(true);
            headers.insert(AUTHORIZATION, value);
        }
        if let Some(handshake) = handshake {
            if let Some(session) = handshake
                .session
                .as_deref()
                .and_then(|session| HeaderValue::from_str(session).ok())
            {
                headers.insert(SESSION_HEADER, session);
            }
            if let Ok(version) = HeaderValue::from_str(&handshake.version) {
                headers.insert(VERSION_HEADER, version);
            }
        }
        let response = upstream
            .network
            .send(GateRequest {
                method: Method::POST,
                url: upstream.url.clone(),
                headers,
                body: Some(message.to_string().into_bytes()),
                grant: None,
            })
            .await
            .map_err(|err| Refusal::Failed(Failure::provider(gate_reason(err))))?;

        let session = response
            .headers
            .get(SESSION_HEADER)
            .and_then(|value| value.to_str().ok())
            .map(str::to_owned);
        if response.status == StatusCode::NOT_FOUND
            && handshake.is_some_and(|handshake| handshake.session.is_some())
        {
            return Err(Refusal::Expired);
        }
        if matches!(
            response.status,
            StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN
        ) {
            return Err(Refusal::Failed(Failure::credential(
                "server refused the credential",
            )));
        }
        if !response.status.is_success() {
            return Err(Refusal::Failed(Failure::provider(format!(
                "server answered {}",
                response.status.as_u16()
            ))));
        }
        let Some(id) = id else {
            return Ok((None, session));
        };
        let event_stream = response
            .headers
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .is_some_and(|value| value.starts_with("text/event-stream"));
        let reply = if event_stream {
            from_events(&response.body, id)
        } else {
            from_json(&response.body, id)
        }
        .ok_or_else(|| Refusal::Failed(Failure::provider("server sent no response".into())))?;
        if let Some(error) = reply.get("error") {
            let message = error
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or("unknown error");
            return Err(Refusal::Failed(Failure::provider(format!(
                "server error: {message}"
            ))));
        }
        Ok((reply.get("result").cloned(), session))
    }
}

enum Refusal {
    Expired,
    Failed(Failure),
}

impl From<Refusal> for Failure {
    fn from(refusal: Refusal) -> Self {
        match refusal {
            Refusal::Expired => Failure::provider("server session expired".into()),
            Refusal::Failed(failure) => failure,
        }
    }
}

#[cfg(test)]
impl McpGate {
    /// Test-only: plain http to a local server, answered through `NetworkGate::local`.
    pub(crate) fn local(document: &Value, ips: Vec<std::net::IpAddr>) -> Result<Self, AgentError> {
        Self::local_for("run_a", document, ips)
    }

    pub(crate) fn local_for(
        run_id: &str,
        document: &Value,
        ips: Vec<std::net::IpAddr>,
    ) -> Result<Self, AgentError> {
        let gate = move |_: &str, url: &Url| {
            let rule = json!({ "protocol": url.scheme(), "host": url.host_str() });
            NetworkGate::local(&json!({ "allow": [rule] }), ips.clone())
        };
        Self::build(run_id, Some(document), Box::new(gate))
    }

    pub(crate) fn secret_names(&self) -> Vec<String> {
        self.secrets
            .lock()
            .expect("secrets")
            .keys()
            .cloned()
            .collect()
    }

    pub(crate) fn credential_value(&self, name: &str) -> Option<String> {
        let credentials = self.credentials.lock().expect("credentials");
        credentials
            .get(name)
            .map(|credential| credential.value.clone())
    }
}

/// The tools one registry server lists, asked for the policy editor outside any Run.
pub async fn server_tools(
    server: Value,
    credential: Option<String>,
    unsecured: Arc<Unsecured>,
) -> Result<Vec<Value>, AgentError> {
    let name = server
        .get("name")
        .and_then(Value::as_str)
        .ok_or_else(|| invalid("the server has no name"))?
        .to_owned();
    let document = json!({
        "servers": [server],
        "rules": [{"server": name, "tool": "*", "effect": "allow"}],
    });
    let gate = McpGate::reaching(audit::NO_RUN, Some(&document), unsecured)?;
    let policy = gate.policy();
    let upstream = policy
        .server(&name)
        .ok_or_else(|| invalid("the server could not be reached"))?;
    if let (Some(held), Some(value)) = (upstream.credential.clone(), credential) {
        let expires_at = now() + CALL_TIMEOUT.as_secs() * 2;
        gate.lend(&held, RunCredential { value, expires_at });
    }
    let listed = gate.list_tools(&policy, upstream).await;
    gate.close();
    let prefix = format!("{name}__");
    let tools = listed.map_err(|failure| AgentError::Runtime(failure.reason))?;
    Ok(tools
        .iter()
        .filter_map(|tool| {
            let full = tool.get("name")?.as_str()?;
            let description = tool.get("description").and_then(Value::as_str);
            Some(json!({
                "name": full.strip_prefix(&prefix)?,
                "description": description.unwrap_or_default(),
            }))
        })
        .collect())
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(u64::MAX, |elapsed| elapsed.as_secs())
}

fn from_json(body: &[u8], id: u64) -> Option<Value> {
    let value: Value = serde_json::from_slice(body).ok()?;
    let candidates = match value {
        Value::Array(items) => items,
        single => vec![single],
    };
    candidates.into_iter().find(|reply| answers(reply, id))
}

fn from_events(body: &[u8], id: u64) -> Option<Value> {
    let text = std::str::from_utf8(body).ok()?.replace("\r\n", "\n");
    text.split("\n\n").find_map(|event| {
        let data: Vec<&str> = event
            .lines()
            .filter_map(|line| line.strip_prefix("data:"))
            .map(|line| line.strip_prefix(' ').unwrap_or(line))
            .collect();
        serde_json::from_str::<Value>(&data.join("\n"))
            .ok()
            .filter(|reply| answers(reply, id))
    })
}

fn answers(reply: &Value, id: u64) -> bool {
    reply.get("id") == Some(&json!(id))
        && (reply.get("result").is_some() || reply.get("error").is_some())
}

/// https to the url's host only, or plain http to its literal address when this runner allows it.
pub fn gate_for(
    run_id: &str,
    url: &Url,
    unsecured: &Arc<Unsecured>,
) -> Result<NetworkGate, AgentError> {
    match url.scheme() {
        "https" => {
            let host = url.host_str().unwrap_or_default();
            let policy = json!({ "allow": [{ "protocol": "https", "host": host }] });
            NetworkGate::from_snapshot(run_id, Some(&policy))
        }
        _ => NetworkGate::unsecured(run_id, url, Arc::clone(unsecured)),
    }
}

pub fn redact(value: &mut Value, secret: &str) {
    match value {
        Value::String(text) if text.contains(secret) => *text = text.replace(secret, REDACTED),
        Value::Array(items) => items.iter_mut().for_each(|item| redact(item, secret)),
        Value::Object(fields) => {
            *fields = std::mem::take(fields)
                .into_iter()
                .map(|(key, mut item)| {
                    redact(&mut item, secret);
                    (key.replace(secret, REDACTED), item)
                })
                .collect();
        }
        _ => {}
    }
}

fn gate_reason(err: AgentError) -> String {
    match err {
        AgentError::Runtime(reason) => reason,
        _ => "gate failure".into(),
    }
}

fn invalid(reason: &str) -> AgentError {
    AgentError::Runtime(format!("invalid mcp policy: {reason}"))
}

#[cfg(test)]
mod redaction {
    use serde_json::json;

    use super::*;

    #[test]
    fn a_secret_is_redacted_in_keys_too() {
        let mut value = json!({"k-key-1": ["key-1"], "plain": "x key-1 y", "n": {"key-1": 1}});

        redact(&mut value, "key-1");

        assert!(!value.to_string().contains("key-1"), "{value}");
    }
}
