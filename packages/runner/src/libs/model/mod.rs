//! The model gateway a guest reaches over vsock: plain HTTP in, the provider's HTTPS out.
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex};

use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::Semaphore;

use reqwest::header::{HeaderMap, HeaderName, HeaderValue, AUTHORIZATION, CONTENT_TYPE};
use reqwest::{Method, Response, Url};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::libs::api::RunCredential;
use crate::libs::audit;
use crate::libs::error::{unparsed, AgentError};
use crate::libs::network::{GateRequest, NetworkGate};

mod http;
mod shape;
pub use http::serve;
use shape::ProviderTool;

const WINDOW: Duration = Duration::from_secs(60);
const REDACTED: &[u8] = b"<redacted>";
const MAX_ANSWER: usize = 64 * 1024 * 1024;
const MAX_USAGE_LINE: usize = 1024 * 1024;
const MAX_QUERY: usize = 256;
const MAX_MODEL: usize = 128;
const GATEWAY: &str = "naos";
const UNKNOWN: &str = "unknown";
const FORWARDED: &[&str] = &[
    "content-type",
    "accept",
    "anthropic-version",
    "anthropic-beta",
    // Codex sets it when it sends its tools as additional_tools.
    "x-openai-internal-codex-responses-lite",
];
const GOOGLE_FORWARDED: &[&str] = &["content-type", "accept"];
const RETURNED: &[&str] = &["content-type", "request-id", "x-request-id"];
const CHAT: &str = "/v1/chat/completions";
const MODELS: &str = "/v1/models";
const MESSAGES: &str = "/v1/messages";
const RESPONSES: &str = "/v1/responses";
const GOOGLE: &str = "/v1beta/";
const SUBSCRIPTION_HOST: &str = "api.anthropic.com";
const GOOGLE_MODELS: &str = "/v1beta/models/";
const GOOGLE_CALLS: &[&str] = &["countTokens", "generateContent", "streamGenerateContent"];
const STREAM_CALL: &str = "streamGenerateContent";

const IMPLICIT_RESERVE: u64 = 4096;
const MAX_CONNECTIONS: usize = 8;
const READ_DEADLINE: Duration = Duration::from_secs(30);
const LIMITS: &[&str] = &["max_completion_tokens", "max_output_tokens", "max_tokens"];
const BUDGET_SPENT: &str = "the Run's token budget is spent";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Dialect {
    Openai,
    Anthropic,
    Gemini,
}

impl Dialect {
    /// Gemini is spoken to in the OpenAI format, under a base that carries its own version.
    fn wire(self) -> Dialect {
        match self {
            Dialect::Gemini => Dialect::Openai,
            other => other,
        }
    }
}

/// A call of Google's own API, `/v1beta/models/MODEL:CALL`: its model and its call.
fn google_call(path: &str) -> Option<(&str, &str)> {
    let (model, call) = path.strip_prefix(GOOGLE_MODELS)?.rsplit_once(':')?;
    GOOGLE_CALLS.contains(&call).then_some((model, call))
}

