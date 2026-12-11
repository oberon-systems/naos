use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

use serde_json::json;
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

use super::*;

// 192.0.2.x sits inside the reserved 192.0.0.0/16 the gate refuses, so the routable
// placeholder has to come from TEST-NET-3.
const PUBLIC: IpAddr = IpAddr::V4(Ipv4Addr::new(203, 0, 113, 10));

fn gate(document: Value) -> NetworkGate {
    NetworkGate::from_snapshot("run_a", Some(&document)).expect("policy")
}

fn refused(document: Value) -> String {
    let err = NetworkGate::from_snapshot("run_a", Some(&document)).expect_err("refused");
    err.to_string()
}

fn get(url: &str) -> GateRequest {
    GateRequest {
        method: Method::GET,
        url: url.to_owned(),
        headers: HeaderMap::new(),
        body: None,
        grant: None,
    }
}

#[test]
fn an_empty_policy_denies_everything() {
    assert!(gate(json!({}))
        .authorize("https", "example.com", &[PUBLIC])
        .is_err());
}

#[test]
fn an_allowed_destination_passes() {
    let gate = gate(json!({"allow": [{"protocol": "https", "host": "example.com"}]}));

    assert!(gate.authorize("https", "EXAMPLE.COM.", &[PUBLIC]).is_ok());
    assert!(gate.authorize("http", "example.com", &[PUBLIC]).is_err());
    assert!(gate
        .authorize("https", "other.example.com", &[PUBLIC])
        .is_err());
}

#[test]
fn explicit_deny_wins() {
    let gate = gate(json!({
        "allow": [{"host": "example.com"}],
        "deny": [{"host": "example.com"}],
    }));

    assert!(gate.authorize("https", "example.com", &[PUBLIC]).is_err());
}

#[test]
fn an_address_rule_matches_the_resolution() {
    let gate = gate(json!({"allow": [{"host": "example.com"}], "deny": [{"ip": "203.0.113.10"}]}));

    assert!(gate.authorize("https", "example.com", &[PUBLIC]).is_err());
}

#[test]
fn direct_private_and_rebinding_are_denied() {
    let gate = gate(json!({"allow": [{"host": "example.com"}]}));

    assert!(gate
        .authorize("https", "127.0.0.1", &[IpAddr::V4(Ipv4Addr::LOCALHOST)])
        .is_err());
    assert!(gate.authorize("https", "localhost", &[PUBLIC]).is_err());
    assert!(gate
        .authorize(
            "https",
            "example.com",
            &[IpAddr::V4(Ipv4Addr::new(10, 0, 0, 1))]
        )
        .is_err());
    assert!(gate
        .authorize(
            "https",
            "example.com",
            &[PUBLIC, IpAddr::V6(Ipv6Addr::LOCALHOST)]
        )
        .is_err());
    assert!(gate
        .authorize(
            "https",
            "example.com",
            &[IpAddr::V4(Ipv4Addr::new(169, 254, 169, 254))]
        )
        .is_err());
    assert!(gate.authorize("https", "example.com", &[]).is_err());
}

#[test]
fn a_non_http_scheme_is_denied() {
    let gate = gate(json!({"allow": [{"host": "example.com"}]}));

    assert!(gate.authorize("ftp", "example.com", &[PUBLIC]).is_err());
    assert!(gate.authorize("file", "example.com", &[PUBLIC]).is_err());
}

#[test]
fn a_rule_that_constrains_nothing_is_refused() {
    assert!(refused(json!({"allow": [{}]})).contains("must constrain"));
}

#[test]
fn a_rule_with_an_unusable_host_is_refused() {
    // Left to match time this would collapse to "unconstrained" and allow every host.
    for host in [
        "bad_host",
        "-leading.example.com",
        "trailing-.example.com",
        "",
        "203.0.113.10",
        "::1",
    ] {
        assert!(refused(json!({"allow": [{"host": host}]})).contains("usable hostname"));
    }
}

#[test]
fn a_malformed_policy_fails_closed() {
    assert!(refused(json!({"allow": "all"})).contains("invalid network policy"));
    assert!(refused(json!({"allow": [{"protocol": "ftp"}]})).contains("http or https"));
    assert!(refused(json!({"beta": []})).contains("invalid network policy"));
}

