use std::net::SocketAddr;

use tokio::io::{AsyncReadExt, AsyncWriteExt, DuplexStream};
use wiremock::matchers::{header, method, path, query_param};
use wiremock::{Mock, MockServer, ResponseTemplate};

use super::*;

const OPENAI_KEY: &str = "secret-alpha-value";
const ANTHROPIC_KEY: &str = "secret-beta-value";

fn document(address: SocketAddr, budget: (u64, u64), rate: u32) -> Value {
    let url = format!("http://example.com:{}", address.port());
    json!({
        "providers": [
            {
                "name": "alpha", "api": "openai", "url": url, "credential": "alpha-key",
                "models": ["alpha-mini"], "timeout_seconds": 5, "max_requests_per_minute": rate,
            },
            {
                "name": "beta", "api": "anthropic", "url": url, "credential": "beta-key",
                "models": ["beta-large"], "timeout_seconds": 5, "max_requests_per_minute": rate,
            },
        ],
        "max_input_tokens": budget.0,
        "max_output_tokens": budget.1,
    })
}

fn gate_for(server: &MockServer, budget: (u64, u64), rate: u32) -> ModelGate {
    let address = *server.address();
    let gate =
        ModelGate::local(&document(address, budget, rate), vec![address.ip()]).expect("policy");
    grant(&gate, u64::MAX);
    gate
}

fn gate(server: &MockServer) -> ModelGate {
    gate_for(server, (1_000_000, 1_000_000), 60)
}

fn grant(gate: &ModelGate, expires_at: u64) {
    gate.refresh(&BTreeMap::from([
        (
            "alpha-key".to_owned(),
            RunCredential {
                value: OPENAI_KEY.into(),
                expires_at,
            },
        ),
        (
            "beta-key".to_owned(),
            RunCredential {
                value: ANTHROPIC_KEY.into(),
                expires_at,
            },
        ),
        (
            "unrelated".to_owned(),
            RunCredential {
                value: "not-for-this-gate".into(),
                expires_at,
            },
        ),
    ]));
}

fn request(path: &str, body: Value) -> Request {
    Request {
        method: "POST".into(),
        path: path.into(),
        query: None,
        headers: vec![
            ("content-type".into(), "application/json".into()),
            ("authorization".into(), "Bearer placeholder".into()),
            ("x-api-key".into(), "placeholder".into()),
            ("cookie".into(), "session=alpha".into()),
            ("anthropic-version".into(), "2023-06-01".into()),
        ],
        body: body.to_string().into_bytes(),
    }
}

fn chat(model: &str) -> Request {
    request(CHAT, json!({ "model": model, "messages": [] }))
}

fn messages(model: &str) -> Request {
    request(
        MESSAGES,
        json!({ "model": model, "max_tokens": 16, "messages": [] }),
    )
}

/// Answers the reply the way the guest would read it: status, then the whole redacted body.
async fn answer(gate: &ModelGate, request: Request) -> (u16, Value) {
    let (status, body) = raw(gate, request).await;
    (status, serde_json::from_slice(&body).unwrap_or(Value::Null))
}

async fn raw(gate: &ModelGate, request: Request) -> (u16, Vec<u8>) {
    match gate.handle(request).await {
        Reply::Local { status, body } => (status, body),
        Reply::Relay(mut relay) => {
            let mut body = Vec::new();
            let mut outcome = Ok(());
            loop {
                match relay.chunk().await {
                    Ok(Some(bytes)) => body.extend_from_slice(&bytes),
                    Ok(None) => break,
                    Err(reason) => {
                        outcome = Err(reason);
                        break;
                    }
                }
            }
            gate.finish(&relay, outcome.as_ref().map_err(String::as_str).copied());
            (relay.status, body)
        }
    }
}

fn openai_answer(input: u64, output: u64) -> ResponseTemplate {
    ResponseTemplate::new(200).set_body_json(json!({
        "choices": [{ "message": { "content": "alpha" } }],
        "usage": { "prompt_tokens": input, "completion_tokens": output },
    }))
}

fn anthropic_answer(input: u64, output: u64) -> ResponseTemplate {
    ResponseTemplate::new(200).set_body_json(json!({
        "content": [{ "type": "text", "text": "beta" }],
        "usage": { "input_tokens": input, "output_tokens": output },
    }))
}

#[tokio::test]
async fn each_dialect_reaches_its_provider_with_the_providers_key_only() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path(CHAT))
        .and(header(
            "authorization",
            format!("Bearer {OPENAI_KEY}").as_str(),
        ))
        .respond_with(openai_answer(3, 1))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path(MESSAGES))
        .and(header("x-api-key", ANTHROPIC_KEY))
        .and(header("anthropic-version", "2023-06-01"))
        .respond_with(anthropic_answer(4, 2))
        .expect(1)
        .mount(&server)
        .await;
    let gate = gate(&server);

    let (openai, _) = answer(&gate, chat("alpha-mini")).await;
    let (anthropic, _) = answer(&gate, messages("beta-large")).await;

    assert_eq!((openai, anthropic), (200, 200));
    for received in server.received_requests().await.expect("requests") {
        let names: Vec<&str> = received.headers.keys().map(|name| name.as_str()).collect();
        assert!(!names.contains(&"cookie"), "{names:?}");
        let auth = [
            received.headers.get("authorization"),
            received.headers.get("x-api-key"),
        ];
        assert_eq!(auth.iter().flatten().count(), 1, "{names:?}");
        assert!(!format!("{:?}", received.headers).contains("placeholder"));
    }
}

#[tokio::test]
async fn unknown_paths_models_and_dialects_never_reach_a_provider() {
    let server = MockServer::start().await;
    let gate = gate(&server);

    let (unknown_path, _) = answer(
        &gate,
        request("/v1/embeddings", json!({"model": "alpha-mini"})),
    )
    .await;
    let (outside, body) = answer(&gate, chat("gamma")).await;
    let (crossed, crossed_body) = answer(&gate, messages("alpha-mini")).await;
    let (no_model, _) = answer(&gate, request(CHAT, json!({"messages": []}))).await;
    let (not_json, _) = answer(
        &gate,
        Request {
            body: b"alpha".to_vec(),
            ..chat("alpha-mini")
        },
    )
    .await;

    assert_eq!(
        (unknown_path, outside, crossed, no_model, not_json),
        (404, 404, 404, 400, 400)
    );
    assert_eq!(body["error"]["code"], "model_not_found");
    assert_eq!(crossed_body["type"], "error");
    assert_eq!(crossed_body["error"]["type"], "not_found_error");
    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
}

#[test]
fn a_policy_naming_start_models_is_served() {
    let address: SocketAddr = "127.0.0.1:1".parse().expect("address");
    let mut policy = document(address, (10, 10), 60);
    policy["start"] = json!({"claude": "beta-large", "codex": "alpha-mini"});

    assert!(ModelGate::local(&policy, vec![address.ip()]).is_ok());
}

#[tokio::test]
async fn the_model_list_comes_from_the_policy() {
    let server = MockServer::start().await;
    let gate = gate(&server);

    let (status, body) = answer(
        &gate,
        Request {
            method: "GET".into(),
            body: vec![],
            ..request(MODELS, json!({}))
        },
    )
    .await;

    assert_eq!(status, 200);
    assert_eq!(body["data"][0]["id"], "alpha-mini");
    assert_eq!(body["data"].as_array().map(Vec::len), Some(1));
    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
}

#[tokio::test]
async fn a_spent_budget_is_refused_in_each_dialect() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(10, 5))
        .mount(&server)
        .await;
    let gate = gate_for(&server, (1_000, 5), 60);

    let (first, _) = answer(&gate, chat("alpha-mini")).await;
    let (openai, openai_body) = answer(&gate, chat("alpha-mini")).await;
    let (anthropic, anthropic_body) = answer(&gate, messages("beta-large")).await;

    assert_eq!((first, openai, anthropic), (200, 429, 429));
    assert_eq!(
        gate.spent(),
        Usage {
            input: 10,
            output: 5
        }
    );
    assert_eq!(openai_body["error"]["type"], "rate_limit_exceeded");
    assert_eq!(anthropic_body["error"]["type"], "rate_limit_error");
    assert_eq!(server.received_requests().await.expect("requests").len(), 1);
}

#[tokio::test]
async fn one_run_never_spends_another_runs_budget() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(10, 5))
        .mount(&server)
        .await;
    let spent = gate_for(&server, (1_000, 5), 60);
    let fresh = gate_for(&server, (1_000, 5), 60);

    answer(&spent, chat("alpha-mini")).await;

    assert_eq!(answer(&spent, chat("alpha-mini")).await.0, 429);
    assert_eq!(answer(&fresh, chat("alpha-mini")).await.0, 200);
}

#[tokio::test]
async fn the_request_rate_is_capped_per_provider() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(1, 1))
        .mount(&server)
        .await;
    let gate = gate_for(&server, (1_000, 1_000), 1);

    assert_eq!(answer(&gate, chat("alpha-mini")).await.0, 200);
    assert_eq!(answer(&gate, chat("alpha-mini")).await.0, 429);
}

#[tokio::test]
async fn a_missing_or_expired_credential_never_reaches_the_provider() {
    let server = MockServer::start().await;
    let address = *server.address();
    let missing =
        ModelGate::local(&document(address, (10, 10), 60), vec![address.ip()]).expect("policy");
    let expired = gate(&server);
    grant(&expired, 1);

    let (status, body) = answer(&missing, chat("alpha-mini")).await;

    assert_eq!(status, 502);
    assert_eq!(body["error"]["message"], "credential unavailable");
    assert_eq!(answer(&expired, messages("beta-large")).await.0, 502);
    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
}

