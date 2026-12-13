//! Host-side HTTP(S) capability. Only the MCP broker calls it.
use crate::libs::audit;
use crate::libs::error::{unparsed, AgentError};
use crate::libs::grant::Held;
use crate::libs::ids::random_hex;
use reqwest::dns::{Addrs, Name, Resolve, Resolving};
use reqwest::header::HeaderMap;
use reqwest::{Client, Method, Response, StatusCode, Url};
use serde::Deserialize;
use serde_json::Value;
use std::net::{IpAddr, SocketAddr};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::watch;
use url::Host;

const REQUEST_TIMEOUT: Duration = Duration::from_secs(30);
const MAX_BODY: usize = 8 * 1024 * 1024;
const MAX_REQUESTS: u32 = 120;
const WINDOW: Duration = Duration::from_secs(60);
const NO_RULE: &str = "none";

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct PolicyDoc {
    #[serde(default)]
    allow: Vec<RuleDoc>,
    #[serde(default)]
    deny: Vec<RuleDoc>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct RuleDoc {
    protocol: Option<String>,
    host: Option<String>,
    ip: Option<IpAddr>,
    grant: Option<String>,
    once: Option<bool>,
    until: Option<u64>,
}

#[derive(Debug)]
struct Rule {
    protocol: Option<String>,
    host: Option<String>,
    ip: Option<IpAddr>,
    held: Option<Held>,
}

impl Rule {
    // Every field is checked here so a match never has to fall back to "unconstrained", which
    // would turn an allow rule carrying an unusable host into allow-all.
    fn parse(doc: RuleDoc) -> Result<Self, AgentError> {
        if doc.protocol.is_none() && doc.host.is_none() && doc.ip.is_none() {
            return Err(invalid("a rule must constrain protocol, host or ip"));
        }
        let protocol = match doc.protocol {
            Some(raw) => Some(match raw.to_ascii_lowercase().as_str() {
                value @ ("http" | "https") => value.to_owned(),
                _ => return Err(invalid(&format!("protocol {raw:?} is not http or https"))),
            }),
            None => None,
        };
        let host = match doc.host {
            Some(raw) => Some(
                normalize_host(&raw)
                    .filter(|host| host.parse::<IpAddr>().is_err())
                    .ok_or_else(|| invalid(&format!("host {raw:?} is not a usable hostname")))?,
            ),
            None => None,
        };
        Ok(Self {
            protocol,
            host,
            ip: doc.ip,
            held: Held::of(doc.grant, doc.once, doc.until),
        })
    }

    fn matches(&self, protocol: &str, host: &str, ips: &[IpAddr]) -> bool {
        self.protocol.as_deref().is_none_or(|v| v == protocol)
            && self.host.as_deref().is_none_or(|v| v == host)
            && self.ip.is_none_or(|v| ips.contains(&v))
    }
}

/// One outbound call, as the broker submits it. The gate owns the client, so a caller can never
/// reuse an authorization for a second destination.
#[derive(Debug)]
pub struct GateRequest {
    pub method: Method,
    pub url: String,
    pub headers: HeaderMap,
    pub body: Option<Vec<u8>>,
    /// The grant allowed once that the broker charged this call to, if any.
    pub grant: Option<String>,
}

#[derive(Debug)]
pub struct GateResponse {
    pub status: StatusCode,
    pub headers: HeaderMap,
    pub body: Vec<u8>,
}

/// The rules of one document, taken whole by each request.
#[derive(Debug, Default)]
struct Rules {
    document: Option<Value>,
    allow: Vec<Rule>,
    deny: Vec<Rule>,
}

impl Rules {
    fn parse(document: Option<&Value>) -> Result<Self, AgentError> {
        let doc: PolicyDoc = match document {
            Some(value) => {
                serde_json::from_value(value.clone()).map_err(|err| invalid(unparsed(&err)))?
            }
            None => PolicyDoc {
                allow: vec![],
                deny: vec![],
            },
        };
        let rules = |docs: Vec<RuleDoc>| -> Result<Vec<Rule>, AgentError> {
            docs.into_iter().map(Rule::parse).collect()
        };
        let deny = rules(doc.deny)?;
        if deny.iter().any(|rule| rule.held.is_some()) {
            return Err(invalid("a deny rule carries no grant"));
        }
        Ok(Self {
            document: document.cloned(),
            allow: rules(doc.allow)?,
            deny,
        })
    }
}

/// Per-Run policy evaluated before each host-side outbound connection; the budget outlives a
/// replaced policy.
#[derive(Debug)]
pub struct NetworkGate {
    run_id: String,
    rules: Mutex<Arc<Rules>>,
    changes: watch::Sender<()>,
    window: Mutex<(Instant, u32)>,
    forbidden: fn(IpAddr) -> bool,
    plain: Option<(SocketAddr, Arc<Unsecured>)>,
    #[cfg(any(test, feature = "smoke-stubs"))]
    resolved: Option<Vec<IpAddr>>,
    #[cfg(any(test, feature = "smoke-stubs"))]
    roots: Vec<reqwest::Certificate>,
}

impl NetworkGate {
    pub fn from_snapshot(run_id: &str, document: Option<&Value>) -> Result<Self, AgentError> {
        Ok(Self {
            run_id: run_id.to_owned(),
            rules: Mutex::new(Arc::new(Rules::parse(document)?)),
            changes: watch::channel(()).0,
            window: Mutex::new((Instant::now(), 0)),
            forbidden,
            plain: None,
            #[cfg(any(test, feature = "smoke-stubs"))]
            resolved: None,
            #[cfg(any(test, feature = "smoke-stubs"))]
            roots: Vec::new(),
        })
    }

    /// Plain http to one literal address of an MCP server, decided by the runner's own settings
    /// on every call; it never takes a rule of the Run's network policy.
    pub fn unsecured(run_id: &str, url: &Url, reach: Arc<Unsecured>) -> Result<Self, AgentError> {
        let ip = match url.host() {
            Some(Host::Ipv4(ip)) => IpAddr::V4(ip),
            Some(Host::Ipv6(ip)) => IpAddr::V6(ip),
            _ => return Err(invalid("plain http needs a literal address")),
        }
        .to_canonical();
        let port = url
            .port_or_known_default()
            .filter(|_| url.scheme() == "http" && usable(ip))
            .ok_or_else(|| invalid(&format!("{ip} cannot be reached over plain http")))?;
        let mut gate = Self::from_snapshot(run_id, None)?;
        gate.plain = Some((SocketAddr::new(ip, port), reach));
        Ok(gate)
    }

    pub fn allows_any(&self) -> bool {
        !self.rules().allow.is_empty()
    }

    fn rules(&self) -> Arc<Rules> {
        Arc::clone(&self.rules.lock().expect("rules"))
    }

    /// Fires after every replaced policy, so a session can tell the agent to list again.
    pub fn changes(&self) -> watch::Receiver<()> {
        self.changes.subscribe()
    }

    /// Swaps in the rules of a changed document; one that cannot be read grants nothing.
    pub fn replace(&self, document: Option<&Value>) {
        if self.rules().document.as_ref() == document {
            return;
        }
        let next = match Rules::parse(document) {
            Ok(next) => {
                audit::network_policy_configured(&self.run_id);
                next
            }
            Err(err) => {
                tracing::warn!(run_id = %self.run_id, error = %err, "the new network policy grants nothing");
                Rules {
                    document: document.cloned(),
                    ..Rules::default()
                }
            }
        };
        *self.rules.lock().expect("rules") = Arc::new(next);
        self.changes.send_replace(());
    }

    /// The whole egress surface: budget, authorization, the pinned request and a bounded body.
    pub async fn send(&self, request: GateRequest) -> Result<GateResponse, AgentError> {
        let (protocol, host) = destination(&request.url)?;
        let response = self.open(request, REQUEST_TIMEOUT).await?;
        let status = response.status();
        let headers = response.headers().clone();
        Ok(GateResponse {
            status,
            headers,
            body: self.read_body(response, &protocol, &host).await?,
        })
    }

    /// The same checks as `send`, but the answer is handed over unread for the caller to stream;
    /// `timeout` bounds the whole exchange, body included.
    pub async fn open(
        &self,
        request: GateRequest,
        timeout: Duration,
    ) -> Result<Response, AgentError> {
        let url = Url::parse(&request.url).map_err(|err| failure("invalid_url", err))?;
        let (protocol, host) = destination(url.as_str())?;
        self.spend(&protocol, &host)?;

        let client = self
            .client_for(&url, timeout, request.grant.as_deref())
            .await?;
        let mut builder = client.request(request.method, url).headers(request.headers);
        if let Some(body) = request.body {
            builder = builder.body(body);
        }
        builder.send().await.map_err(|err| {
            if err.is_timeout() {
                AgentError::Runtime("network deny: request timed out".into())
            } else {
                failure("request_failed", err)
            }
        })
    }

    /// The addresses one connection of a sandbox's proxy may open: the budget, rules and audit
    /// of a request, for a stream the gate never reads.
    pub async fn tunnel(
        &self,
        protocol: &str,
        host: &str,
        port: u16,
    ) -> Result<Vec<SocketAddr>, AgentError> {
        self.spend(protocol, host)?;
        let ips = self.lookup(host, port).await?;
        let ips = self.authorize_for(protocol, host, &ips, None)?;
        Ok(ips
            .into_iter()
            .map(|ip| SocketAddr::new(ip, port))
            .collect())
    }

    fn spend(&self, protocol: &str, host: &str) -> Result<(), AgentError> {
        let mut window = self.window.lock().expect("window");
        let now = Instant::now();
        if now.duration_since(window.0) >= WINDOW {
            *window = (now, 0);
        }
        if window.1 >= MAX_REQUESTS {
            audit::network_denied(&self.run_id, protocol, host, NO_RULE, "rate limit");
            return Err(AgentError::Runtime("network deny: rate limit".into()));
        }
        window.1 += 1;
        Ok(())
    }

    // The cap covers what was read, not Content-Length, which the destination controls.
    async fn read_body(
        &self,
        mut response: Response,
        protocol: &str,
        host: &str,
    ) -> Result<Vec<u8>, AgentError> {
        let mut body: Vec<u8> = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|err| failure("response_failed", err))?
        {
            if body.len() + chunk.len() > MAX_BODY {
                audit::network_denied(&self.run_id, protocol, host, NO_RULE, "response too large");
                return Err(AgentError::Runtime(
                    "network deny: response too large".into(),
                ));
            }
            body.extend_from_slice(&chunk);
        }
        Ok(body)
    }

    /// The addresses the request may connect to: an allow rule naming an address narrows the
    /// resolution to that one address.
    #[cfg(test)]
    fn authorize(
        &self,
        protocol: &str,
        host: &str,
        ips: &[IpAddr],
    ) -> Result<Vec<IpAddr>, AgentError> {
        self.authorize_for(protocol, host, ips, None)
    }

    fn authorize_for(
        &self,
        protocol: &str,
        host: &str,
        ips: &[IpAddr],
        charged: Option<&str>,
    ) -> Result<Vec<IpAddr>, AgentError> {
        match self.decide(protocol, host, ips, charged) {
            Ok((rule, reachable)) => {
                audit::network_allowed(&self.run_id, protocol, host, &rule);
                Ok(reachable)
            }
            Err((rule, reason)) => {
                audit::network_denied(&self.run_id, protocol, host, &rule, reason);
                Err(AgentError::Runtime(format!("network deny: {reason}")))
            }
        }
    }

    fn decide(
        &self,
        protocol: &str,
        host: &str,
        ips: &[IpAddr],
        charged: Option<&str>,
    ) -> Result<(String, Vec<IpAddr>), (String, &'static str)> {
        let Some(host) = normalize_host(host) else {
            return Err((NO_RULE.to_owned(), "invalid hostname"));
        };
        if !matches!(protocol, "http" | "https") {
            return Err((NO_RULE.to_owned(), "unsupported protocol"));
        }
        if host.parse::<IpAddr>().is_ok() {
            return Err((NO_RULE.to_owned(), "direct address destination"));
        }
        if ips.is_empty() {
            return Err((NO_RULE.to_owned(), "destination did not resolve"));
        }
        if ips.iter().copied().any(self.forbidden) {
            return Err((
                NO_RULE.to_owned(),
                "destination resolves to a reserved address",
            ));
        }
        // Taken once, so a request in flight ends under the policy it started with.
        let rules = self.rules();
        if let Some(at) = rules
            .deny
            .iter()
            .position(|rule| rule.matches(protocol, &host, ips))
        {
            return Err((format!("deny[{at}]"), "explicit deny rule"));
        }
        rules
            .allow
            .iter()
            .position(|rule| {
                rule.matches(protocol, &host, ips)
                    && rule.held.as_ref().is_none_or(|held| held.admits(charged))
            })
            .map(|at| {
                let reachable = rules.allow[at]
                    .ip
                    .map_or_else(|| ips.to_vec(), |ip| vec![ip]);
                (format!("allow[{at}]"), reachable)
            })
            .ok_or_else(|| (NO_RULE.to_owned(), "no matching allow rule"))
    }

    /// Resolution is pinned, redirects are disabled so each Location is re-authorized, and the
    /// environment's proxy settings are ignored so neither can be routed around.
    async fn client_for(
        &self,
        url: &Url,
        timeout: Duration,
        charged: Option<&str>,
    ) -> Result<Client, AgentError> {
        if let Some((address, reach)) = &self.plain {
            return self.plain_client(url, *address, reach, timeout).await;
        }
        let host = url
            .host_str()
            .ok_or_else(|| AgentError::Runtime("network deny: URL has no hostname".into()))?;
        let port = url
            .port_or_known_default()
            .ok_or_else(|| AgentError::Runtime("network deny: unsupported port".into()))?;
        let ips = self.lookup(host, port).await?;
        let ips = self.authorize_for(url.scheme(), host, &ips, charged)?;

        let host = normalize_host(host).expect("authorized hostname");
        let pinned: Vec<SocketAddr> = ips.iter().map(|ip| SocketAddr::new(*ip, port)).collect();
        let builder = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .dns_resolver(Pinned {
                host,
                addrs: pinned,
            })
            .timeout(timeout);
        #[cfg(any(test, feature = "smoke-stubs"))]
        let builder = builder.tls_certs_merge(self.roots.clone());
        builder
            .build()
            .map_err(|err| failure("client_setup_failed", err))
    }

    async fn plain_client(
        &self,
        url: &Url,
        address: SocketAddr,
        reach: &Unsecured,
        timeout: Duration,
    ) -> Result<Client, AgentError> {
        let target = address.to_string();
        let asked = match url.host() {
            Some(Host::Ipv4(ip)) => Some(IpAddr::V4(ip)),
            Some(Host::Ipv6(ip)) => Some(IpAddr::V6(ip)),
            _ => None,
        };
        let same = url.scheme() == "http"
            && asked.map(|ip| ip.to_canonical()) == Some(address.ip())
            && url.port_or_known_default() == Some(address.port());
        let decision = match same {
            true => reach.decide(address).await,
            false => Err("not the address of the server"),
        };
        if let Err(reason) = decision {
            audit::network_denied(&self.run_id, "http", &target, NO_RULE, reason);
            return Err(AgentError::Runtime(format!("network deny: {reason}")));
        }
        audit::network_allowed(&self.run_id, "http", &target, "unsecured");
        Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .timeout(timeout)
            .build()
            .map_err(|err| failure("client_setup_failed", err))
    }

    async fn lookup(&self, host: &str, port: u16) -> Result<Vec<IpAddr>, AgentError> {
        #[cfg(any(test, feature = "smoke-stubs"))]
        if let Some(ips) = &self.resolved {
            return Ok(ips.clone());
        }
        Ok(tokio::net::lookup_host((host, port))
            .await
            .map_err(|err| failure("dns_failed", err))?
            .map(|address| address.ip())
            .collect())
    }
}