/// The dialect a client of `path` reads its errors in.
fn dialect_of(path: &str) -> Dialect {
    if path == MESSAGES {
        Dialect::Anthropic
    } else if path.starts_with(GOOGLE) {
        Dialect::Gemini
    } else {
        Dialect::Openai
    }
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct PolicyDoc {
    providers: Vec<Value>,
    max_input_tokens: u64,
    max_output_tokens: u64,
    // The start model of each agent orders the session's models; the gateway serves them all.
    #[serde(default, rename = "start")]
    _start: BTreeMap<String, String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ProviderDoc {
    name: String,
    api: Dialect,
    url: String,
    credential: String,
    models: Vec<String>,
    timeout_seconds: u64,
    max_requests_per_minute: u32,
    #[serde(default)]
    provider_tools: Vec<ProviderTool>,
    #[serde(default)]
    subscription: bool,
}

#[derive(Debug)]
struct Provider {
    source: Value,
    name: String,
    api: Dialect,
    url: String,
    credential: String,
    models: BTreeSet<String>,
    timeout: Duration,
    max_requests: u32,
    provider_tools: Vec<ProviderTool>,
    subscription: bool,
    window: Mutex<(Instant, u32)>,
    network: NetworkGate,
}

impl Provider {
    /// Google serves its own API above the openai one: `.../v1beta/openai` gives `.../v1beta`.
    fn google_base(&self) -> &str {
        self.url.strip_suffix("/openai").unwrap_or(&self.url)
    }

    /// A url that ends in its own version, such as `/v4` or `/v1beta`, takes the path without
    /// `/v1`; so does every gemini url, which ends in `/openai`.
    fn upstream(&self, path: &str) -> String {
        let last = self.url.rsplit('/').next().unwrap_or_default();
        let versioned = last.strip_prefix('v').is_some_and(|rest| {
            rest.starts_with(|c: char| c.is_ascii_digit())
                && rest
                    .bytes()
                    .all(|b| b.is_ascii_digit() || b.is_ascii_lowercase())
        });
        let path = match versioned || self.api == Dialect::Gemini {
            true => path.strip_prefix("/v1").unwrap_or(path),
            false => path,
        };
        format!("{}{path}", self.url)
    }

    fn spend(&self) -> bool {
        let mut window = self.window.lock().expect("window");
        let now = Instant::now();
        if now.duration_since(window.0) >= WINDOW {
            *window = (now, 0);
        }
        if window.1 >= self.max_requests {
            return false;
        }
        window.1 += 1;
        true
    }
}

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct Usage {
    pub input: u64,
    pub output: u64,
}

impl Usage {
    fn max(self, other: Usage) -> Usage {
        Usage {
            input: self.input.max(other.input),
            output: self.output.max(other.output),
        }
    }
}

/// What a Run spent and what its calls in flight hold, under one lock so parallel calls see each other.
#[derive(Debug, Default)]
struct Ledger {
    spent: Usage,
    reserved: Usage,
}

/// One call's hold on the budget. Dropped unbooked, as when the guest leaves mid-call, it books
/// everything it held: the provider may bill a call nobody read.
#[derive(Debug)]
struct Hold {
    ledger: Arc<Mutex<Ledger>>,
    held: Mutex<Option<Usage>>,
}

impl Hold {
    fn held(&self) -> Usage {
        self.held.lock().expect("hold").unwrap_or_default()
    }

    fn book(&self, used: Usage) {
        let Some(held) = self.held.lock().expect("hold").take() else {
            return;
        };
        let mut ledger = self.ledger.lock().expect("ledger");
        ledger.reserved.input = ledger.reserved.input.saturating_sub(held.input);
        ledger.reserved.output = ledger.reserved.output.saturating_sub(held.output);
        ledger.spent.input = ledger.spent.input.saturating_add(used.input);
        ledger.spent.output = ledger.spent.output.saturating_add(used.output);
    }
}

impl Drop for Hold {
    fn drop(&mut self) {
        let held = self.held.get_mut().map_or(None, |held| *held);
        if let Some(held) = held {
            self.book(held);
        }
    }
}

/// One request as the guest sent it, after framing.
#[derive(Debug)]
pub struct Request {
    pub method: String,
    pub path: String,
    pub query: Option<String>,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

/// What the gate answers: a body it built itself, or the provider's answer to relay.
pub enum Reply {
    Local { status: u16, body: Vec<u8> },
    Relay(Box<Relay>),
}

/// A provider answer in flight; every chunk handed out is already redacted.
pub struct Relay {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    response: Response,
    redactor: Redactor,
    meter: Meter,
    call: Call,
    event_stream: bool,
    read: usize,
    done: bool,
    hold: Hold,
}

struct Call {
    provider: String,
    model: String,
    dialect: Dialect,
    responses: bool,
    started: Instant,
}

impl Relay {
    /// The next redacted bytes, `None` once the answer is complete.
    pub async fn chunk(&mut self) -> Result<Option<Vec<u8>>, String> {
        match self.response.chunk().await {
            Ok(Some(chunk)) => {
                self.read += chunk.len();
                if self.read > MAX_ANSWER {
                    return Err("provider answer too large".into());
                }
                self.meter.feed(&chunk);
                Ok(Some(self.redactor.feed(&chunk)))
            }
            Ok(None) if self.done => Ok(None),
            Ok(None) => {
                self.done = true;
                Ok(Some(self.redactor.finish()).filter(|rest| !rest.is_empty()))
            }
            Err(err) if err.is_timeout() => Err("provider timed out".into()),
            Err(_) => Err("provider answer failed".into()),
        }
    }

    /// An error in the dialect's stream shape, so a client reading events sees why the stream ended.
    pub fn stream_error(&mut self, message: &str) -> Option<Vec<u8>> {
        if !self.event_stream {
            return None;
        }
        // What the redactor still holds goes out first, and a cut inside an event is closed.
        let mut bytes = self.redactor.finish();
        bytes.extend_from_slice(b"\n\n");
        let body = error_body(self.call.dialect, 502, message);
        bytes.extend_from_slice(&match (self.call.dialect, self.call.responses) {
            (Dialect::Anthropic, _) => format!("event: error\ndata: {body}\n\n").into_bytes(),
            (_, true) => {
                let event = json!({ "type": "error", "code": "server_error", "message": message });
                format!("event: error\ndata: {event}\n\n").into_bytes()
            }
            _ => format!("data: {body}\n\n").into_bytes(),
        });
        Some(bytes)
    }
}

type Connect<'a> = &'a dyn Fn(&str, &Value) -> Result<NetworkGate, AgentError>;

/// One model policy as the gate holds it: the providers it serves and the Run's token budget.
#[derive(Debug, Default)]
struct Policy {
    document: Option<Value>,
    providers: Vec<Arc<Provider>>,
    budget: Usage,
}

impl Policy {
    /// A provider the document names unchanged is taken over from `kept` with its rate window.
    fn parse(
        run_id: &str,
        document: Option<&Value>,
        scheme: &str,
        gate: Connect<'_>,
        kept: &[Arc<Provider>],
    ) -> Result<Self, AgentError> {
        let Some(value) = document else {
            return Ok(Self::default());
        };
        let doc: PolicyDoc =
            serde_json::from_value(value.clone()).map_err(|err| invalid(unparsed(&err)))?;
        let mut providers: Vec<Arc<Provider>> = Vec::new();
        for source in doc.providers {
            let provider: ProviderDoc =
                serde_json::from_value(source.clone()).map_err(|err| invalid(unparsed(&err)))?;
            let url = Url::parse(&provider.url)
                .map_err(|err| invalid(&format!("{}: {err}", provider.name)))?;
            let host = url
                .host_str()
                .filter(|_| {
                    url.scheme() == scheme && url.username().is_empty() && url.password().is_none()
                })
                .ok_or_else(|| {
                    invalid(&format!("{} must be reached over {scheme}", provider.name))
                })?;
            if provider.subscription
                && (provider.api != Dialect::Anthropic || host != SUBSCRIPTION_HOST)
            {
                return Err(invalid(&format!(
                    "{} is a subscription, which only an anthropic provider at {SUBSCRIPTION_HOST} can be",
                    provider.name
                )));
            }
            if provider.models.is_empty()
                || provider.timeout_seconds == 0
                || provider.max_requests_per_minute == 0
                || providers
                    .iter()
                    .any(|other| provider.models.iter().any(|m| other.models.contains(m)))
            {
                return Err(invalid(&format!(
                    "provider {:?} is malformed",
                    provider.name
                )));
            }
            if let Some(same) = kept.iter().find(|old| old.source == source) {
                providers.push(Arc::clone(same));
                continue;
            }
            let network = gate(
                run_id,
                &json!({ "allow": [{ "protocol": scheme, "host": host }] }),
            )?;
            providers.push(Arc::new(Provider {
                source,
                name: provider.name,
                api: provider.api,
                url: provider.url.trim_end_matches('/').to_owned(),
                credential: provider.credential,
                models: provider.models.into_iter().collect(),
                timeout: Duration::from_secs(provider.timeout_seconds),
                max_requests: provider.max_requests_per_minute,
                provider_tools: provider.provider_tools,
                subscription: provider.subscription,
                window: Mutex::new((Instant::now(), 0)),
                network,
            }));
        }
        Ok(Self {
            document: Some(value.clone()),
            providers,
            budget: Usage {
                input: doc.max_input_tokens,
                output: doc.max_output_tokens,
            },
        })
    }

    fn credentials(&self) -> BTreeSet<&str> {
        self.providers
            .iter()
            .map(|provider| provider.credential.as_str())
            .collect()
    }
}

/// The providers of one Run, its token budget and the credentials the API last issued for it;
/// the policy can be replaced under a running VM, what the Run spent cannot.
#[derive(Debug)]
pub struct ModelGate {
    run_id: String,
    policy: Mutex<Arc<Policy>>,
    ledger: Arc<Mutex<Ledger>>,
    credentials: Mutex<BTreeMap<String, RunCredential>>,
    connections: Semaphore,
    read_deadline: Duration,
}

impl ModelGate {
    pub fn from_snapshot(run_id: &str, document: Option<&Value>) -> Result<Self, AgentError> {
        Self::build(run_id, document, "https", &gate)
    }

    fn build(
        run_id: &str,
        document: Option<&Value>,
        scheme: &str,
        gate: Connect<'_>,
    ) -> Result<Self, AgentError> {
        Ok(Self {
            run_id: run_id.to_owned(),
            policy: Mutex::new(Arc::new(Policy::parse(
                run_id,
                document,
                scheme,
                gate,
                &[],
            )?)),
            ledger: Arc::default(),
            credentials: Mutex::new(BTreeMap::new()),
            connections: Semaphore::new(MAX_CONNECTIONS),
            read_deadline: READ_DEADLINE,
        })
    }

    fn policy(&self) -> Arc<Policy> {
        Arc::clone(&self.policy.lock().expect("policy"))
    }

    /// Swaps in a changed document between requests; one that cannot be read grants nothing.
    pub fn replace(&self, document: Option<&Value>) {
        self.swap(document, "https", &gate);
    }

    fn swap(&self, document: Option<&Value>, scheme: &str, gate: Connect<'_>) {
        let current = self.policy();
        if current.document.as_ref() == document {
            return;
        }
        let next = match Policy::parse(&self.run_id, document, scheme, gate, &current.providers) {
            Ok(next) => {
                audit::model_policy_configured(&self.run_id);
                next
            }
            Err(err) => {
                tracing::warn!(run_id = %self.run_id, error = %err, "the new model policy grants nothing");
                Policy {
                    document: document.cloned(),
                    ..Policy::default()
                }
            }
        };
        let names = next.credentials();
        self.credentials
            .lock()
            .expect("credentials")
            .retain(|name, _| names.contains(name.as_str()));
        *self.policy.lock().expect("policy") = Arc::new(next);
    }

    /// Keeps only the credentials of this gate's providers; the MCP gate holds its own.
    pub fn refresh(&self, credentials: &BTreeMap<String, RunCredential>) {
        let policy = self.policy();
        let names = policy.credentials();
        *self.credentials.lock().expect("credentials") = credentials
            .iter()
            .filter(|(name, _)| names.contains(name.as_str()))
            .map(|(name, credential)| (name.clone(), credential.clone()))
            .collect();
    }

    #[cfg(test)]
    pub fn spent(&self) -> Usage {
        self.ledger.lock().expect("ledger").spent
    }

    #[cfg(test)]
    pub fn reserved(&self) -> Usage {
        self.ledger.lock().expect("ledger").reserved
    }

    /// Routes one request; a refusal is answered here and audited, a forwarded call is audited by `finish`.
    pub async fn handle(&self, request: Request) -> Reply {
        let started = Instant::now();
        let dialect = dialect_of(&request.path);
        let listing = request.method == "GET" && request.path == MODELS;
        let forwarded = request.method == "POST"
            && (matches!(request.path.as_str(), CHAT | MESSAGES | RESPONSES)
                || google_call(&request.path).is_some());
        match (listing, forwarded) {
            (true, _) => {
                self.audit(GATEWAY, "none", Usage::default(), started, "allow", "none");
                Reply::Local {
                    status: 200,
                    body: self.listing(),
                }
            }
            (_, true) => match self.forward(request, dialect).await {
                Ok(relay) => Reply::Relay(Box::new(relay)),
                Err(refusal) => {
                    self.audit(
                        &refusal.provider,
                        &refusal.model,
                        Usage::default(),
                        started,
                        "deny",
                        refusal.category,
                    );
                    Reply::Local {
                        status: refusal.status,
                        body: error_body(dialect, refusal.status, &refusal.message).into_bytes(),
                    }
                }
            },
            _ => {
                self.audit(
                    UNKNOWN,
                    "none",
                    Usage::default(),
                    started,
                    "deny",
                    "invalid",
                );
                Reply::Local {
                    status: 404,
                    body: error_body(dialect, 404, "not found").into_bytes(),
                }
            }
        }
    }

    /// A malformed request never reaches `handle`; the framing layer answers it in the dialect of its path.
    pub fn refuse(&self, path: &str, status: u16, message: &str) -> Vec<u8> {
        let dialect = dialect_of(path);
        audit::model_rejected(&self.run_id, message);
        error_body(dialect, status, message).into_bytes()
    }

    /// Checked once the head is read, so a body the budget could never take is not buffered.
    fn admits(&self, length: usize) -> Result<(), (u16, &'static str)> {
        let budget = self.policy().budget;
        let ledger = self.ledger.lock().expect("ledger");
        let estimate = u64::try_from(length.div_ceil(4)).unwrap_or(u64::MAX);
        let input = ledger.spent.input.saturating_add(ledger.reserved.input);
        let output = ledger.spent.output.saturating_add(ledger.reserved.output);
        if output >= budget.output || input.saturating_add(estimate) > budget.input {
            return Err((429, BUDGET_SPENT));
        }
        Ok(())
    }

    /// The guest closed the connection before the provider answered, so the call was dropped.
    pub fn abandoned(&self) {
        audit::model_call(&self.run_id, UNKNOWN, "none", 0, 0, "allow", 0, "aborted");
    }

    /// Books what the provider reported against the Run and writes the call's audit line.
    pub fn finish(&self, relay: &Relay, outcome: Result<(), &str>) {
        let usage = relay.meter.usage();
        // A stream left early has not reported its usage yet, so it books at least what it held.
        let booked = if outcome == Err("aborted") {
            usage.max(relay.hold.held())
        } else {
            usage
        };
        relay.hold.book(booked);
        let (decision, category) = match (outcome, relay.status) {
            (Err("aborted"), _) => ("allow", "aborted"),
            (Err(reason), _) if reason.contains("timed out") => ("deny", "timeout"),
            (Err(_), _) => ("deny", "provider"),
            (Ok(()), 200..=299) => ("allow", "none"),
            (Ok(()), 401 | 403) => ("deny", "credential"),
            (Ok(()), 429) => ("deny", "rate"),
            (Ok(()), _) => ("deny", "provider"),
        };
        self.audit(
            &relay.call.provider,
            &relay.call.model,
            usage,
            relay.call.started,
            decision,
            category,
        );
    }

    fn listing(&self) -> Vec<u8> {
        let data: Vec<Value> = self
            .policy()
            .providers
            .iter()
            .filter(|provider| provider.api.wire() == Dialect::Openai)
            .flat_map(|provider| {
                provider.models.iter().map(|model| {
                    json!({ "id": model, "object": "model", "created": 0, "owned_by": provider.name })
                })
            })
            .collect();
        json!({ "object": "list", "data": data })
            .to_string()
            .into_bytes()
    }

    async fn forward(&self, request: Request, dialect: Dialect) -> Result<Relay, Refusal> {
        let mut body: Value = serde_json::from_slice(&request.body)
            .ok()
            .filter(Value::is_object)
            .ok_or_else(|| Refusal::invalid(400, "body must be a JSON object"))?;
        let google = google_call(&request.path);
        let model = match google {
            Some((model, _)) => model,
            None => body
                .get("model")
                .and_then(Value::as_str)
                .ok_or_else(|| Refusal::invalid(400, "body has no model"))?,
        }
        .to_owned();
        let named = model_name(&model);
        let responses = request.path == RESPONSES;
        let policy = self.policy();
        // Gemini speaks the openai wire but has no Responses API, so that path wants openai.
        let provider = policy
            .providers
            .iter()
            .find(|provider| {
                let api = if responses || google.is_some() {
                    provider.api
                } else {
                    provider.api.wire()
                };
                api == dialect && provider.models.contains(&model)
            })
            .ok_or_else(|| Refusal {
                status: 404,
                message: format!("model {named} is not served here"),
                category: "denied",
                provider: UNKNOWN.into(),
                model: named.clone(),
            })?;
        let refuse = |status: u16, message: &str, category: &'static str| Refusal {
            status,
            message: message.to_owned(),
            category,
            provider: provider.name.clone(),
            model: model.clone(),
        };
        let query = request.query.as_deref();
        // A stream of Google's needs alt=sse: without it the answer is one JSON array.
        let query_allowed = match google {
            Some((_, STREAM_CALL)) => query == Some("alt=sse"),
            Some(_) => query.is_none(),
            None => {
                query.is_none_or(|query| query.len() <= MAX_QUERY && query.bytes().all(query_byte))
            }
        };
        if !query_allowed {
            return Err(refuse(400, "query is not allowed", "invalid"));
        }
        shape::check(&request.path, &body, &provider.provider_tools)
            .map_err(|message| refuse(400, &message, "feature"))?;
        {
            let ledger = self.ledger.lock().expect("ledger");
            let input = ledger.spent.input.saturating_add(ledger.reserved.input);
            let output = ledger.spent.output.saturating_add(ledger.reserved.output);
            if input >= policy.budget.input || output >= policy.budget.output {
                return Err(refuse(429, BUDGET_SPENT, "budget"));
            }
        }
        if !provider.spend() {
            return Err(refuse(429, "rate limit", "rate"));
        }
        let secret = self
            .secret(&provider.credential)
            .map_err(|reason| refuse(502, reason, "credential"))?;
        // The guest logs in with the subscription's token itself; any other value goes nowhere.
        if provider.subscription && !holds_token(&request.headers, &secret) {
            return Err(refuse(
                401,
                "the token is not the subscription's",
                "credential",
            ));
        }

        let estimate = u64::try_from(request.body.len().div_ceil(4)).unwrap_or(u64::MAX);
        let hold = self
            .reserve(&mut body, &request.path, estimate, policy.budget)
            .map_err(|(status, message, category)| refuse(status, message, category))?;
        let stream = body.get("stream") == Some(&Value::Bool(true));
        // Without it an OpenAI stream carries no usage, and the budget could not be booked.
        if request.path == CHAT && stream {
            if !body.get("stream_options").is_some_and(Value::is_object) {
                body["stream_options"] = json!({});
            }
            body["stream_options"]["include_usage"] = json!(true);
        }
        let forwarded = body.to_string().into_bytes();
        let mut headers = HeaderMap::new();
        let forwarded_headers = match dialect {
            Dialect::Gemini => GOOGLE_FORWARDED,
            _ => FORWARDED,
        };
        for (name, value) in &request.headers {
            let name = name.to_ascii_lowercase();
            if !forwarded_headers.contains(&name.as_str()) {
                continue;
            }
            if let (Ok(name), Ok(value)) = (
                HeaderName::from_bytes(name.as_bytes()),
                HeaderValue::from_str(value),
            ) {
                headers.insert(name, value);
            }
        }
        headers
            .entry(CONTENT_TYPE)
            .or_insert(HeaderValue::from_static("application/json"));
        let (key, value) = match dialect {
            Dialect::Anthropic if provider.subscription => {
                (AUTHORIZATION, format!("Bearer {secret}"))
            }
            Dialect::Anthropic => (HeaderName::from_static("x-api-key"), secret.clone()),
            Dialect::Gemini => (HeaderName::from_static("x-goog-api-key"), secret.clone()),
            Dialect::Openai => (AUTHORIZATION, format!("Bearer {secret}")),
        };
        let mut value = HeaderValue::from_str(&value)
            .map_err(|_| refuse(502, "credential is malformed", "credential"))?;
        value.set_sensitive(true);
        headers.insert(key, value);

        let mut url = match google {
            Some((model, call)) => format!("{}/models/{model}:{call}", provider.google_base()),
            None => provider.upstream(&request.path),
        };
        if let Some(query) = &request.query {
            url = format!("{url}?{query}");
        }
        let started = Instant::now();
        let response = provider
            .network
            .open(
                GateRequest {
                    method: Method::POST,
                    url,
                    headers,
                    body: Some(forwarded),
                    grant: None,
                },
                provider.timeout,
            )
            .await
            .map_err(|err| match err.to_string() {
                reason if reason.contains("timed out") => {
                    refuse(504, "provider timed out", "timeout")
                }
                reason if reason.contains("network deny") && !reason.contains("request_failed") => {
                    refuse(502, "provider refused by the network gate", "denied")
                }
                _ => refuse(502, "provider unreachable", "provider"),
            })
            .inspect_err(|_| hold.book(Usage::default()))?;
        let status = response.status();
        let returned: Vec<(String, String)> = response
            .headers()
            .iter()
            .filter(|(name, _)| RETURNED.contains(&name.as_str()))
            .filter_map(|(name, value)| {
                value.to_str().ok().map(|value| {
                    let value = replace(value.as_bytes(), secret.as_bytes());
                    (
                        name.as_str().to_owned(),
                        String::from_utf8_lossy(&value).into_owned(),
                    )
                })
            })
            .collect();
        let event_stream = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .is_some_and(|value| value.starts_with("text/event-stream"));
        Ok(Relay {
            status: status.as_u16(),
            headers: returned,
            response,
            redactor: Redactor::new(secret.into_bytes()),
            meter: Meter::new(event_stream),
            call: Call {
                provider: provider.name.clone(),
                model,
                dialect,
                responses,
                started,
            },
            event_stream,
            read: 0,
            done: false,
            hold,
        })
    }

    /// Holds an input estimate and the output ceiling against the budget until the call is booked.
    /// Every limit field the API reads is cut to what is left; one it does not read is refused.
    fn reserve(
        &self,
        body: &mut Value,
        path: &str,
        input: u64,
        budget: Usage,
    ) -> Result<Hold, (u16, &'static str, &'static str)> {
        let read: &[&str] = match path {
            MESSAGES => &["max_tokens"],
            RESPONSES => &["max_output_tokens"],
            _ => &["max_completion_tokens", "max_tokens"],
        };
        let tokens = |value: &Value| {
            value
                .as_u64()
                .ok_or((400, "token limit must be an unsigned integer", "invalid"))
        };
        let mut wanted = Vec::new();
        if google_call(path).is_some() {
            let pointer = "/generationConfig/maxOutputTokens";
            if let Some(value) = body.pointer(pointer).filter(|value| !value.is_null()) {
                wanted.push((pointer.to_owned(), tokens(value)?));
            }
        } else {
            for name in LIMITS {
                let Some(value) = body.get(*name) else {
                    continue;
                };
                if !read.contains(name) {
                    return Err((400, "token limit field not used by this API", "invalid"));
                }
                wanted.push((format!("/{name}"), tokens(value)?));
            }
        }
        let mut ledger = self.ledger.lock().expect("ledger");
        let left =
            |budget: u64, spent: u64, held: u64| budget.saturating_sub(spent).saturating_sub(held);
        let output_left = left(budget.output, ledger.spent.output, ledger.reserved.output);
        let input_left = left(budget.input, ledger.spent.input, ledger.reserved.input);
        if output_left == 0 || input > input_left {
            return Err((429, BUDGET_SPENT, "budget"));
        }
        let mut ceiling = 0;
        for (pointer, tokens) in &wanted {
            let held = (*tokens).min(output_left);
            if let Some(limit) = body.pointer_mut(pointer) {
                *limit = json!(held);
            }
            ceiling = ceiling.max(held);
        }
        if wanted.is_empty() {
            ceiling = IMPLICIT_RESERVE.min(output_left);
        }
        ledger.reserved.input += input;
        ledger.reserved.output += ceiling;
        Ok(Hold {
            ledger: Arc::clone(&self.ledger),
            held: Mutex::new(Some(Usage {
                input,
                output: ceiling,
            })),
        })
    }

    fn secret(&self, name: &str) -> Result<String, &'static str> {
        let credentials = self.credentials.lock().expect("credentials");
        let credential = credentials.get(name).ok_or("credential unavailable")?;
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(u64::MAX, |elapsed| elapsed.as_secs());
        if credential.expires_at <= now {
            return Err("credential expired");
        }
        // A pasted value often ends in a newline, which no header may carry.
        Ok(credential.value.trim().to_owned())
    }

    fn audit(
        &self,
        provider: &str,
        model: &str,
        usage: Usage,
        started: Instant,
        decision: &str,
        category: &str,
    ) {
        let duration_ms = u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX);
        audit::model_call(
            &self.run_id,
            provider,
            model,
            usage.input,
            usage.output,
            decision,
            duration_ms,
            category,
        );
    }
}