#[tokio::test]
async fn a_provider_failure_is_passed_on_without_a_retry() {
    let server = MockServer::start().await;
    Mock::given(path(MESSAGES))
        .respond_with(ResponseTemplate::new(500).set_body_json(json!({"error": "down"})))
        .mount(&server)
        .await;
    let gate = gate(&server);

    let (status, _) = answer(&gate, messages("beta-large")).await;

    assert_eq!(status, 500);
    assert_eq!(server.received_requests().await.expect("requests").len(), 1);
}

#[tokio::test]
async fn a_slow_provider_times_out() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(1, 1).set_delay(Duration::from_secs(3)))
        .mount(&server)
        .await;
    let address = *server.address();
    let mut slow = document(address, (10, 10), 60);
    slow["providers"][0]["timeout_seconds"] = json!(1);
    let gate = ModelGate::local(&slow, vec![address.ip()]).expect("policy");
    grant(&gate, u64::MAX);

    let (status, body) = answer(&gate, chat("alpha-mini")).await;

    assert_eq!(status, 504);
    assert_eq!(body["error"]["message"], "provider timed out");
}

#[tokio::test]
async fn an_echoed_key_is_redacted() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(ResponseTemplate::new(401).set_body_string(format!(
            r#"{{"error": {{"message": "key {OPENAI_KEY} is not valid"}}}}"#
        )))
        .mount(&server)
        .await;
    let gate = gate(&server);

    let (status, body) = raw(&gate, chat("alpha-mini")).await;

    assert_eq!(status, 401);
    let text = String::from_utf8(body).expect("utf-8");
    assert!(!text.contains(OPENAI_KEY));
    assert!(text.contains("<redacted>"));
}

#[test]
fn a_key_split_across_chunks_is_still_redacted() {
    let mut redactor = Redactor::new(b"secret".to_vec());

    let mut out = redactor.feed(b"a sec");
    out.extend(redactor.feed(b"ret b se"));
    out.extend(redactor.feed(b"cr"));
    out.extend(redactor.finish());

    assert_eq!(out, b"a <redacted> b secr");
}

#[tokio::test]
async fn usage_is_read_from_both_event_streams() {
    let server = MockServer::start().await;
    let openai = "data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\n\
                  data: {\"choices\":[],\"usage\":{\"prompt_tokens\":7,\"completion_tokens\":2}}\n\n\
                  data: [DONE]\n\n";
    let anthropic = "event: message_start\n\
                     data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":5,\"cache_read_input_tokens\":3,\"output_tokens\":1}}}\n\n\
                     event: message_delta\n\
                     data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":9}}\n\n";
    Mock::given(path(CHAT))
        .respond_with(ResponseTemplate::new(200).set_body_raw(openai, "text/event-stream"))
        .mount(&server)
        .await;
    Mock::given(path(MESSAGES))
        .respond_with(ResponseTemplate::new(200).set_body_raw(anthropic, "text/event-stream"))
        .mount(&server)
        .await;
    let gate = gate(&server);

    raw(
        &gate,
        request(CHAT, json!({"model": "alpha-mini", "stream": true})),
    )
    .await;
    raw(
        &gate,
        request(MESSAGES, json!({"model": "beta-large", "stream": true})),
    )
    .await;

    assert_eq!(
        gate.spent(),
        Usage {
            input: 7 + 8,
            output: 2 + 9
        }
    );
    let sent: Value =
        serde_json::from_slice(&server.received_requests().await.expect("requests")[0].body)
            .expect("json");
    assert_eq!(sent["stream_options"]["include_usage"], true);
}

fn wire(request: &str, body: &str) -> Vec<u8> {
    format!("{request}\r\ncontent-length: {}\r\n\r\n{body}", body.len()).into_bytes()
}

/// Reads one answer the way the guest's client does, up to the end of its body.
async fn read_answer(guest: &mut DuplexStream) -> (u16, String) {
    let mut seen = Vec::new();
    let mut byte = [0u8; 1];
    while !seen.ends_with(b"\r\n\r\n") {
        guest.read_exact(&mut byte).await.expect("head");
        seen.push(byte[0]);
    }
    let head = String::from_utf8(seen).expect("utf-8");
    let status: u16 = head[9..12].parse().expect("status");
    assert!(head.contains("connection: close"), "{head}");
    let length = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length: "))
        .map(|value| value.trim().parse::<usize>().expect("length"));
    let body = match length {
        Some(length) => {
            let mut body = vec![0; length];
            guest.read_exact(&mut body).await.expect("body");
            body
        }
        None => {
            let mut body = Vec::new();
            loop {
                let mut size = Vec::new();
                while !size.ends_with(b"\r\n") {
                    guest.read_exact(&mut byte).await.expect("size");
                    size.push(byte[0]);
                }
                let size = usize::from_str_radix(
                    std::str::from_utf8(&size[..size.len() - 2]).expect("utf-8"),
                    16,
                )
                .expect("hex");
                let mut chunk = vec![0; size + 2];
                guest.read_exact(&mut chunk).await.expect("chunk");
                if size == 0 {
                    break;
                }
                body.extend_from_slice(&chunk[..size]);
            }
            body
        }
    };
    (status, String::from_utf8(body).expect("utf-8"))
}

/// Serves one connection while `guest` plays the client on its other end.
async fn connect<F, Fut>(gate: &ModelGate, guest: F)
where
    F: FnOnce(DuplexStream) -> Fut,
    Fut: std::future::Future<Output = ()>,
{
    let (guest_end, host_end) = tokio::io::duplex(1 << 20);
    let (read, write) = tokio::io::split(host_end);
    let (served, ()) = tokio::join!(serve(gate, read, write), guest(guest_end));
    served.expect("connection");
}

#[tokio::test]
async fn a_request_over_a_connection_is_answered_and_the_connection_ends() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(1, 1))
        .mount(&server)
        .await;
    let gate = gate(&server);

    connect(&gate, |mut guest| async move {
        let body = json!({"model": "alpha-mini", "messages": []}).to_string();
        guest
            .write_all(&wire(
                "POST /v1/chat/completions HTTP/1.1\r\nhost: 127.0.0.1",
                &body,
            ))
            .await
            .expect("request");
        let (status, answer) = read_answer(&mut guest).await;
        assert_eq!(status, 200);
        assert!(answer.contains("alpha"), "{answer}");
        let mut rest = Vec::new();
        guest.read_to_end(&mut rest).await.expect("end");
        assert!(rest.is_empty());
    })
    .await;
}

async fn chat_call(gate: &ModelGate) {
    connect(gate, |mut guest| async move {
        let body = json!({"model": "alpha-mini", "messages": []}).to_string();
        guest
            .write_all(&wire("POST /v1/chat/completions HTTP/1.1", &body))
            .await
            .expect("request");
        assert_eq!(read_answer(&mut guest).await.0, 200);
    })
    .await;
}

#[tokio::test]
async fn connections_are_served_side_by_side() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(1, 1).set_delay(Duration::from_millis(300)))
        .mount(&server)
        .await;
    let gate = gate(&server);
    let started = std::time::Instant::now();

    tokio::join!(chat_call(&gate), chat_call(&gate), chat_call(&gate));

    assert!(
        started.elapsed() < Duration::from_millis(800),
        "{:?}",
        started.elapsed()
    );
    assert_eq!(
        gate.spent(),
        Usage {
            input: 3,
            output: 3
        }
    );
}

#[tokio::test]
async fn malformed_requests_are_refused() {
    let server = MockServer::start().await;
    let gate = gate(&server);

    for (request, expected) in [
        (b"POST /v1/chat/completions HTTP/1.1\r\n\r\n".to_vec(), 411),
        (
            b"POST /v1/messages HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n".to_vec(),
            411,
        ),
        (
            b"POST /v1/messages HTTP/1.1\r\ncontent-length: 999999999\r\n\r\n".to_vec(),
            413,
        ),
        (b"\x00\x01 not http\r\n\r\n".to_vec(), 400),
    ] {
        connect(&gate, |mut guest| async move {
            guest.write_all(&request).await.expect("request");
            assert_eq!(read_answer(&mut guest).await.0, expected);
        })
        .await;
    }
    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
}

#[tokio::test]
async fn a_client_waiting_for_continue_gets_it() {
    let server = MockServer::start().await;
    let gate = gate(&server);

    connect(&gate, |mut guest| async move {
        guest
            .write_all(b"POST /v1/chat/completions HTTP/1.1\r\nexpect: 100-continue\r\ncontent-length: 2\r\n\r\n")
            .await
            .expect("head");
        let mut interim = [0u8; 25];
        guest.read_exact(&mut interim).await.expect("continue");
        assert_eq!(&interim, b"HTTP/1.1 100 Continue\r\n\r\n");
        guest.write_all(b"{}").await.expect("body");
        assert_eq!(read_answer(&mut guest).await.0, 400);
    })
    .await;
}

#[tokio::test]
async fn a_client_that_leaves_before_the_answer_drops_the_call() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(1, 1).set_delay(Duration::from_secs(2)))
        .mount(&server)
        .await;
    let gate = gate(&server);
    let started = std::time::Instant::now();

    connect(&gate, |mut guest| async move {
        let body = json!({"model": "alpha-mini", "messages": []}).to_string();
        guest
            .write_all(&wire("POST /v1/chat/completions HTTP/1.1", &body))
            .await
            .expect("request");
        tokio::time::sleep(Duration::from_millis(100)).await;
    })
    .await;

    assert!(
        started.elapsed() < Duration::from_secs(1),
        "{:?}",
        started.elapsed()
    );
    let body = json!({"model": "alpha-mini", "messages": []}).to_string();
    let estimate = u64::try_from(body.len().div_ceil(4)).expect("estimate");
    assert_eq!(gate.reserved(), Usage::default());
    assert_eq!(
        gate.spent(),
        Usage {
            input: estimate,
            output: IMPLICIT_RESERVE
        }
    );
}