#[cfg(test)]
impl NetworkGate {
    /// Test-only: reaches a local server by allowing loopback and answering DNS from `ips`.
    pub(crate) fn local(document: &Value, ips: Vec<IpAddr>) -> Result<Self, AgentError> {
        Self::stub("run_a", document, ips, Vec::new())
    }
}

#[cfg(any(test, feature = "smoke-stubs"))]
impl NetworkGate {
    /// Loopback allowed, DNS answered from `ips` and `roots` trusted: only tests and the smoke
    /// build reach a stub this way, never a release binary.
    pub(crate) fn stub(
        run_id: &str,
        document: &Value,
        ips: Vec<IpAddr>,
        roots: Vec<reqwest::Certificate>,
    ) -> Result<Self, AgentError> {
        let mut gate = Self::from_snapshot(run_id, Some(document))?;
        gate.forbidden = |ip| !ip.is_loopback() && forbidden(ip);
        gate.resolved = Some(ips);
        gate.roots = roots;
        Ok(gate)
    }
}

/// What a runner lets an MCP server be reached at over plain http: loopback and the addresses its
/// owner listed, never a service of naos itself.
#[derive(Debug, Default)]
pub struct Unsecured {
    allowed: Vec<SocketAddr>,
    naos: Vec<(String, u16)>,
}