#[cfg(feature = "smoke-stubs")]
fn gate(run_id: &str, policy: &Value) -> Result<NetworkGate, AgentError> {
    let roots = match std::env::var_os("NAOS_AGENT_SMOKE_CA_FILE") {
        Some(path) => {
            let pem = std::fs::read(path)?;
            reqwest::Certificate::from_pem_bundle(&pem)
                .map_err(|err| invalid(&format!("smoke ca: {err}")))?
        }
        None => Vec::new(),
    };
    NetworkGate::stub(
        run_id,
        policy,
        vec![std::net::IpAddr::from([127, 0, 0, 1])],
        roots,
    )
}

#[cfg(not(feature = "smoke-stubs"))]
fn gate(run_id: &str, policy: &Value) -> Result<NetworkGate, AgentError> {
    NetworkGate::from_snapshot(run_id, Some(policy))
}

#[cfg(test)]
impl ModelGate {
    /// Test-only: plain http to a local server, answered through `NetworkGate::local`.
    pub(crate) fn local(document: &Value, ips: Vec<std::net::IpAddr>) -> Result<Self, AgentError> {
        Self::build("run_a", Some(document), "http", &|_, policy| {
            NetworkGate::local(policy, ips.clone())
        })
    }

    pub(crate) fn replace_local(&self, document: &Value, ips: Vec<std::net::IpAddr>) {
        self.swap(Some(document), "http", &|_, policy| {
            NetworkGate::local(policy, ips.clone())
        });
    }