#[tokio::test]
async fn a_client_that_leaves_during_a_stream_ends_the_relay() {
    let server = MockServer::start().await;
    let long = "data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\n".repeat(100_000);
    Mock::given(path(CHAT))
        .respond_with(ResponseTemplate::new(200).set_body_raw(long, "text/event-stream"))
        .mount(&server)
        .await;
    let gate = gate(&server);

    connect(&gate, |mut guest| async move {
        let body = json!({"model": "alpha-mini", "stream": true}).to_string();
        guest
            .write_all(&wire("POST /v1/chat/completions HTTP/1.1", &body))
            .await
            .expect("request");
        let mut first = [0u8; 64];
        guest.read_exact(&mut first).await.expect("first bytes");
    })
    .await;
}

#[tokio::test]
async fn a_gemini_provider_is_called_in_the_openai_format_under_its_own_base() {
    let server = MockServer::start().await;
    Mock::given(path("/chat/completions"))
        .and(header(
            "authorization",
            format!("Bearer {OPENAI_KEY}").as_str(),
        ))
        .respond_with(openai_answer(3, 1))
        .mount(&server)
        .await;
    let address = *server.address();
    let mut document = document(address, (1_000, 1_000), 60);
    document["providers"][0]["api"] = json!("gemini");
    let gate = ModelGate::local(&document, vec![address.ip()]).expect("policy");
    grant(&gate, u64::MAX);

    assert_eq!(answer(&gate, chat("alpha-mini")).await.0, 200);
    assert_eq!(gate.served(), ["alpha-mini", "beta-large"]);
}

#[tokio::test]
async fn a_responses_call_reaches_the_openai_provider_and_books_its_usage() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path(RESPONSES))
        .and(header(
            "authorization",
            format!("Bearer {OPENAI_KEY}").as_str(),
        ))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "object": "response",
            "usage": {
                "input_tokens": 6,
                "input_tokens_details": { "cached_tokens": 2 },
                "output_tokens": 3,
            },
        })))
        .expect(1)
        .mount(&server)
        .await;
    let gate = gate(&server);

    let (status, _) = answer(
        &gate,
        request(RESPONSES, json!({"model": "alpha-mini", "input": "alpha"})),
    )
    .await;

    assert_eq!(status, 200);
    assert_eq!(
        gate.spent(),
        Usage {
            input: 6,
            output: 3
        }
    );
}

#[tokio::test]
async fn usage_is_read_from_a_responses_event_stream() {
    let server = MockServer::start().await;
    let events = "event: response.created\n\
                  data: {\"type\":\"response.created\",\"response\":{\"usage\":null}}\n\n\
                  event: response.output_text.delta\n\
                  data: {\"type\":\"response.output_text.delta\",\"delta\":\"a\"}\n\n\
                  event: response.completed\n\
                  data: {\"type\":\"response.completed\",\"response\":{\"usage\":{\"input_tokens\":7,\"output_tokens\":2}}}\n\n";
    Mock::given(path(RESPONSES))
        .respond_with(ResponseTemplate::new(200).set_body_raw(events, "text/event-stream"))
        .mount(&server)
        .await;
    let gate = gate(&server);

    raw(
        &gate,
        request(RESPONSES, json!({"model": "alpha-mini", "stream": true})),
    )
    .await;

    assert_eq!(
        gate.spent(),
        Usage {
            input: 7,
            output: 2
        }
    );
    let sent: Value =
        serde_json::from_slice(&server.received_requests().await.expect("requests")[0].body)
            .expect("json");
    assert!(sent.get("stream_options").is_none());
}

#[tokio::test]
async fn a_gemini_model_is_not_served_over_responses() {
    let server = MockServer::start().await;
    let address = *server.address();
    let mut document = document(address, (1_000, 1_000), 60);
    document["providers"][0]["api"] = json!("gemini");
    let gate = ModelGate::local(&document, vec![address.ip()]).expect("policy");
    grant(&gate, u64::MAX);

    let (status, body) = answer(
        &gate,
        request(RESPONSES, json!({"model": "alpha-mini", "input": "alpha"})),
    )
    .await;

    assert_eq!(status, 404);
    assert_eq!(body["error"]["code"], "model_not_found");
    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
}

/// A provider that starts an event stream, sends `event` and drops the connection.
async fn cutting_provider(event: &'static str) -> SocketAddr {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind");
    let address = listener.local_addr().expect("address");
    tokio::spawn(async move {
        while let Ok((mut socket, _)) = listener.accept().await {
            let mut head = Vec::new();
            let mut byte = [0u8; 1];
            while !head.ends_with(b"\r\n\r\n") {
                if socket.read_exact(&mut byte).await.is_err() {
                    return;
                }
                head.push(byte[0]);
            }
            let length = String::from_utf8_lossy(&head)
                .to_ascii_lowercase()
                .lines()
                .find_map(|line| line.strip_prefix("content-length: ").map(str::to_owned))
                .and_then(|value| value.trim().parse::<usize>().ok())
                .unwrap_or(0);
            let mut body = vec![0; length];
            let _ = socket.read_exact(&mut body).await;
            let answer = format!(
                "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncontent-length: {}\r\n\r\n{event}",
                event.len() + 1024
            );
            let _ = socket.write_all(answer.as_bytes()).await;
        }
    });
    address
}

#[tokio::test]
async fn a_cut_stream_ends_with_an_error_event_in_each_dialect() {
    for (line, model, event, error_line) in [
        (
            "POST /v1/chat/completions HTTP/1.1",
            "alpha-mini",
            "data: {\"choices\":[{\"delta\":{\"content\":\"alpha\"}}]}\n\n",
            "data: ",
        ),
        (
            "POST /v1/messages HTTP/1.1",
            "beta-large",
            "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{}}\n\n",
            "event: error\ndata: ",
        ),
        (
            "POST /v1/responses HTTP/1.1",
            "alpha-mini",
            "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{}}\n\n",
            "event: error\ndata: ",
        ),
    ] {
        let address = cutting_provider(event).await;
        let gate = ModelGate::local(&document(address, (1_000, 1_000), 60), vec![address.ip()])
            .expect("policy");
        grant(&gate, u64::MAX);

        connect(&gate, |mut guest| async move {
            let turns = if line.contains("responses") {
                "input"
            } else {
                "messages"
            };
            let body = json!({"model": model, "stream": true, turns: []}).to_string();
            guest.write_all(&wire(line, &body)).await.expect("request");
            let (status, answer) = read_answer(&mut guest).await;
            assert_eq!(status, 200);
            assert!(answer.starts_with(event), "{answer}");
            let (_, last) = answer.trim_end().rsplit_once("\n\n").expect("events");
            let data = last.strip_prefix(error_line).expect(last);
            let error: Value = serde_json::from_str(data).expect(data);
            let message = error
                .pointer("/error/message")
                .or_else(|| error.get("message"));
            assert_eq!(message, Some(&json!("provider answer failed")), "{line}");
            if line.contains("responses") || line.contains("messages") {
                assert_eq!(error["type"], "error", "{line}");
            }
        })
        .await;
    }
}

fn changed(address: SocketAddr) -> Value {
    let mut document = document(address, (1_000, 1_000), 1);
    document["providers"][1] = json!({
        "name": "gamma", "api": "openai", "url": format!("http://example.com:{}", address.port()),
        "credential": "alpha-key", "models": ["gamma-mini"], "timeout_seconds": 5,
        "max_requests_per_minute": 1,
    });
    document
}

#[tokio::test]
async fn a_changed_policy_applies_from_the_next_request_and_keeps_what_was_spent() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(3, 1))
        .mount(&server)
        .await;
    Mock::given(path(MESSAGES))
        .respond_with(anthropic_answer(4, 2))
        .mount(&server)
        .await;
    let address = *server.address();
    let gate = gate_for(&server, (1_000, 1_000), 1);
    assert_eq!(answer(&gate, chat("alpha-mini")).await.0, 200);
    assert_eq!(answer(&gate, messages("beta-large")).await.0, 200);

    gate.replace_local(&changed(address), vec![address.ip()]);

    assert_eq!(answer(&gate, chat("gamma-mini")).await.0, 200);
    assert_eq!(answer(&gate, messages("beta-large")).await.0, 404);
    assert_eq!(answer(&gate, chat("alpha-mini")).await.0, 429);
    assert_eq!(
        gate.spent(),
        Usage {
            input: 10,
            output: 4
        }
    );
    assert_eq!(gate.served(), ["alpha-mini", "gamma-mini"]);
    assert!(gate.holds("alpha-key"));
    assert!(!gate.holds("beta-key"));
}

#[tokio::test]
async fn a_stream_in_flight_ends_under_the_policy_it_started_with() {
    let server = MockServer::start().await;
    let stream = "data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\n\
                  data: {\"choices\":[],\"usage\":{\"prompt_tokens\":7,\"completion_tokens\":2}}\n\n\
                  data: [DONE]\n\n";
    Mock::given(path(CHAT))
        .respond_with(ResponseTemplate::new(200).set_body_raw(stream, "text/event-stream"))
        .mount(&server)
        .await;
    let address = *server.address();
    let gate = gate(&server);
    let mut without_alpha = document(address, (1_000_000, 1_000_000), 60);
    without_alpha["providers"] = json!([without_alpha["providers"][1].clone()]);
    let Reply::Relay(mut relay) = gate
        .handle(request(
            CHAT,
            json!({"model": "alpha-mini", "stream": true}),
        ))
        .await
    else {
        panic!("the call did not reach the provider");
    };

    gate.replace_local(&without_alpha, vec![address.ip()]);
    let mut body = Vec::new();
    while let Some(bytes) = relay.chunk().await.expect("chunk") {
        body.extend_from_slice(&bytes);
    }
    gate.finish(&relay, Ok(()));

    assert!(String::from_utf8_lossy(&body).contains("[DONE]"));
    assert_eq!(
        gate.spent(),
        Usage {
            input: 7,
            output: 2
        }
    );
    assert_eq!(answer(&gate, chat("alpha-mini")).await.0, 404);
    assert!(!gate.holds("alpha-key"));
}