#[test]
fn no_policy_is_the_same_as_an_empty_one() {
    let gate = NetworkGate::from_snapshot("run_a", None).expect("policy");

    assert!(gate.authorize("https", "example.com", &[PUBLIC]).is_err());
}

#[tokio::test]
async fn an_allowed_destination_is_reachable() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/ok"))
        .respond_with(ResponseTemplate::new(200).set_body_string("beta"))
        .mount(&server)
        .await;
    let address = server.address();
    let gate = NetworkGate::local(
        &json!({"allow": [{"protocol": "http", "host": "example.com"}]}),
        vec![address.ip()],
    )
    .expect("policy");

    let response = gate
        .send(get(&format!("http://example.com:{}/ok", address.port())))
        .await
        .expect("response");

    assert_eq!(response.status, 200);
    assert_eq!(response.body, b"beta");
}

// A hostname with an unreachable address next to a usable one must still reach the usable one.
#[tokio::test]
async fn every_resolved_address_is_pinned() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/ok"))
        .respond_with(ResponseTemplate::new(200).set_body_string("beta"))
        .mount(&server)
        .await;
    let address = server.address();
    let gate = NetworkGate::local(
        &json!({"allow": [{"protocol": "http", "host": "example.com"}]}),
        vec![IpAddr::V4(Ipv4Addr::new(127, 0, 0, 2)), address.ip()],
    )
    .expect("policy");

    let response = gate
        .send(get(&format!("http://example.com:{}/ok", address.port())))
        .await
        .expect("response");

    assert_eq!(response.body, b"beta");
}

// The name is unresolvable, so reaching the stub with or without the trailing dot proves the pin
// answered and the system resolver was never asked.
#[tokio::test]
async fn a_trailing_dot_keeps_the_pin() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/ok"))
        .respond_with(ResponseTemplate::new(200).set_body_string("beta"))
        .mount(&server)
        .await;
    let address = server.address();
    let gate = NetworkGate::local(
        &json!({"allow": [{"protocol": "http", "host": "unresolvable.test"}]}),
        vec![address.ip()],
    )
    .expect("policy");

    for host in [
        "unresolvable.test",
        "unresolvable.test.",
        "UNRESOLVABLE.test.",
    ] {
        let response = gate
            .send(get(&format!("http://{host}:{}/ok", address.port())))
            .await
            .expect("response");
        assert_eq!(response.body, b"beta");
    }
}

#[tokio::test]
async fn the_pin_answers_only_the_authorized_name() {
    let pinned = Pinned {
        host: "example.com".to_owned(),
        addrs: vec![SocketAddr::new(PUBLIC, 443)],
    };

    let name = |raw: &str| raw.parse::<Name>().expect("name");
    assert!(pinned.resolve(name("example.com.")).await.is_ok());
    assert!(pinned.resolve(name("other.example.com")).await.is_err());
}

#[test]
fn an_address_rule_narrows_the_pin_to_that_address() {
    let other = IpAddr::V4(Ipv4Addr::new(203, 0, 113, 20));
    let gate = gate(json!({"allow": [{"ip": "203.0.113.10"}]}));

    let reachable = gate
        .authorize("https", "example.com", &[other, PUBLIC])
        .expect("allowed");

    assert_eq!(reachable, vec![PUBLIC]);
}

#[tokio::test]
async fn an_address_rule_never_reaches_another_resolved_address() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&server)
        .await;
    let address = server.address();
    let gate = NetworkGate::local(
        &json!({"allow": [{"protocol": "http", "ip": "127.0.0.2"}]}),
        vec![IpAddr::V4(Ipv4Addr::new(127, 0, 0, 2)), address.ip()],
    )
    .expect("policy");

    let refused = gate
        .send(get(&format!("http://example.com:{}/", address.port())))
        .await;

    assert!(refused.is_err(), "the unlisted address was reached");
}

