use serde_json::{json, Value};
use wiremock::matchers::{body_json, header, method, path, query_param};
use wiremock::{Mock, MockServer, ResponseTemplate};

use super::*;
use crate::libs::testing::{api_at, socket_server, valid, SignedBy, KEY};

#[test]
fn the_api_is_https_or_plain_http_to_this_host_only() {
    assert!(api_url("https://naos.example.com/").is_some());
    assert!(api_url("http://127.0.0.1:8080").is_some());
    assert!(api_url("http://localhost:8080").is_some());
    assert!(api_url("http://[::1]:8080").is_some());
    assert!(api_url("http://naos.example.com").is_none());
    assert!(api_url("http://192.0.2.10:8080").is_none());
    assert!(api_url("https://alpha:secret@naos.example.com").is_none());
    assert!(api_url("https://naos.example.com/?next=1").is_none());
    assert!(api_url("ftp://naos.example.com").is_none());
}

#[test]
fn a_path_takes_ids_only_and_the_query_plain_values() {
    let base = api_url("https://naos.example.com/naos").expect("url");

    let url = join(&base, &["runs", "run_a1"], &[("state", "active".into())]).expect("join");

    assert_eq!(
        url.as_str(),
        "https://naos.example.com/naos/api/v1/runs/run_a1?state=active"
    );
    assert!(join(&base, &["runs", "../users"], &[]).is_err());
    assert!(join(&base, &["profiles"], &[("q", "a&b=c".into())]).is_err());
}

#[tokio::test]
async fn a_login_sends_the_name_and_password_and_nothing_signed() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/api/v1/auth/login"))
        .and(body_json(json!({"name": "alpha", "password": "s3cret"})))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "credential": "cred", "key": "key", "expires_at": 99, "must_change": false
        })))
        .expect(1)
        .mount(&server)
        .await;
    let base = api_url(&server.uri()).expect("url");

    let issued = login(&base, "alpha", "s3cret").await.expect("login");

    assert_eq!(
        (issued.credential.as_str(), issued.expires_at),
        ("cred", 99)
    );
}

#[tokio::test]
async fn a_request_is_signed_over_its_path_query_and_body() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/stop"))
        .and(SignedBy(KEY))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"ok": true})))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs"))
        .and(query_param("limit", "5"))
        .and(SignedBy(KEY))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!([])))
        .expect(1)
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    let _: Value = api
        .post(&["runs", "run_a", "stop"], &json!({}), &[])
        .await
        .expect("stop");
    let listed: Vec<Value> = api
        .get(&["runs"], &[("limit", "5".into())])
        .await
        .expect("runs");

    assert!(listed.is_empty());
}

#[tokio::test]
async fn a_credential_near_its_end_is_renewed_and_saved_first() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/api/v1/auth/credential"))
        .and(SignedBy(KEY))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "credential": "renewed", "key": "fresh", "expires_at": now() + 3600, "must_change": false
        })))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/auth/me"))
        .and(header("x-credential", "renewed"))
        .and(SignedBy("fresh"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(json!({"id": "usr_a", "name": "alpha"})),
        )
        .expect(1)
        .mount(&server)
        .await;
    let (dir, mut api) = api_at(&server.uri(), 60);

    let me: Value = api.get(&["auth", "me"], &[]).await.expect("me");

    assert_eq!(me["name"], "alpha");
    let saved = Store::at(dir.path())
        .load()
        .expect("load")
        .expect("session");
    assert_eq!(
        (saved.credential.as_str(), saved.key.as_str()),
        ("renewed", "fresh")
    );
}

#[tokio::test]
async fn a_refused_renewal_or_request_ends_the_session() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/api/v1/auth/credential"))
        .respond_with(ResponseTemplate::new(401).set_body_json(json!({"detail": "log in again"})))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs"))
        .respond_with(ResponseTemplate::new(401))
        .mount(&server)
        .await;

    let (_dir, mut near) = api_at(&server.uri(), 60);
    let (_other, mut far) = api_at(&server.uri(), 3600);
    let (_gone, mut ended) = api_at(&server.uri(), -1);

    assert!(matches!(
        near.get::<Value>(&["auth", "me"], &[]).await,
        Err(CliError::Ended)
    ));
    assert!(matches!(
        far.get::<Value>(&["runs"], &[]).await,
        Err(CliError::Ended)
    ));
    assert!(matches!(
        ended.get::<Value>(&["runs"], &[]).await,
        Err(CliError::Ended)
    ));
}

#[tokio::test]
async fn a_refusal_shows_the_code_and_its_id_or_the_api_s_own_words() {
    let server = MockServer::start().await;
    Mock::given(path("/api/v1/runs/run_a/checkpoints"))
        .respond_with(ResponseTemplate::new(409).set_body_json(json!({
            "error": "checkpoint_image_cannot_freeze", "error_id": "abc123"
        })))
        .mount(&server)
        .await;
    Mock::given(path("/api/v1/runs/run_b"))
        .respond_with(
            ResponseTemplate::new(404).set_body_json(json!({"detail": "run run_b not found"})),
        )
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    let refused = api
        .post::<Value>(&["runs", "run_a", "checkpoints"], &json!({}), &[])
        .await;
    let missing = api.get::<Value>(&["runs", "run_b"], &[]).await;

    assert_eq!(
        refused.expect_err("409").to_string(),
        "the api answered 409: checkpoint_image_cannot_freeze (error abc123)"
    );
    assert_eq!(
        missing.expect_err("404").to_string(),
        "the api answered 404: run run_b not found"
    );
}

#[tokio::test]
async fn a_logout_forgets_the_credential_even_when_the_api_refuses() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/api/v1/auth/logout"))
        .respond_with(ResponseTemplate::new(503))
        .expect(1)
        .mount(&server)
        .await;
    let (dir, mut api) = api_at(&server.uri(), 3600);

    assert!(api.logout().await.is_err());
    assert_eq!(Store::at(dir.path()).load().expect("load"), None);
}

#[tokio::test]
async fn a_socket_is_signed_like_a_get_of_its_path() {
    let (base, mut accepted) = socket_server().await;
    let (_dir, mut api) = api_at(&base, 3600);

    let _client = api
        .socket(&["runs", "run_a", "attach"], &[("replay", "none".into())])
        .await
        .expect("socket");
    let seen = accepted.recv().await.expect("accepted");

    assert_eq!(seen.target, "/api/v1/runs/run_a/attach?replay=none");
    assert!(valid(KEY, "GET", &seen.target, &seen.headers, b""));
}

#[test]
fn nothing_is_sent_without_a_saved_login() {
    let dir = tempfile::tempdir().expect("tempdir");

    assert!(matches!(
        Api::open(Store::at(dir.path())),
        Err(CliError::LoggedOut)
    ));
}