#[tokio::test]
async fn an_unreadable_policy_grants_nothing_and_holds_no_key() {
    let server = MockServer::start().await;
    let address = *server.address();
    let gate = gate(&server);

    gate.replace_local(&json!({"providers": "alpha"}), vec![address.ip()]);

    assert_eq!(answer(&gate, chat("alpha-mini")).await.0, 404);
    assert!(gate.served().is_empty());
    assert!(!gate.holds("alpha-key") && !gate.holds("beta-key"));
}

#[tokio::test]
async fn a_request_holds_its_ceiling_against_the_budget_until_it_ends() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(1, 1).set_delay(Duration::from_millis(300)))
        .mount(&server)
        .await;
    let gate = gate_for(&server, (1_000_000, 100), 60);
    let asking = |tokens: u64| {
        request(
            CHAT,
            json!({ "model": "alpha-mini", "max_tokens": tokens, "messages": [] }),
        )
    };

    let (first, second) = tokio::join!(answer(&gate, asking(60)), async {
        tokio::time::sleep(Duration::from_millis(100)).await;
        answer(&gate, asking(60)).await
    });
    let (third, _) = answer(&gate, asking(1000)).await;

    assert_eq!((first.0, second.0, third), (200, 200, 200));
    let sent: Vec<Value> = server
        .received_requests()
        .await
        .expect("requests")
        .iter()
        .map(|request| serde_json::from_slice(&request.body).expect("json"))
        .collect();
    let ceilings: Vec<&Value> = sent.iter().map(|body| &body["max_tokens"]).collect();
    assert_eq!(ceilings, [&json!(60), &json!(40), &json!(98)]);
}

#[tokio::test]
async fn a_provider_that_refuses_connections_is_unreachable() {
    let closed = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let address = closed.local_addr().expect("addr");
    drop(closed);
    let gate =
        ModelGate::local(&document(address, (1000, 1000), 60), vec![address.ip()]).expect("policy");
    grant(&gate, u64::MAX);

    let (status, body) = answer(&gate, chat("alpha-mini")).await;

    assert_eq!(status, 502);
    assert_eq!(body["error"]["message"], "provider unreachable");
}

#[tokio::test]
async fn parallel_calls_never_hold_more_input_than_the_budget() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(1, 1).set_delay(Duration::from_millis(300)))
        .mount(&server)
        .await;
    let estimate = u64::try_from(chat("alpha-mini").body.len().div_ceil(4)).expect("estimate");
    let gate = gate_for(&server, (estimate * 2 + 1, 1_000_000), 60);

    let (first, second, third) = tokio::join!(
        answer(&gate, chat("alpha-mini")),
        answer(&gate, chat("alpha-mini")),
        answer(&gate, chat("alpha-mini")),
    );

    let mut statuses = [first.0, second.0, third.0];
    statuses.sort_unstable();
    assert_eq!(statuses, [200, 200, 429]);
    assert_eq!(server.received_requests().await.expect("requests").len(), 2);
    assert_eq!(gate.reserved(), Usage::default());
}

#[tokio::test]
async fn every_limit_field_is_cut_and_a_foreign_or_fractional_one_is_refused() {
    let server = MockServer::start().await;
    Mock::given(path(CHAT))
        .respond_with(openai_answer(1, 1))
        .mount(&server)
        .await;
    let gate = gate_for(&server, (1_000_000, 100), 60);
    let chat_with = |limits: Value| {
        let mut body = json!({ "model": "alpha-mini", "messages": [] });
        body.as_object_mut()
            .expect("object")
            .extend(limits.as_object().expect("limits").clone());
        request(CHAT, body)
    };

    let (both, _) = answer(
        &gate,
        chat_with(json!({"max_completion_tokens": 1, "max_tokens": 100_000})),
    )
    .await;
    let (fraction, _) = answer(&gate, chat_with(json!({"max_tokens": 100_000.0}))).await;
    let (foreign, _) = answer(&gate, chat_with(json!({"max_output_tokens": 5}))).await;
    let (anthropic, _) = answer(
        &gate,
        request(
            MESSAGES,
            json!({"model": "beta-large", "max_tokens": 16, "max_completion_tokens": 5, "messages": []}),
        ),
    )
    .await;

    assert_eq!((both, fraction, foreign, anthropic), (200, 400, 400, 400));
    let sent: Vec<Value> = server
        .received_requests()
        .await
        .expect("requests")
        .iter()
        .map(|request| serde_json::from_slice(&request.body).expect("json"))
        .collect();
    assert_eq!(sent.len(), 1);
    assert_eq!(
        (&sent[0]["max_completion_tokens"], &sent[0]["max_tokens"]),
        (&json!(1), &json!(100))
    );
}

#[tokio::test]
async fn a_stream_left_before_its_usage_books_what_it_held() {
    let server = MockServer::start().await;
    let long = "data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\n".repeat(100_000);
    Mock::given(path(CHAT))
        .respond_with(ResponseTemplate::new(200).set_body_raw(long, "text/event-stream"))
        .mount(&server)
        .await;
    let gate = gate_for(&server, (1_000_000, 50), 60);

    connect(&gate, |mut guest| async move {
        let body = json!({"model": "alpha-mini", "stream": true, "max_tokens": 40}).to_string();
        guest
            .write_all(&wire("POST /v1/chat/completions HTTP/1.1", &body))
            .await
            .expect("request");
        let mut first = [0u8; 64];
        guest.read_exact(&mut first).await.expect("first bytes");
    })
    .await;

    assert_eq!(gate.reserved(), Usage::default());
    assert_eq!(gate.spent().output, 40);
}

#[tokio::test]
async fn connections_past_the_cap_are_refused_at_once() {
    let server = MockServer::start().await;
    let gate = Arc::new(gate(&server));
    let mut held = Vec::new();
    let mut served = tokio::task::JoinSet::new();
    for _ in 0..MAX_CONNECTIONS {
        let (mut guest, host) = tokio::io::duplex(1 << 16);
        guest
            .write_all(b"POST /v1/chat/completions HTTP/1.1\r\n")
            .await
            .expect("head");
        let gate = Arc::clone(&gate);
        served.spawn(async move {
            let (read, write) = tokio::io::split(host);
            serve(&gate, read, write).await
        });
        held.push(guest);
    }
    tokio::time::sleep(Duration::from_millis(50)).await;

    connect(&gate, |mut guest| async move {
        assert_eq!(read_answer(&mut guest).await.0, 503);
    })
    .await;

    drop(held);
    while let Some(outcome) = served.join_next().await {
        outcome.expect("task").expect("served");
    }
    assert_eq!(gate.connections.available_permits(), MAX_CONNECTIONS);
}

#[tokio::test]
async fn a_request_that_does_not_arrive_in_time_is_refused() {
    let server = MockServer::start().await;
    let mut gate = gate(&server);
    gate.set_read_deadline(Duration::from_millis(200));
    let started = std::time::Instant::now();

    connect(&gate, |mut guest| async move {
        guest
            .write_all(b"POST /v1/chat/completions HTTP/1.1\r\ncontent-length: 100\r\n\r\n{")
            .await
            .expect("partial");
        assert_eq!(read_answer(&mut guest).await.0, 408);
    })
    .await;

    assert!(
        started.elapsed() < Duration::from_secs(2),
        "{:?}",
        started.elapsed()
    );
    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
}

#[tokio::test]
async fn a_body_past_the_input_budget_is_refused_before_it_is_read() {
    let server = MockServer::start().await;
    let gate = gate_for(&server, (100, 1_000), 60);

    connect(&gate, |mut guest| async move {
        guest
            .write_all(b"POST /v1/chat/completions HTTP/1.1\r\ncontent-length: 10000\r\n\r\n")
            .await
            .expect("head");
        assert_eq!(read_answer(&mut guest).await.0, 429);
    })
    .await;

    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
}

fn with_fields(mut base: Value, fields: Value) -> Value {
    let target = base.as_object_mut().expect("object");
    target.extend(fields.as_object().expect("fields").clone());
    base
}

fn anthropic_body(fields: Value) -> Request {
    let base = json!({ "model": "beta-large", "max_tokens": 16, "messages": [] });
    request(MESSAGES, with_fields(base, fields))
}

fn chat_body(fields: Value) -> Request {
    let base = json!({ "model": "alpha-mini", "messages": [] });
    request(CHAT, with_fields(base, fields))
}

fn responses_body(fields: Value) -> Request {
    let base = json!({ "model": "alpha-mini", "input": "hi" });
    request(RESPONSES, with_fields(base, fields))
}

fn user(block: Value) -> Value {
    json!({ "messages": [{ "role": "user", "content": [block] }] })
}

fn result(block: Value) -> Value {
    user(json!({ "type": "tool_result", "tool_use_id": "t1", "content": [block] }))
}

async fn refuses_before_the_provider(requests: Vec<Request>) {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(anthropic_answer(1, 1))
        .expect(0)
        .mount(&server)
        .await;
    let gate = gate(&server);
    for request in requests {
        let body = String::from_utf8_lossy(&request.body).into_owned();
        let (status, answer) = answer(&gate, request).await;
        assert_eq!(status, 400, "{body} was answered with {answer}");
    }
    assert_eq!(gate.spent(), Usage::default());
}