impl Unsecured {
    /// `allowed` is a comma list of `IP:port`, an IPv6 address in brackets; names are refused,
    /// since DNS would decide where they lead.
    pub fn parse(allowed: Option<&str>, naos: &[&Url]) -> Result<Self, AgentError> {
        let reject = |entry: &str| {
            AgentError::Config(format!(
                "NAOS_AGENT_ALLOWED_UNSECURED_CONNECTIONS: {entry:?} is not a usable IP:port"
            ))
        };
        let mut addresses = Vec::new();
        for entry in allowed.unwrap_or_default().split(',').map(str::trim) {
            if entry.is_empty() {
                continue;
            }
            let address: SocketAddr = entry.parse().map_err(|_| reject(entry))?;
            let ip = address.ip().to_canonical();
            if address.port() == 0 || !usable(ip) {
                return Err(reject(entry));
            }
            addresses.push(SocketAddr::new(ip, address.port()));
        }
        let naos = naos
            .iter()
            .filter_map(|url| {
                let host = match url.host()? {
                    Host::Domain(name) => name.to_owned(),
                    Host::Ipv4(ip) => ip.to_string(),
                    Host::Ipv6(ip) => ip.to_string(),
                };
                Some((host, url.port_or_known_default()?))
            })
            .collect();
        Ok(Self {
            allowed: addresses,
            naos,
        })
    }