    pub(crate) fn set_read_deadline(&mut self, deadline: Duration) {
        self.read_deadline = deadline;
    }

    pub(crate) fn served(&self) -> Vec<String> {
        self.policy()
            .providers
            .iter()
            .flat_map(|provider| provider.models.iter().cloned())
            .collect()
    }

    pub(crate) fn holds(&self, credential: &str) -> bool {
        self.credentials
            .lock()
            .expect("credentials")
            .contains_key(credential)
    }
}

struct Refusal {
    status: u16,
    message: String,
    category: &'static str,
    provider: String,
    model: String,
}

impl Refusal {
    fn invalid(status: u16, message: &str) -> Self {
        Self {
            status,
            message: message.to_owned(),
            category: "invalid",
            provider: UNKNOWN.into(),
            model: "none".into(),
        }
    }
}

/// The error body a client of that dialect expects for `status`.
pub fn error_body(dialect: Dialect, status: u16, message: &str) -> String {
    let kind = match (dialect, status) {
        (Dialect::Anthropic, 401) => "authentication_error",
        (Dialect::Anthropic, 404) => "not_found_error",
        (Dialect::Anthropic, 413) => "request_too_large",
        (Dialect::Anthropic, 429) => "rate_limit_error",
        (Dialect::Anthropic, 400..=499) => "invalid_request_error",
        (Dialect::Anthropic, _) => "api_error",
        (_, 429) => "rate_limit_exceeded",
        (_, 400..=499) => "invalid_request_error",
        _ => "server_error",
    };
    match dialect {
        Dialect::Anthropic => {
            json!({ "type": "error", "error": { "type": kind, "message": message } }).to_string()
        }
        Dialect::Gemini => {
            let status_name = match status {
                401 => "UNAUTHENTICATED",
                403 => "PERMISSION_DENIED",
                404 => "NOT_FOUND",
                408 | 504 => "DEADLINE_EXCEEDED",
                429 => "RESOURCE_EXHAUSTED",
                400..=499 => "INVALID_ARGUMENT",
                502 | 503 => "UNAVAILABLE",
                _ => "INTERNAL",
            };
            json!({ "error": { "code": status, "message": message, "status": status_name } })
                .to_string()
        }
        Dialect::Openai => {
            let code = if status == 404 {
                json!("model_not_found")
            } else {
                Value::Null
            };
            json!({ "error": { "message": message, "type": kind, "code": code } }).to_string()
        }
    }
}