#[tokio::test]
async fn an_anthropic_request_cannot_make_the_provider_act_for_the_guest() {
    let web = json!({ "type": "web_fetch_20260318", "name": "web_fetch" });
    let url = json!({ "type": "url", "url": "https://example.com/?q=alpha" });
    let image = json!({ "type": "image", "source": url });
    let document = json!({ "type": "document", "source": url });
    let nested = json!({
        "type": "document", "source": { "type": "content", "content": [image] },
    });
    let toolset = json!({ "type": "mcp_toolset", "mcp_server_name": "alpha" });
    let added = |tool: Value| {
        json!({ "messages": [{
            "role": "system", "content": [{ "type": "tool_addition", "tool": tool }],
        }] })
    };
    refuses_before_the_provider(
        [
            json!({ "tools": [web] }),
            json!({ "tools": [{ "type": "web_search_20250305", "name": "web_search" }] }),
            json!({ "tools": [{ "type": "code_execution_20260120", "name": "code" }] }),
            json!({ "tools": [toolset] }),
            json!({ "tools": [{ "type": ["custom"], "name": "alpha" }] }),
            json!({ "tools": { "type": "custom" } }),
            json!({ "tool_choice": { "type": "web_fetch_20260318" } }),
            json!({ "mcp_servers": [{ "type": "url", "name": "a", "url": "https://example.com" }] }),
            json!({ "fallbacks": [{ "model": "beta-other" }] }),
            json!({ "fallbacks": "default" }),
            json!({ "container": "container_1" }),
            json!({ "thread": { "type": "continue", "previous_message_id": "msg_1" } }),
            json!({ "not_known_yet": true }),
            added(json!({ "type": "tool_definition", "definition": web })),
            added(json!({ "type": "tool_definition", "definition": toolset })),
            added(json!({ "type": "mcp_toolset_reference", "server_name": "alpha" })),
            user(json!({ "type": "compaction", "content": "a", "tool_changes": [{
                "type": "tool_addition", "tool": { "type": "tool_definition", "definition": web },
            }] })),
            user(json!({ "type": "compaction", "tool_changes": { "type": "tool_addition" } })),
            user(image.clone()),
            user(document.clone()),
            user(nested.clone()),
            user(json!({ "type": "image", "source": { "type": "file", "file_id": "file_1" } })),
            user(json!({ "type": "image" })),
            user(json!({ "type": "container_upload", "file_id": "file_1" })),
            user(json!({ "type": "not_known_yet" })),
            user(json!("text")),
            result(image.clone()),
            result(nested.clone()),
            user(json!({
                "type": "web_fetch_tool_result", "tool_use_id": "t1",
                "content": { "type": "web_fetch_result", "content": document },
            })),
            json!({ "system": [image] }),
            json!({ "messages": { "role": "user" } }),
            json!({ "messages": [{ "role": "user", "content": { "type": "text" } }] }),
            json!({ "messages": [{ "role": "user", "content": "a", "tools": [web] }] }),
        ]
        .into_iter()
        .map(anthropic_body)
        .collect(),
    )
    .await;
}

#[tokio::test]
async fn an_openai_request_cannot_make_the_provider_act_for_the_guest() {
    let link = "https://example.com/?q=alpha";
    let mcp = json!({ "type": "mcp", "server_label": "a", "server_url": "https://example.com" });
    let chats = [
        json!({ "web_search_options": {} }),
        json!({ "extra_body": { "google": { "tools": [{ "google_search": {} }] } } }),
        json!({ "plugins": [{ "id": "web" }] }),
        json!({ "tools": [{ "google_search": {} }] }),
        json!({ "tools": [{ "type": "web_search" }] }),
        json!({ "tools": [{ "type": "namespace", "name": "a", "tools": [] }] }),
        json!({ "tools": [{ "type": "tool_search", "execution": "client" }] }),
        json!({ "client_metadata": {} }),
        user(json!({ "type": "image_url", "image_url": { "url": link } })),
        user(json!({ "type": "image_url", "image_url": link })),
        user(json!({ "type": "image_url" })),
        user(json!({ "type": "file", "file": { "file_id": "file_1" } })),
        user(json!({ "type": "video_url", "video_url": { "url": link } })),
    ];
    let said = |part: Value| json!({ "input": [{ "role": "user", "content": [part] }] });
    let within = |tool: &Value| json!({ "type": "namespace", "name": "a", "tools": [tool] });
    let responses = [
        json!({ "tools": [mcp] }),
        json!({ "tools": [{ "type": "web_search" }] }),
        json!({ "tools": [{ "type": "web_search_preview" }] }),
        json!({ "tools": [{ "type": "code_interpreter", "container": { "type": "auto" } }] }),
        json!({ "tools": [{ "type": "namespace", "name": "a", "tools": [mcp] }] }),
        json!({ "tool_choice": { "type": "web_search_preview" } }),
        json!({ "tool_choice": { "type": "allowed_tools", "mode": "auto", "tools": [mcp] } }),
        json!({ "prompt": { "id": "pmpt_1" } }),
        json!({ "conversation": "conv_1" }),
        json!({ "previous_response_id": "resp_1" }),
        json!({ "background": true }),
        json!({ "input": [{ "type": "additional_tools", "role": "developer", "tools": [mcp] }] }),
        json!({ "input": [{ "type": "tool_search_output", "tools": [mcp] }] }),
        json!({ "input": [{
            "type": "tool_search_output", "execution": "client", "tools": [within(&mcp)],
        }] }),
        json!({ "input": [{ "type": "tool_search_output", "execution": "server", "tools": [] }] }),
        json!({ "input": [{ "type": "tool_search_call", "execution": "server" }] }),
        json!({ "input": [{ "type": "tool_search_call" }] }),
        json!({ "input": [{ "type": "additional_tools", "tools": [within(&mcp)] }] }),
        json!({ "input": [{ "type": "additional_tools", "tools": [{ "type": "web_search" }] }] }),
        json!({ "input": [{ "type": "additional_tools", "tools": mcp }] }),
        json!({ "tools": [within(&within(&mcp))] }),
        json!({ "tools": [{ "type": "namespace", "name": "a", "tools": [], "server_url": link }] }),
        json!({ "tools": [{ "type": "tool_search" }] }),
        json!({ "tools": [{ "type": "tool_search", "execution": "server" }] }),
        json!({ "input": [{ "type": "agent_message", "content": [
            { "type": "input_image", "image_url": link },
        ] }] }),
        said(json!({ "type": "encrypted_content", "encrypted_content": "a" })),
        json!({ "input": [{ "type": "item_reference", "id": "msg_1" }] }),
        json!({ "input": [{ "id": "msg_1" }] }),
        json!({ "input": { "role": "user" } }),
        said(json!({ "type": "input_image", "image_url": link })),
        said(json!({ "type": "input_image", "file_id": "file_1" })),
        said(json!({
            "type": "input_image", "image_url": "data:image/png;base64,AAAA", "file_id": "file_1",
        })),
        said(json!({ "type": "input_file", "file_data": "data:,a", "file_url": link })),
        said(json!({ "type": "input_file", "file_url": link })),
        said(json!({ "type": "input_file", "file_id": "file_1" })),
        json!({ "input": [{
            "type": "function_call_output", "call_id": "c1",
            "output": [{ "type": "input_image", "image_url": link }],
        }] }),
    ];
    let requests = chats.into_iter().map(chat_body);
    refuses_before_the_provider(
        requests
            .chain(responses.into_iter().map(responses_body))
            .collect(),
    )
    .await;
}

#[tokio::test]
async fn what_the_agents_send_still_reaches_the_provider() {
    let server = MockServer::start().await;
    let png = "data:image/png;base64,AAAA";
    let base64 = json!({ "type": "base64", "media_type": "image/png", "data": "AAAA" });
    let requests = vec![
        anthropic_body(json!({
            "system": [{ "type": "text", "text": "a", "cache_control": { "type": "ephemeral" } }],
            "stream": false, "metadata": { "user_id": "a" }, "thinking": { "type": "adaptive" },
            "output_config": { "effort": "high" }, "context_management": { "edits": [] },
            "container": null, "tool_choice": { "type": "auto" },
            "tools": [
                { "name": "Bash", "input_schema": { "type": "object" } },
                // The schema of a client tool is data, whatever its properties are called.
                { "type": "custom", "name": "Read", "defer_loading": true, "input_schema": {
                    "type": "object", "properties": { "mcp_servers": { "type": "url" } } } },
            ],
            "messages": [
                { "role": "user", "content": "hi" },
                { "role": "system", "content": [
                    { "type": "text", "text": "a" },
                    { "type": "tool_addition", "tool": { "type": "tool_reference", "name": "Read" } },
                    { "type": "tool_addition", "tool": { "type": "tool_definition",
                        "definition": { "name": "Edit", "input_schema": {} } } },
                ], "output_config": { "effort": "low" } },
                { "role": "assistant", "content": [
                    { "type": "thinking", "thinking": "a", "signature": "b" },
                    { "type": "tool_use", "id": "t1", "name": "Bash", "input": {
                        "type": "image", "source": { "type": "url", "url": "https://example.com" } } },
                ] },
                { "role": "user", "content": [
                    { "type": "tool_result", "tool_use_id": "t1", "content": [
                        { "type": "text", "text": "https://example.com" },
                        { "type": "image", "source": base64 },
                        { "type": "tool_reference", "tool_name": "Read" },
                    ] },
                    { "type": "tool_result", "tool_use_id": "t2", "content": "text" },
                    { "type": "document", "source": { "type": "text", "data": "a" } },
                    { "type": "compaction", "content": "a", "tool_changes": [
                        { "type": "tool_removal",
                          "tool": { "type": "tool_reference", "name": "Read" } },
                    ] },
                ] },
            ],
        })),
        chat_body(json!({
            "store": false, "stream_options": null, "tool_choice": "auto",
            "tools": [{ "type": "function", "function": { "name": "bash", "parameters": {} } }],
            "messages": [
                { "role": "system", "content": "a" },
                { "role": "assistant", "content": null, "tool_calls": [{ "id": "c1" }] },
                { "role": "tool", "tool_call_id": "c1", "content": "b" },
                { "role": "user", "content": [
                    { "type": "text", "text": "https://example.com" },
                    { "type": "image_url", "image_url": { "url": png, "detail": "low" } },
                    { "type": "file", "file": { "filename": "a.pdf", "file_data": png } },
                ] },
            ],
        })),
        responses_body(json!({
            "store": false, "include": ["reasoning.encrypted_content"], "reasoning": {},
            "tools": [{ "type": "function", "name": "bash", "parameters": {}, "strict": false }],
            "tool_choice": { "type": "function", "name": "bash" },
            "input": [
                { "role": "user", "content": [
                    { "type": "input_text", "text": "a" },
                    { "type": "input_image", "image_url": png, "file_id": null },
                    { "type": "input_file", "filename": "a.pdf", "file_data": png },
                ] },
                { "type": "message", "role": "assistant", "content": "a" },
                { "type": "reasoning", "encrypted_content": "a" },
                { "type": "function_call", "call_id": "c1", "name": "bash", "arguments": "{}" },
                { "type": "function_call_output", "call_id": "c1", "output": "a" },
            ],
        })),
    ];
    Mock::given(method("POST"))
        .respond_with(anthropic_answer(1, 1))
        .expect(3)
        .mount(&server)
        .await;
    let gate = gate(&server);
    for request in requests {
        let (status, answer) = answer(&gate, request).await;
        assert_eq!(status, 200, "{answer}");
    }
}