#[tokio::test]
async fn a_forbidden_destination_is_not_reached() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200))
        .mount(&server)
        .await;
    let address = server.address();
    let gate = NetworkGate::local(
        &json!({"allow": [{"host": "allowed.example.com"}]}),
        vec![address.ip()],
    )
    .expect("policy");

    for raw in [
        format!("http://denied.example.com:{}/ok", address.port()),
        format!("http://{address}/ok"),
        format!("ftp://allowed.example.com:{}/ok", address.port()),
    ] {
        assert!(gate.send(get(&raw)).await.is_err(), "{raw} was allowed");
    }
    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
}

#[tokio::test]
async fn a_redirect_is_not_followed() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/go"))
        .respond_with(
            ResponseTemplate::new(302).insert_header("location", "http://denied.example.com/"),
        )
        .mount(&server)
        .await;
    let address = server.address();
    let gate = NetworkGate::local(
        &json!({"allow": [{"host": "allowed.example.com"}]}),
        vec![address.ip()],
    )
    .expect("policy");

    let response = gate
        .send(get(&format!(
            "http://allowed.example.com:{}/go",
            address.port()
        )))
        .await
        .expect("response");

    assert_eq!(response.status, 302);
    assert!(gate.send(get("http://denied.example.com/")).await.is_err());
}

#[tokio::test]
async fn an_oversized_response_is_refused() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(vec![b'x'; MAX_BODY + 1]))
        .mount(&server)
        .await;
    let address = server.address();
    let gate = NetworkGate::local(
        &json!({"allow": [{"host": "allowed.example.com"}]}),
        vec![address.ip()],
    )
    .expect("policy");

    let err = gate
        .send(get(&format!(
            "http://allowed.example.com:{}/big",
            address.port()
        )))
        .await
        .expect_err("refused");

    assert!(err.to_string().contains("response too large"));
}

#[tokio::test]
async fn a_run_cannot_exceed_its_request_budget() {
    let gate = NetworkGate::local(
        &json!({"allow": [{"host": "allowed.example.com"}]}),
        vec![PUBLIC],
    )
    .expect("policy");

    for _ in 0..MAX_REQUESTS {
        let err = gate
            .send(get("http://denied.example.com/"))
            .await
            .expect_err("denied");
        assert!(err.to_string().contains("no matching allow rule"));
    }
    let err = gate
        .send(get("http://allowed.example.com/"))
        .await
        .expect_err("throttled");

    assert!(err.to_string().contains("rate limit"));
}

async fn answering(delay: Duration) -> MockServer {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_delay(delay)
                .set_body_string("beta"),
        )
        .mount(&server)
        .await;
    server
}

fn host(name: &str) -> Value {
    json!({"allow": [{"protocol": "http", "host": name}]})
}

#[tokio::test]
async fn a_replaced_policy_decides_the_next_request_and_keeps_the_budget() {
    let server = answering(Duration::ZERO).await;
    let address = server.address();
    let url = |name: &str| format!("http://{name}:{}/", address.port());
    let gate = NetworkGate::local(&host("example.com"), vec![address.ip()]).expect("policy");
    let mut changes = gate.changes();
    gate.send(get(&url("example.com"))).await.expect("allowed");
    gate.send(get(&url("beta.example.com")))
        .await
        .expect_err("not allowed yet");

    gate.replace(Some(&host("beta.example.com")));

    assert!(changes.has_changed().expect("open"));
    changes.borrow_and_update();
    gate.send(get(&url("beta.example.com")))
        .await
        .expect("allowed");
    let removed = gate
        .send(get(&url("example.com")))
        .await
        .expect_err("denied");
    assert!(removed.to_string().contains("no matching allow rule"));
    gate.replace(Some(&host("beta.example.com")));
    assert!(!changes.has_changed().expect("open"));
    assert_eq!(gate.window.lock().expect("window").1, 4);
}

#[tokio::test]
async fn a_policy_that_cannot_be_read_grants_nothing() {
    let server = answering(Duration::ZERO).await;
    let address = server.address();
    let url = format!("http://example.com:{}/", address.port());
    let gate = NetworkGate::local(&host("example.com"), vec![address.ip()]).expect("policy");

    gate.replace(Some(&json!({"allow": [{"protocol": "ftp"}]})));

    assert!(!gate.allows_any());
    gate.send(get(&url)).await.expect_err("denied");
    gate.replace(Some(&host("example.com")));
    gate.send(get(&url)).await.expect("allowed");
    gate.replace(None);
    gate.send(get(&url)).await.expect_err("denied");
}