    // The API or the web may listen on every address of its host, so the same port on a loopback
    // address counts as theirs too.
    pub(crate) async fn decide(&self, address: SocketAddr) -> Result<(), &'static str> {
        let ip = address.ip();
        if !ip.is_loopback() && !self.allowed.contains(&address) {
            return Err("not allowed by this runner");
        }
        for (host, port) in &self.naos {
            if *port != address.port() {
                continue;
            }
            let found: Vec<IpAddr> = match host.parse::<IpAddr>() {
                Ok(own) => vec![own],
                Err(_) => tokio::net::lookup_host((host.as_str(), *port))
                    .await
                    .map_err(|_| "an address of naos did not resolve")?
                    .map(|own| own.ip())
                    .collect(),
            };
            let taken = |own: &IpAddr| {
                let own = own.to_canonical();
                own == ip || own.is_loopback() || own.is_unspecified() || ip.is_loopback()
            };
            if found.iter().any(taken) {
                return Err("a service of naos");
            }
        }
        Ok(())
    }
}

/// Never a destination over plain http: unspecified, multicast, broadcast and link-local, where a
/// cloud keeps its metadata service.
fn usable(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => {
            !(v.is_unspecified() || v.is_multicast() || v.is_broadcast() || v.is_link_local())
        }
        IpAddr::V6(v) => {
            !(v.is_unspecified() || v.is_multicast() || (v.segments()[0] & 0xffc0) == 0xfe80)
        }
    }
}