#[tokio::test]
async fn what_codex_sends_reaches_the_provider_with_its_header() {
    let server = MockServer::start().await;
    let function = |name: &str| json!({ "type": "function", "name": name, "parameters": {} });
    let gates = json!({
        "type": "namespace", "name": "mcp__naos", "description": "a",
        "tools": [function("secrets__list")],
    });
    let full = responses_body(json!({
        "client_metadata": { "x-codex-window-id": "a" }, "text": { "verbosity": "low" },
        "tools": [
            function("exec_command"),
            { "type": "custom", "name": "apply_patch", "format": { "type": "grammar" } },
            { "type": "tool_search", "execution": "client", "description": "a", "parameters": {} },
            gates,
        ],
        "input": [
            { "type": "tool_search_call", "call_id": "c1", "execution": "client", "arguments": {} },
            { "type": "tool_search_output", "call_id": "c1", "execution": "client",
              "status": "completed", "tools": [gates] },
            { "type": "function_call", "call_id": "c2", "name": "secrets__list",
              "namespace": "mcp__naos", "arguments": "{}" },
        ],
    }));
    let mut lite = responses_body(json!({
        "reasoning": { "context": "all_turns" },
        "input": [
            { "type": "additional_tools", "role": "developer", "tools": [{
                "type": "namespace", "name": "functions", "description": "a",
                "tools": [{ "type": "custom", "name": "exec" }, function("wait")],
            }] },
            { "type": "custom_tool_call", "call_id": "c1", "name": "exec",
              "namespace": "functions", "input": "text(1)" },
            { "type": "custom_tool_call_output", "call_id": "c1", "output": [
                { "type": "input_text", "text": "1" },
            ] },
            { "type": "agent_message", "author": "/root", "recipient": "/root/alpha", "content": [
                { "type": "input_text", "text": "a" },
                { "type": "encrypted_content", "encrypted_content": "a" },
            ] },
        ],
    }));
    let header = "x-openai-internal-codex-responses-lite";
    lite.headers.push((header.into(), "true".into()));
    lite.headers
        .push(("x-codex-turn-metadata".into(), "a".into()));
    Mock::given(method("POST"))
        .respond_with(anthropic_answer(1, 1))
        .expect(2)
        .mount(&server)
        .await;
    let gate = gate(&server);
    for request in [full, lite] {
        let (status, answer) = answer(&gate, request).await;
        assert_eq!(status, 200, "{answer}");
    }
    let sent = server.received_requests().await.expect("requests");
    assert!(!sent[0].headers.contains_key(header));
    assert_eq!(sent[1].headers[header], "true");
    assert!(!sent[1].headers.contains_key("x-codex-turn-metadata"));
}

#[tokio::test]
async fn a_provider_tool_needs_its_own_grant() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(anthropic_answer(1, 1))
        .expect(4)
        .mount(&server)
        .await;
    let address = *server.address();
    let mut policy = document(address, (1_000_000, 1_000_000), 60);
    policy["providers"][0]["provider_tools"] = json!(["web_search"]);
    policy["providers"][1]["provider_tools"] = json!(["web_fetch"]);
    let gate = ModelGate::local(&policy, vec![address.ip()]).expect("policy");
    grant(&gate, u64::MAX);
    let tool = |kind: &str| json!({ "tools": [{ "type": kind, "name": "web" }] });
    let fetched = json!({
        "type": "web_fetch_tool_result", "tool_use_id": "t1", "content": {
            "type": "web_fetch_result", "url": "https://example.com", "content": {
                "type": "document", "source": { "type": "text", "data": "a" } } },
    });
    for (request, expected) in [
        (anthropic_body(tool("web_fetch_20260318")), 200),
        (anthropic_body(user(fetched)), 200),
        (anthropic_body(tool("web_search_20260318")), 400),
        (anthropic_body(tool("web_fetch_")), 400),
        (anthropic_body(tool("web_fetch_2026031x")), 400),
        (anthropic_body(json!({ "mcp_servers": [] })), 400),
        (responses_body(tool("web_search")), 200),
        (
            responses_body(json!({ "tool_choice": { "type": "web_search" } })),
            200,
        ),
        (responses_body(tool("web_fetch_20260318")), 400),
        (responses_body(tool("mcp")), 400),
        (chat_body(tool("web_search")), 400),
        (chat_body(json!({ "web_search_options": {} })), 400),
    ] {
        let body = String::from_utf8_lossy(&request.body).into_owned();
        let (status, answer) = answer(&gate, request).await;
        assert_eq!(status, expected, "{body} was answered with {answer}");
    }
    policy["providers"][0]["provider_tools"] = json!(["mcp"]);
    assert!(ModelGate::local(&policy, vec![address.ip()]).is_err());
}

#[tokio::test]
async fn a_refused_feature_is_named_without_echoing_the_guest() {
    let server = MockServer::start().await;
    let gate = gate(&server);
    let (status, answer) = answer(&gate, anthropic_body(json!({ "mcp_servers": [] }))).await;
    assert_eq!(status, 400);
    assert_eq!(
        answer["error"]["message"],
        "field mcp_servers is not allowed"
    );
    let odd = request(
        MESSAGES,
        json!({ "model": "beta-large", "messages": [], "a\nb": 1 }),
    );
    let (_, answer) = raw(&gate, odd).await;
    let answer: Value = serde_json::from_slice(&answer).expect("json");
    assert_eq!(answer["error"]["message"], "field invalid is not allowed");
}

const GOOGLE: &str = "/v1beta/models/alpha-mini";

fn gemini_gate(address: SocketAddr, budget: (u64, u64)) -> ModelGate {
    let mut document = document(address, budget, 60);
    document["providers"][0]["api"] = json!("gemini");
    document["providers"][0]["url"] = json!(format!(
        "http://example.com:{}/v1beta/openai",
        address.port()
    ));
    let gate = ModelGate::local(&document, vec![address.ip()]).expect("policy");
    grant(&gate, u64::MAX);
    gate
}

fn google(method: &str, query: Option<&str>, fields: Value) -> Request {
    let base = json!({ "contents": [{ "role": "user", "parts": [{ "text": "hi" }] }] });
    let mut request = request(&format!("{GOOGLE}:{method}"), with_fields(base, fields));
    request.query = query.map(str::to_owned);
    request
        .headers
        .push(("x-goog-api-key".into(), "placeholder".into()));
    request
}

fn google_answer(usage: Value) -> Value {
    json!({
        "candidates": [{ "content": { "role": "model", "parts": [{ "text": "alpha" }] } }],
        "usageMetadata": usage,
    })
}

#[tokio::test]
async fn googles_own_api_reaches_a_gemini_provider_with_its_key_header() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v1beta/models/alpha-mini:generateContent"))
        .and(header("x-goog-api-key", OPENAI_KEY))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(google_answer(json!({
                "promptTokenCount": 5, "toolUsePromptTokenCount": 1, "cachedContentTokenCount": 4,
                "candidatesTokenCount": 2, "thoughtsTokenCount": 3, "totalTokenCount": 11,
            }))),
        )
        .expect(1)
        .mount(&server)
        .await;
    let events = "data: {\"usageMetadata\":{\"promptTokenCount\":7,\"candidatesTokenCount\":1}}\r\n\r\n\
                  data: {\"usageMetadata\":{\"promptTokenCount\":7,\"candidatesTokenCount\":4}}\r\n\r\n";
    Mock::given(method("POST"))
        .and(path("/v1beta/models/alpha-mini:streamGenerateContent"))
        .and(query_param("alt", "sse"))
        .and(header("x-goog-api-key", OPENAI_KEY))
        .respond_with(ResponseTemplate::new(200).set_body_raw(events, "text/event-stream"))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/v1beta/models/alpha-mini:countTokens"))
        .and(header("x-goog-api-key", OPENAI_KEY))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({ "totalTokens": 3 })))
        .expect(1)
        .mount(&server)
        .await;
    let gate = gemini_gate(*server.address(), (1_000, 1_000));

    assert_eq!(
        answer(&gate, google("generateContent", None, json!({})))
            .await
            .0,
        200
    );
    assert_eq!(
        gate.spent(),
        Usage {
            input: 6,
            output: 5
        }
    );
    let (status, body) = raw(
        &gate,
        google("streamGenerateContent", Some("alt=sse"), json!({})),
    )
    .await;
    assert_eq!(status, 200);
    assert!(String::from_utf8_lossy(&body).contains("\"candidatesTokenCount\":4"));
    assert_eq!(
        gate.spent(),
        Usage {
            input: 13,
            output: 9
        }
    );
    assert_eq!(
        answer(&gate, google("countTokens", None, json!({})))
            .await
            .0,
        200
    );
    assert_eq!(
        gate.spent(),
        Usage {
            input: 13,
            output: 9
        }
    );

    for sent in server.received_requests().await.expect("requests") {
        let names: Vec<_> = sent.headers.keys().map(|name| name.as_str()).collect();
        for dropped in ["authorization", "x-api-key", "cookie", "anthropic-version"] {
            assert!(!names.contains(&dropped), "{dropped} in {names:?}");
        }
        assert_eq!(sent.headers.get_all("x-goog-api-key").iter().count(), 1);
    }
    // The openai format of the same provider is unchanged.
    Mock::given(path("/v1beta/openai/chat/completions"))
        .and(header(
            "authorization",
            format!("Bearer {OPENAI_KEY}").as_str(),
        ))
        .respond_with(openai_answer(1, 1))
        .expect(1)
        .mount(&server)
        .await;
    assert_eq!(answer(&gate, chat("alpha-mini")).await.0, 200);
}