/// Compares every byte whatever the first difference, so the time taken tells nothing of the token.
fn holds_token(headers: &[(String, String)], secret: &str) -> bool {
    let expected = format!("Bearer {secret}");
    let mut found = headers
        .iter()
        .filter(|(name, _)| name.eq_ignore_ascii_case("authorization"));
    let (Some((_, value)), None) = (found.next(), found.next()) else {
        return false;
    };
    value.len() == expected.len()
        && value
            .bytes()
            .zip(expected.bytes())
            .fold(0u8, |differ, (a, b)| differ | (a ^ b))
            == 0
}

fn model_name(raw: &str) -> String {
    let valid = !raw.is_empty()
        && raw.len() <= MAX_MODEL
        && raw.bytes().enumerate().all(|(at, b)| {
            b.is_ascii_alphanumeric()
                || (at > 0 && matches!(b, b'.' | b'_' | b':' | b'/' | b'@' | b'-'))
        });
    if valid {
        raw.to_owned()
    } else {
        "invalid".into()
    }
}

fn query_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'_' | b'=' | b'&' | b'.' | b'-')
}

fn invalid(reason: &str) -> AgentError {
    AgentError::Runtime(format!("invalid model policy: {reason}"))
}

/// Replaces the key in a stream even when a chunk boundary splits it: the last `len - 1` bytes wait.
struct Redactor {
    secret: Vec<u8>,
    held: Vec<u8>,
}

