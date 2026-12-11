use serde_json::json;
use wiremock::matchers::{body_json, method, path};
use wiremock::{Mock, MockServer, ResponseTemplate};

use super::*;
use crate::libs::testing::{api_at, SignedBy, KEY};

const DOCS: &str = "grant_00000000000000000000000000000003";

fn listed() -> Value {
    json!([
        {"id": "grant_00000000000000000000000000000001", "seq": 1, "kind": "shell",
         "target": {"capability": "git_push"}, "reason": "push the fix", "status": "allowed",
         "mode": "run"},
        {"id": DOCS, "seq": 3, "kind": "network",
         "target": {"protocol": "https", "host": "docs.alpha.example.com"},
         "reason": "read the docs\u{1b}[2J\u{202e}", "status": "pending"},
        {"id": "grant_00000000000000000000000000000004", "seq": 4, "kind": "mcp",
         "target": {"server": "alpha", "tool": null}, "reason": "search", "status": "pending"},
        {"id": "grant_00000000000000000000000000000005", "seq": 5, "kind": "shell",
         "target": {}, "reason": "", "status": "refused", "code": "grant_limit"}
    ])
}

fn grants() -> Vec<Grant> {
    serde_json::from_value(listed()).expect("grants")
}

#[test]
fn a_target_reads_as_the_kind_names_it() {
    let found = grants();
    let targets: Vec<String> = found.iter().map(target).collect();

    assert_eq!(
        targets,
        ["git_push", "https://docs.alpha.example.com", "alpha/*", "-"]
    );
}

#[test]
fn the_agents_reason_cannot_steer_the_terminal() {
    let table = rows(&grants(), 0);

    assert!(!table.contains('\u{1b}') && !table.contains('\u{202e}'));
    assert!(table.contains("read the docs [2J"));
    assert!(table.contains("refused  grant_limit"));
}

#[test]
fn a_grant_is_found_by_seq_or_id() {
    let found = grants();

    assert_eq!(find(&found, "3").expect("seq").id, DOCS);
    assert_eq!(find(&found, "#3").expect("hash seq").id, DOCS);
    assert_eq!(find(&found, DOCS).expect("id").seq, 3);
    assert!(find(&found, "9").is_err());
}

#[test]
fn a_timed_grant_says_how_long_it_has_left() {
    let mut grant = grants().remove(1);
    grant.status = "allowed".into();
    grant.mode = Some("timed".into());
    grant.expires_at = Some(1000 + 47 * 60);

    assert_eq!(term(&grant, 1000), "timed, 47m left");
}

#[tokio::test]
async fn an_answer_names_the_grant_by_seq_and_sends_the_mode() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/grants"))
        .respond_with(ResponseTemplate::new(200).set_body_json(listed()))
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path(format!("/api/v1/runs/run_a/grants/{DOCS}/allow")))
        .and(SignedBy(KEY))
        .and(body_json(json!({"mode": "timed"})))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": DOCS, "seq": 3, "kind": "network", "status": "allowed", "mode": "timed",
            "target": {"protocol": "https", "host": "docs.alpha.example.com"},
            "expires_at": now() + 3600
        })))
        .expect(1)
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    answer(&mut api, "run_a", "3", Answer::Allow(Mode::Timed))
        .await
        .expect("allowed");
}

#[tokio::test]
async fn a_refused_answer_carries_the_api_code() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a/grants"))
        .respond_with(ResponseTemplate::new(200).set_body_json(listed()))
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path(format!("/api/v1/runs/run_a/grants/{DOCS}/revoke")))
        .respond_with(ResponseTemplate::new(409).set_body_json(json!({
            "error": "grant_not_active", "error_id": "e0a1b2c3"
        })))
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    let refused = answer(&mut api, "run_a", "3", Answer::Revoke).await;

    assert!(refused
        .expect_err("refused")
        .to_string()
        .contains("grant_not_active"));
}