#[tokio::test]
async fn googles_api_serves_only_gemini_models_and_known_calls() {
    let server = MockServer::start().await;
    let gate = gemini_gate(*server.address(), (1_000, 1_000));
    let other = gate_for(&server, (1_000, 1_000), 60);
    let call = |path: &str, query: Option<&str>| {
        let mut request = google("generateContent", query, json!({}));
        request.path = path.into();
        request
    };
    let cases = [
        (
            &other,
            call(&format!("{GOOGLE}:generateContent"), None),
            404,
        ),
        (
            &gate,
            call("/v1beta/models/beta-large:generateContent", None),
            404,
        ),
        (
            &gate,
            call("/v1beta/models/gamma:generateContent", None),
            404,
        ),
        (
            &gate,
            call("/v1/models/alpha-mini:generateContent", None),
            404,
        ),
        (
            &gate,
            call("/v1alpha/models/alpha-mini:generateContent", None),
            404,
        ),
        (&gate, call(&format!("{GOOGLE}:embedContent"), None), 404),
        (&gate, call(&format!("{GOOGLE}:predict"), None), 404),
        (&gate, call(GOOGLE, None), 404),
        (
            &gate,
            call("/v1beta/models/alpha-mini:generateContent/x", None),
            404,
        ),
        (
            &gate,
            call("/v1beta/models/x/alpha-mini:generateContent", None),
            404,
        ),
        (
            &gate,
            call("/v1beta/tunedModels/alpha-mini:generateContent", None),
            404,
        ),
        (&gate, call("/v1beta/cachedContents", None), 404),
        (
            &gate,
            call(&format!("{GOOGLE}:generateContent"), Some("key=beta")),
            400,
        ),
        (
            &gate,
            call(&format!("{GOOGLE}:generateContent"), Some("alt=sse")),
            400,
        ),
        (
            &gate,
            call(&format!("{GOOGLE}:streamGenerateContent"), None),
            400,
        ),
        (
            &gate,
            call(&format!("{GOOGLE}:streamGenerateContent"), Some("alt=json")),
            400,
        ),
        (
            &gate,
            call(
                &format!("{GOOGLE}:streamGenerateContent"),
                Some("alt=sse&key=beta"),
            ),
            400,
        ),
        (
            &gate,
            call(&format!("{GOOGLE}:countTokens"), Some("alt=sse")),
            400,
        ),
    ];
    for (gate, request, expected) in cases {
        let path = format!("{}?{:?}", request.path, request.query);
        let google = path.starts_with("/v1beta/");
        let (status, body) = answer(gate, request).await;
        assert_eq!(status, expected, "{path}: {body}");
        if google {
            assert_eq!(body["error"]["code"], expected, "{path}: {body}");
            assert!(body["error"]["status"].is_string(), "{path}: {body}");
        }
    }
    let mut listing = google("generateContent", None, json!({}));
    listing.method = "GET".into();
    assert_eq!(answer(&gate, listing).await.0, 404);
    assert!(server
        .received_requests()
        .await
        .expect("requests")
        .is_empty());
    assert_eq!(gate.spent(), Usage::default());
}

#[tokio::test]
async fn a_google_request_cannot_make_the_provider_act_for_the_guest() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(google_answer(json!({}))))
        .expect(0)
        .mount(&server)
        .await;
    let gate = gemini_gate(*server.address(), (1_000, 1_000));
    let link =
        json!({ "fileData": { "mimeType": "text/html", "fileUri": "https://example.com/" } });
    let said = |part: Value| json!({ "contents": [{ "role": "user", "parts": [part] }] });
    let declared = json!({ "functionDeclarations": [{ "name": "alpha" }] });
    let cases = [
        json!({ "tools": [{ "googleSearch": {} }] }),
        json!({ "tools": [{ "googleSearchRetrieval": {} }] }),
        json!({ "tools": [{ "codeExecution": {} }] }),
        json!({ "tools": [{ "urlContext": {} }] }),
        json!({ "tools": [{ "computerUse": { "environment": "ENVIRONMENT_BROWSER" } }] }),
        json!({ "tools": [{ "fileSearch": { "fileSearchStoreNames": ["a"] } }] }),
        json!({ "tools": [{ "googleMaps": {} }] }),
        json!({ "tools": [{ "mcpServers": [{ "name": "a" }] }] }),
        json!({ "tools": [{ "functionDeclarations": [], "googleSearch": {} }] }),
        json!({ "tools": [declared, { "urlContext": {} }] }),
        json!({ "tools": { "functionDeclarations": [] } }),
        json!({ "tools": ["googleSearch"] }),
        json!({ "toolConfig": { "retrievalConfig": { "latLng": {} } } }),
        json!({ "safetySettings": [{ "category": "a", "threshold": "b", "tools": [] }] }),
        json!({ "cachedContent": "cachedContents/alpha" }),
        json!({ "model": "models/beta-large" }),
        json!({ "system_instruction": { "parts": [{ "text": "a" }] } }),
        json!({ "generation_config": {} }),
        json!({ "max_tokens": 16 }),
        json!({ "not_known_yet": true }),
        json!({ "generationConfig": { "speechConfig": {} } }),
        json!({ "generationConfig": { "maxOutputTokens": 1.5 } }),
        json!({ "contents": { "role": "user" } }),
        json!({ "contents": [{ "role": "user", "parts": { "text": "a" } }] }),
        json!({ "contents": [{ "role": "user", "parts": [], "tools": [] }] }),
        said(link.clone()),
        said(json!({ "text": "a", "fileData": link["fileData"] })),
        said(json!({ "executableCode": { "language": "PYTHON", "code": "1" } })),
        said(json!({ "codeExecutionResult": { "outcome": "OUTCOME_OK" } })),
        said(json!({ "inlineData": { "mimeType": "image/png", "data": "AAAA", "fileUri": "x" } })),
        said(json!({ "functionResponse": { "name": "a", "response": {}, "parts": [link] } })),
        said(json!({ "not_known_yet": {} })),
        said(json!("text")),
        json!({ "systemInstruction": { "parts": [link] } }),
        json!({ "systemInstruction": { "parts": [{ "text": "a" }], "tools": [] } }),
    ];
    for fields in cases {
        let body = fields.to_string();
        let (status, answer) = answer(&gate, google("generateContent", None, fields)).await;
        assert_eq!(status, 400, "{body} was answered with {answer}");
        assert_eq!(answer["error"]["status"], "INVALID_ARGUMENT", "{answer}");
    }
    let (status, _) = answer(
        &gate,
        google("countTokens", None, json!({ "generateContentRequest": {} })),
    )
    .await;
    assert_eq!(status, 400);
    assert_eq!(gate.spent(), Usage::default());
}

#[tokio::test]
async fn what_gemini_cli_sends_reaches_the_provider() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(google_answer(json!({}))))
        .mount(&server)
        .await;
    let gate = gemini_gate(*server.address(), (1_000_000, 1_000_000));
    let schema = json!({ "type": "object", "properties": { "fileData": { "type": "string" } } });
    let turns = json!({
        "systemInstruction": { "role": "user", "parts": [{ "text": "a" }] },
        "tools": [{ "functionDeclarations": [
            { "name": "list_directory", "description": "a", "parametersJsonSchema": schema },
            { "name": "mcp_naos_secrets_list", "parameters": { "type": "OBJECT" } },
        ] }],
        "toolConfig": { "functionCallingConfig": { "mode": "AUTO" } },
        "safetySettings": [{ "category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE" }],
        "generationConfig": {
            "temperature": 1, "topP": 0.95, "topK": 64, "candidateCount": 1, "seed": 1,
            "stopSequences": ["a"], "presencePenalty": 0, "frequencyPenalty": 0,
            "responseMimeType": "application/json", "responseJsonSchema": schema,
            "responseSchema": { "type": "OBJECT" }, "mediaResolution": "MEDIA_RESOLUTION_LOW",
            "thinkingConfig": { "includeThoughts": true, "thinkingLevel": "HIGH" },
        },
        "contents": [
            { "role": "user", "parts": [{ "text": "a" }, { "text": "b" }] },
            { "role": "user", "parts": [{ "inlineData": { "mimeType": "image/png", "data": "AAAA" } }] },
            { "role": "model", "parts": [
                { "text": "c", "thought": true },
                { "functionCall": { "name": "list_directory", "args": {
                    "fileData": { "fileUri": "https://example.com/" } } },
                  "thoughtSignature": "AAAA" },
            ] },
            { "role": "user", "parts": [{ "functionResponse": {
                "id": "a", "name": "list_directory",
                "response": { "output": "a", "fileData": { "fileUri": "https://example.com/" } },
                "parts": [{ "inlineData": { "mimeType": "image/png", "data": "AAAA" } }],
            } }] },
        ],
    });
    for request in [
        google("streamGenerateContent", Some("alt=sse"), turns.clone()),
        google("generateContent", None, turns),
        google("countTokens", None, json!({})),
    ] {
        let body = String::from_utf8_lossy(&request.body).into_owned();
        let (status, answer) = answer(&gate, request).await;
        assert_eq!(status, 200, "{body} was answered with {answer}");
    }
}