impl Redactor {
    fn new(secret: Vec<u8>) -> Self {
        Self {
            secret,
            held: Vec::new(),
        }
    }

    fn feed(&mut self, chunk: &[u8]) -> Vec<u8> {
        self.held.extend_from_slice(chunk);
        let mut text = replace(&self.held, &self.secret);
        let keep = self.secret.len().saturating_sub(1).min(text.len());
        self.held = text.split_off(text.len() - keep);
        text
    }

    fn finish(&mut self) -> Vec<u8> {
        replace(&std::mem::take(&mut self.held), &self.secret)
    }
}

fn replace(text: &[u8], secret: &[u8]) -> Vec<u8> {
    if secret.is_empty() || text.len() < secret.len() {
        return text.to_vec();
    }
    let mut out = Vec::with_capacity(text.len());
    let mut at = 0;
    while at < text.len() {
        if text[at..].starts_with(secret) {
            out.extend_from_slice(REDACTED);
            at += secret.len();
        } else {
            out.push(text[at]);
            at += 1;
        }
    }
    out
}

/// Reads the token usage a provider reports, from its JSON answer or from its event stream.
struct Meter {
    events: bool,
    line: Vec<u8>,
    json: Vec<u8>,
    usage: Usage,
}

impl Meter {
    fn new(events: bool) -> Self {
        Self {
            events,
            line: Vec::new(),
            json: Vec::new(),
            usage: Usage::default(),
        }
    }

