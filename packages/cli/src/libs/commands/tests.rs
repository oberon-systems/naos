use serde_json::json;
use wiremock::matchers::{body_json, header_exists, method, path, query_param};
use wiremock::{Mock, MockServer, ResponseTemplate};

use super::*;
use crate::libs::testing::{api_at, SignedBy, KEY};

fn image(id: &str, name: &str, version: &str, created_at: i64) -> Image {
    Image {
        id: id.into(),
        version: version.into(),
        digest: format!("sha256:{id}"),
        name: Some(name.into()),
        created_at,
        tags: Vec::new(),
    }
}

fn images() -> Vec<Image> {
    vec![
        image("img_a", "naos-agents", "0.4.0", 10),
        image("img_b", "naos-agents", "0.5.0", 20),
        image("img_c", "naos-base", "0.5.0", 15),
    ]
}

#[test]
fn the_newest_image_is_taken_unless_one_is_named() {
    assert_eq!(pick_image(images(), None).expect("newest").id, "img_b");
    assert_eq!(
        pick_image(images(), Some("naos-agents:0.4.0"))
            .expect("named")
            .id,
        "img_a"
    );
    assert_eq!(
        pick_image(images(), Some("naos-base")).expect("by name").id,
        "img_c"
    );
    assert_eq!(
        pick_image(images(), Some("0.5.0")).expect("by version").id,
        "img_b"
    );
    assert_eq!(
        pick_image(images(), Some("img_a")).expect("by id").id,
        "img_a"
    );
    assert!(pick_image(images(), Some("beta")).is_err());
    assert!(pick_image(Vec::new(), None).is_err());
}

#[test]
fn a_sandbox_image_is_never_picked_for_a_run() {
    let mut sandbox = image("img_s", "naos-sandbox", "0.6.0", 99);
    sandbox.tags = vec!["sandbox".into()];
    let mut both = image("img_t", "naos-both", "0.7.0", 98);
    both.tags = vec!["agent".into(), "sandbox".into()];
    let mut listed = images();
    listed.extend([sandbox, both]);

    assert_eq!(
        pick_image(listed.clone(), None).expect("newest").id,
        "img_t"
    );
    assert!(pick_image(listed, Some("naos-sandbox")).is_err());
}

#[test]
fn an_age_reads_in_the_largest_unit_that_fits() {
    assert_eq!(age(-5), "0s");
    assert_eq!(age(90), "90s");
    assert_eq!(age(600), "10m");
    assert_eq!(age(7200), "2h");
    assert_eq!(age(3 * 86400), "3d");
}

#[tokio::test]
async fn a_run_starts_from_the_named_profile_and_is_waited_for() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/profiles"))
        .and(query_param("q", "alpha"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!([
            {"id": "prf_b", "name": "alpha-two", "runs_total": 0},
            {"id": "prf_a", "name": "alpha", "runs_total": 3}
        ])))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/images"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!(images())))
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/api/v1/profiles/prf_a/runs"))
        .and(header_exists("idempotency-key"))
        .and(SignedBy(KEY))
        .and(body_json(json!({
            "image": {"id": "img_b", "digest": "sha256:img_b"}, "runner": null
        })))
        .respond_with(ResponseTemplate::new(201).set_body_json(json!({
            "id": "run_a", "seq": 4, "status": "PENDING", "created_at": 1
        })))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "run_a", "seq": 4, "status": "STARTING", "created_at": 1
        })))
        .up_to_n_times(2)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "run_a", "seq": 4, "status": "STARTED", "created_at": 1
        })))
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    let run = start(&mut api, "alpha", None, None).await.expect("start");

    assert_eq!((run.id.as_str(), run.status.as_str()), ("run_a", "STARTED"));
}

#[tokio::test]
async fn a_run_that_fails_to_start_says_why() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/runs/run_a"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "run_a", "seq": 4, "status": "FAILED", "status_reason": "image digest mismatch",
            "created_at": 1
        })))
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    let outcome = wait_started(&mut api, "run_a").await;

    assert_eq!(
        outcome.expect_err("failed").to_string(),
        "run_a is FAILED: image digest mismatch"
    );
}

#[tokio::test]
async fn a_profile_is_found_by_its_exact_name_only() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/profiles"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!([
            {"id": "prf_b", "name": "alpha-two", "runs_total": 0}
        ])))
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    assert!(find_profile(&mut api, "alpha").await.is_err());
    assert_eq!(
        find_profile(&mut api, "prf_b").await.expect("by id").name,
        "alpha-two"
    );
}

#[tokio::test]
async fn a_suspended_run_says_so_and_a_resumed_one_is_started_again() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/suspend"))
        .and(SignedBy(KEY))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "run_a", "seq": 4, "status": "STARTED", "suspended_at": 2, "created_at": 1
        })))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runs/run_a/resume"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "id": "run_a", "seq": 4, "status": "STARTED", "suspended_at": null, "created_at": 1
        })))
        .expect(1)
        .mount(&server)
        .await;
    let (_dir, mut api) = api_at(&server.uri(), 3600);

    let suspended = hold(&mut api, "run_a", "suspend").await.expect("suspend");
    let resumed = hold(&mut api, "run_a", "resume").await.expect("resume");

    assert_eq!(suspended, "run_a is SUSPENDED");
    assert_eq!(resumed, "run_a is STARTED");
}