#[tokio::test]
async fn a_request_in_flight_ends_under_the_policy_it_started_with() {
    let server = answering(Duration::from_millis(500)).await;
    let address = server.address();
    let url = format!("http://example.com:{}/", address.port());
    let gate = NetworkGate::local(&host("example.com"), vec![address.ip()]).expect("policy");
    let swap = async {
        tokio::time::sleep(Duration::from_millis(100)).await;
        gate.replace(Some(&host("beta.example.com")));
    };

    let (answer, ()) = tokio::join!(gate.send(get(&url)), swap);

    assert_eq!(answer.expect("response").body, b"beta");
    gate.send(get(&url)).await.expect_err("denied");
}

#[tokio::test]
async fn a_failed_request_names_a_code_and_an_id_not_the_library_text() {
    let closed = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let port = closed.local_addr().expect("addr").port();
    drop(closed);
    let gate = NetworkGate::local(
        &json!({"allow": [{"protocol": "http", "host": "example.com"}]}),
        vec![IpAddr::V4(Ipv4Addr::LOCALHOST)],
    )
    .expect("policy");

    let err = gate
        .send(get(&format!("http://example.com:{port}/")))
        .await
        .expect_err("refused");

    let text = err.to_string();
    assert!(
        text.contains("network deny: request_failed (error "),
        "{text}"
    );
    assert!(
        !text.to_lowercase().contains("connection refused"),
        "{text}"
    );
}

#[test]
fn ipv6_ranges_that_carry_ipv4_are_reserved() {
    for raw in [
        "64:ff9b::7f00:1",
        "64:ff9b:1::a00:1",
        "2002:7f00:1::1",
        "::7f00:1",
        "::a9fe:a9fe",
        "fec0::1",
        "2001::1",
        "2001:db8::1",
        "100::1",
    ] {
        assert!(forbidden(raw.parse().expect("ip")), "{raw}");
    }
    assert!(!forbidden("2606:4700::1111".parse().expect("ip")));
}

#[test]
fn translated_and_relay_addresses_are_forbidden() {
    for raw in [
        "::ffff:0:7f00:1",
        "::ffff:0:a00:1",
        "192.88.99.1",
        "::ffff:127.0.0.1",
    ] {
        assert!(forbidden(raw.parse().expect("address")), "{raw}");
    }
    assert!(!forbidden(PUBLIC));
}

fn unsecured(allowed: &str, naos: &[&str]) -> Arc<Unsecured> {
    let urls: Vec<Url> = naos
        .iter()
        .map(|url| Url::parse(url).expect("url"))
        .collect();
    let urls: Vec<&Url> = urls.iter().collect();
    Arc::new(Unsecured::parse(Some(allowed), &urls).expect("settings"))
}

fn plain(url: &str, reach: Arc<Unsecured>) -> Result<NetworkGate, AgentError> {
    NetworkGate::unsecured("run_a", &Url::parse(url).expect("url"), reach)
}

#[test]
fn only_literal_usable_addresses_with_a_port_can_be_listed() {
    let listed = unsecured(" 127.0.0.1:8080, [::1]:9000,,203.0.113.10:80 ", &[]);
    assert_eq!(listed.allowed.len(), 3);
    for entry in [
        "mcp.example.com:80",
        "203.0.113.10",
        "203.0.113.10:0",
        "169.254.169.254:80",
        "[::ffff:169.254.169.254]:80",
        "[fe80::1]:80",
        "0.0.0.0:80",
        "[::]:80",
        "224.0.0.1:80",
        "255.255.255.255:80",
        "*:80",
    ] {
        assert!(Unsecured::parse(Some(entry), &[]).is_err(), "{entry}");
    }
}