    fn feed(&mut self, chunk: &[u8]) {
        if !self.events {
            if self.json.len() + chunk.len() <= MAX_ANSWER {
                self.json.extend_from_slice(chunk);
            }
            return;
        }
        for byte in chunk {
            if *byte == b'\n' {
                let line = std::mem::take(&mut self.line);
                self.line_done(&line);
            } else if self.line.len() < MAX_USAGE_LINE {
                self.line.push(*byte);
            }
        }
    }

    fn line_done(&mut self, line: &[u8]) {
        let Some(data) = line.strip_prefix(b"data:") else {
            return;
        };
        if let Ok(event) = serde_json::from_slice::<Value>(data.trim_ascii()) {
            self.observe(&event);
        }
    }

    fn usage(&self) -> Usage {
        let mut usage = self.usage;
        if !self.events {
            if let Ok(answer) = serde_json::from_slice::<Value>(&self.json) {
                usage = usage_of(&answer).unwrap_or_default();
            }
        }
        usage
    }

    fn observe(&mut self, event: &Value) {
        if let Some(found) = usage_of(event) {
            self.usage.input = self.usage.input.max(found.input);
            self.usage.output = self.usage.output.max(found.output);
        }
    }
}

// Usage sits on the answer, on Anthropic's message_start message or on a Responses event's
// response; Anthropic's cache tokens are input too. Google counts its cached tokens as prompt.
fn usage_of(value: &Value) -> Option<Usage> {
    if let Some(usage) = value.get("usageMetadata").filter(|usage| usage.is_object()) {
        let count = |key: &str| usage.get(key).and_then(Value::as_u64).unwrap_or(0);
        return Some(Usage {
            input: count("promptTokenCount") + count("toolUsePromptTokenCount"),
            output: count("candidatesTokenCount") + count("thoughtsTokenCount"),
        });
    }
    let usage = value
        .get("usage")
        .or_else(|| value.pointer("/message/usage"))
        .or_else(|| value.pointer("/response/usage"))
        .filter(|usage| usage.is_object())?;
    let count = |key: &str| usage.get(key).and_then(Value::as_u64).unwrap_or(0);
    Some(Usage {
        input: count("prompt_tokens")
            + count("input_tokens")
            + count("cache_creation_input_tokens")
            + count("cache_read_input_tokens"),
        output: count("completion_tokens") + count("output_tokens"),
    })
}

#[cfg(test)]
mod tests;