/// The only resolver a gate client has: it answers the authorized host from the checked
/// addresses and fails every other name, so no lookup falls through to the system resolver.
struct Pinned {
    host: String,
    addrs: Vec<SocketAddr>,
}

impl Resolve for Pinned {
    fn resolve(&self, name: Name) -> Resolving {
        let found = normalize_host(name.as_str())
            .filter(|host| *host == self.host)
            .map(|_| self.addrs.clone());
        Box::pin(async move {
            match found {
                Some(addrs) => Ok(Box::new(addrs.into_iter()) as Addrs),
                None => Err("network deny: name is not pinned".into()),
            }
        })
    }
}

fn destination(raw: &str) -> Result<(String, String), AgentError> {
    let url = Url::parse(raw).map_err(|err| failure("invalid_url", err))?;
    let host = url.host_str().unwrap_or_default().to_ascii_lowercase();
    Ok((url.scheme().to_owned(), host))
}

// The guest reads this, so the library's text goes to the log under an id it can quote.
fn failure(code: &str, err: impl std::fmt::Display) -> AgentError {
    let error_id = random_hex(8).unwrap_or_default();
    tracing::warn!(error_id, code, error = %err, "network request failed");
    AgentError::Runtime(format!("network deny: {code} (error {error_id})"))
}