#[test]
fn plain_http_needs_a_literal_usable_address() {
    let reach = unsecured("", &[]);
    assert!(plain("http://127.0.0.1:8080/mcp", Arc::clone(&reach)).is_ok());
    assert!(plain("http://[::1]/mcp", Arc::clone(&reach)).is_ok());
    for url in [
        "http://localhost:8080/mcp",
        "http://mcp.example.com/mcp",
        "https://127.0.0.1/mcp",
        "http://169.254.169.254/latest",
        "http://[::ffff:169.254.169.254]/latest",
        "http://0.0.0.0:8080/mcp",
        "http://224.0.0.1/mcp",
    ] {
        assert!(plain(url, Arc::clone(&reach)).is_err(), "{url}");
    }
}

#[tokio::test]
async fn loopback_and_listed_addresses_pass_and_others_do_not() {
    let reach = unsecured("203.0.113.10:8080", &[]);
    for (target, allowed) in [
        ("127.0.0.1:8080", true),
        ("127.0.0.2:9000", true),
        ("[::1]:8080", true),
        ("203.0.113.10:8080", true),
        ("203.0.113.10:8081", false),
        ("203.0.113.11:8080", false),
        ("192.168.1.10:8080", false),
    ] {
        let address: SocketAddr = target.parse().expect("address");
        assert_eq!(reach.decide(address).await.is_ok(), allowed, "{target}");
    }
}

#[tokio::test]
async fn a_service_of_naos_is_never_a_destination() {
    let reach = unsecured(
        "203.0.113.10:8080, 203.0.113.20:8000",
        &["http://127.0.0.1:8000/", "http://203.0.113.10:8080/"],
    );
    for (target, allowed) in [
        ("127.0.0.1:8000", false),
        ("[::1]:8000", false),
        ("127.0.0.5:8000", false),
        ("203.0.113.20:8000", false),
        ("203.0.113.10:8080", false),
        ("127.0.0.1:8080", false),
        ("127.0.0.1:9000", true),
    ] {
        let address: SocketAddr = target.parse().expect("address");
        assert_eq!(reach.decide(address).await.is_ok(), allowed, "{target}");
    }
}

#[tokio::test]
async fn a_local_server_is_reached_over_plain_http_without_a_redirect() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/mcp"))
        .respond_with(ResponseTemplate::new(302).insert_header("location", "http://127.0.0.1:1/"))
        .expect(1)
        .mount(&server)
        .await;
    let address = server.address();
    let url = format!("http://{address}/mcp");
    let gate = plain(&url, unsecured("", &[])).expect("gate");

    assert_eq!(gate.send(get(&url)).await.expect("answer").status, 302);
    let other = format!("http://127.0.0.2:{}/mcp", address.port());
    assert!(gate.send(get(&other)).await.is_err());
    let named = format!("http://localhost:{}/mcp", address.port());
    assert!(gate.send(get(&named)).await.is_err());
}

#[tokio::test]
async fn the_network_policy_still_refuses_a_literal_loopback_address() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200))
        .expect(0)
        .mount(&server)
        .await;
    let gate = gate(json!({"allow": [{"protocol": "http"}, {"ip": "127.0.0.1"}]}));

    assert!(gate
        .send(get(&format!("http://{}/mcp", server.address())))
        .await
        .is_err());
}

#[test]
fn a_host_granted_once_serves_only_the_call_charged_to_it() {
    let gate = gate(json!({"allow": [
        {"protocol": "https", "host": "example.com", "grant": "grant_a", "once": true},
        {"protocol": "https", "host": "other.example.com", "grant": "grant_b", "until": 1}
    ]}));

    assert!(gate
        .authorize_for("https", "example.com", &[PUBLIC], Some("grant_a"))
        .is_ok());
    assert!(gate.authorize("https", "example.com", &[PUBLIC]).is_err());
    assert!(gate
        .authorize_for("https", "example.com", &[PUBLIC], Some("grant_b"))
        .is_err());
    assert!(gate
        .authorize("https", "other.example.com", &[PUBLIC])
        .is_err());
    assert!(
        refused(json!({"deny": [{"host": "example.com", "grant": "grant_a"}]}))
            .contains("a deny rule carries no grant")
    );
}