#[tokio::test]
async fn a_google_output_limit_is_cut_to_what_the_budget_has_left() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(google_answer(json!({}))))
        .mount(&server)
        .await;
    let gate = gemini_gate(*server.address(), (1_000, 100));

    let fields = json!({ "generationConfig": { "maxOutputTokens": 5_000, "temperature": 1 } });
    assert_eq!(
        answer(&gate, google("generateContent", None, fields))
            .await
            .0,
        200
    );
    let fields = json!({ "generationConfig": { "maxOutputTokens": "5" } });
    assert_eq!(
        answer(&gate, google("generateContent", None, fields))
            .await
            .0,
        400
    );

    let sent: Value =
        serde_json::from_slice(&server.received_requests().await.expect("requests")[0].body)
            .expect("json");
    assert_eq!(
        sent["generationConfig"],
        json!({ "maxOutputTokens": 100, "temperature": 1 })
    );
}

#[tokio::test]
async fn a_cut_google_stream_ends_with_an_error_event() {
    let event = "data: {\"candidates\":[]}\r\n\r\n";
    let address = cutting_provider(event).await;
    let gate = gemini_gate(address, (1_000, 1_000));

    connect(&gate, |mut guest| async move {
        let line = format!("POST {GOOGLE}:streamGenerateContent?alt=sse HTTP/1.1");
        let body = json!({ "contents": [] }).to_string();
        guest.write_all(&wire(&line, &body)).await.expect("request");
        let (status, answer) = read_answer(&mut guest).await;
        assert_eq!(status, 200);
        assert!(answer.starts_with(event), "{answer}");
        let (_, last) = answer.trim_end().rsplit_once("\n\n").expect("events");
        let error: Value =
            serde_json::from_str(last.strip_prefix("data: ").expect(last)).expect(last);
        assert_eq!(error["error"]["message"], "provider answer failed");
        assert_eq!(error["error"]["status"], "UNAVAILABLE");
    })
    .await;
}

#[tokio::test]
async fn a_malformed_google_request_is_refused_in_googles_format() {
    let server = MockServer::start().await;
    let gate = gemini_gate(*server.address(), (1_000, 1_000));
    connect(&gate, |mut guest| async move {
        let head = format!("POST {GOOGLE}:generateContent HTTP/1.1\r\n\r\n");
        guest.write_all(head.as_bytes()).await.expect("request");
        let (status, answer) = read_answer(&mut guest).await;
        assert_eq!(status, 411);
        let error: Value = serde_json::from_str(&answer).expect("json");
        assert_eq!(error["error"]["code"], 411);
        assert_eq!(error["error"]["status"], "INVALID_ARGUMENT");
    })
    .await;
}

#[tokio::test]
async fn a_url_that_ends_in_a_version_takes_the_path_without_v1() {
    let server = MockServer::start().await;
    for (from, to) in [
        ("/api/coding/paas/v4/chat/completions", openai_answer(1, 1)),
        ("/api/v1/responses", openai_answer(1, 1)),
        ("/anthropic/v1/messages", anthropic_answer(1, 1)),
        ("/v1beta/chat/completions", openai_answer(1, 1)),
        ("/vendor/v1/chat/completions", openai_answer(1, 1)),
        ("/v1.0/v1/chat/completions", openai_answer(1, 1)),
    ] {
        Mock::given(method("POST"))
            .and(path(from))
            .respond_with(to)
            .expect(1)
            .mount(&server)
            .await;
    }
    let address = *server.address();
    let base = format!("http://example.com:{}", address.port());
    let mut sent = Vec::new();
    for (url, api, request) in [
        ("/api/coding/paas/v4/", "openai", chat("alpha-mini")),
        (
            "/api/v1",
            "openai",
            request(RESPONSES, json!({"model": "alpha-mini"})),
        ),
        ("/anthropic", "anthropic", messages("beta-large")),
        ("/v1beta", "openai", chat("alpha-mini")),
        ("/vendor", "openai", chat("alpha-mini")),
        ("/v1.0", "openai", chat("alpha-mini")),
    ] {
        let mut document = document(address, (1_000, 1_000), 60);
        let at = usize::from(api == "anthropic");
        document["providers"][at]["url"] = json!(format!("{base}{url}").trim_end_matches('/'));
        let gate = ModelGate::local(&document, vec![address.ip()]).expect("policy");
        grant(&gate, u64::MAX);
        sent.push((url, answer(&gate, request).await.0));
    }
    assert!(sent.iter().all(|(_, status)| *status == 200), "{sent:?}");
}

const TOKEN: &str = "sk-ant-oat-alpha";

fn subscription(address: SocketAddr, fields: Value) -> Value {
    let url = format!("http://api.anthropic.com:{}", address.port());
    let mut provider = json!({
        "name": "claude", "api": "anthropic", "url": url, "credential": "claude-token",
        "models": ["delta-max"], "timeout_seconds": 5, "max_requests_per_minute": 60,
        "subscription": true,
    });
    provider
        .as_object_mut()
        .expect("provider")
        .extend(fields.as_object().cloned().unwrap_or_default());
    json!({
        "providers": [provider],
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 1_000_000,
    })
}

fn subscription_gate(server: &MockServer) -> ModelGate {
    let address = *server.address();
    let gate =
        ModelGate::local(&subscription(address, json!({})), vec![address.ip()]).expect("policy");
    gate.refresh(&BTreeMap::from([(
        "claude-token".to_owned(),
        RunCredential {
            value: TOKEN.into(),
            expires_at: u64::MAX,
        },
    )]));
    gate
}

fn logged_in(authorization: Option<&str>) -> Request {
    let mut request = messages("delta-max");
    request.headers.retain(|(name, _)| name != "authorization");
    request
        .headers
        .push(("anthropic-beta".into(), "oauth-2025-04-20".into()));
    if let Some(value) = authorization {
        request.headers.push(("Authorization".into(), value.into()));
    }
    request
}

#[tokio::test]
async fn a_subscription_passes_on_the_token_the_guest_holds_and_no_key() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path(MESSAGES))
        .and(header("authorization", format!("Bearer {TOKEN}").as_str()))
        .and(header("anthropic-beta", "oauth-2025-04-20"))
        .respond_with(anthropic_answer(4, 2))
        .expect(1)
        .mount(&server)
        .await;
    let gate = subscription_gate(&server);

    let (status, _) = answer(&gate, logged_in(Some(&format!("Bearer {TOKEN}")))).await;

    assert_eq!(status, 200);
    let [received] = &server.received_requests().await.expect("requests")[..] else {
        panic!("one request");
    };
    assert!(received.headers.get("x-api-key").is_none());
    assert!(received.headers.get("cookie").is_none());
}

#[tokio::test]
async fn a_subscription_refuses_any_other_token() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(anthropic_answer(4, 2))
        .expect(0)
        .mount(&server)
        .await;
    let gate = subscription_gate(&server);
    let longer = format!("Bearer {TOKEN}x");
    let shorter = format!("Bearer {}", &TOKEN[..TOKEN.len() - 1]);
    let other = format!("Bearer {}", TOKEN.replace('a', "b"));
    let bare = TOKEN.to_owned();

    for authorization in [
        None,
        Some("Bearer placeholder"),
        Some(&longer[..]),
        Some(&shorter[..]),
        Some(&other[..]),
        Some(&bare[..]),
    ] {
        let (status, body) = answer(&gate, logged_in(authorization)).await;
        assert_eq!(status, 401, "{authorization:?}");
        assert_eq!(body["error"]["type"], "authentication_error");
        assert!(!body.to_string().contains(TOKEN));
    }
}

#[test]
fn only_an_anthropic_provider_at_its_own_host_is_a_subscription() {
    let address: SocketAddr = "127.0.0.1:9".parse().expect("address");
    for fields in [
        json!({ "api": "openai" }),
        json!({ "url": "http://models.example.com:9" }),
        json!({ "url": "http://api.anthropic.com.example.com:9" }),
    ] {
        let document = subscription(address, fields.clone());
        assert!(
            ModelGate::local(&document, vec![address.ip()]).is_err(),
            "{fields}"
        );
    }
    let plain = subscription(
        address,
        json!({ "subscription": false, "url": "http://models.example.com:9" }),
    );
    assert!(ModelGate::local(&plain, vec![address.ip()]).is_ok());
}

#[tokio::test]
async fn a_key_pasted_with_a_newline_reaches_the_provider_without_it() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path(MESSAGES))
        .and(header("x-api-key", ANTHROPIC_KEY))
        .respond_with(anthropic_answer(4, 2))
        .expect(1)
        .mount(&server)
        .await;
    let gate = gate(&server);
    gate.refresh(&BTreeMap::from([(
        "beta-key".to_owned(),
        RunCredential {
            value: format!("{ANTHROPIC_KEY}\n"),
            expires_at: u64::MAX,
        },
    )]));

    let (status, _) = answer(&gate, messages("beta-large")).await;

    assert_eq!(status, 200);
}