fn invalid(reason: &str) -> AgentError {
    AgentError::Runtime(format!("invalid network policy: {reason}"))
}

fn normalize_host(host: &str) -> Option<String> {
    let host = host.strip_suffix('.').unwrap_or(host);
    if host.is_empty()
        || host.len() > 253
        || !host.is_ascii()
        || host.eq_ignore_ascii_case("localhost")
        || host.split('.').any(|label| {
            label.is_empty()
                || label.len() > 63
                || label.starts_with('-')
                || label.ends_with('-')
                || !label
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        })
    {
        None
    } else {
        Some(host.to_ascii_lowercase())
    }
}

/// NAT64, 6to4, Teredo, IPv4-compatible and IPv4-translated (SIIT) addresses reach an IPv4 host
/// the checks above never saw; site-local, documentation and discard ranges are never public.
fn carries_v4_or_reserved(segments: [u16; 8]) -> bool {
    match segments {
        [0, 0, 0, 0, 0, 0, ..] | [0, 0, 0, 0, 0xffff, 0, ..] => true,
        [0x64, 0xff9b, ..] | [0x2002, ..] | [0x2001, 0, ..] | [0x2001, 0xdb8, ..] => true,
        [0x100, 0, 0, 0, ..] => true,
        [first, ..] => first & 0xffc0 == 0xfec0,
    }
}

pub(crate) fn forbidden(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => {
            let [a, b, c, _] = v.octets();
            v.is_unspecified()
                || v.is_loopback()
                || v.is_multicast()
                || a == 0
                || a == 10
                || (a == 100 && (64..=127).contains(&b))
                || (a == 169 && b == 254)
                || (a == 172 && (16..=31).contains(&b))
                || (a == 192 && (b == 0 || b == 168))
                || (a == 192 && b == 88 && c == 99)
                || (a == 198 && (18..=19).contains(&b))
                || a >= 224
        }
        IpAddr::V6(v) => {
            v.is_unspecified()
                || v.is_loopback()
                || v.is_multicast()
                || v.to_ipv4_mapped()
                    .map(IpAddr::V4)
                    .map(forbidden)
                    .unwrap_or(false)
                || (v.segments()[0] & 0xfe00) == 0xfc00
                || (v.segments()[0] & 0xffc0) == 0xfe80
                || carries_v4_or_reserved(v.segments())
        }
    }
}

#[cfg(test)]
mod tests;
