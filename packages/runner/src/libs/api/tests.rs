use crate::libs::api::{
    safe_segment, Api, Beat, CheckpointFailure, CheckpointStatus, Console, DiffReport, HttpApi,
    LeaseReport, MergeReport, RunStatus, Transition, MAX_BODY,
};
use crate::libs::audit::Event;
use crate::libs::config::parse_api_url;
use crate::libs::credentials::Credentials;
use crate::libs::error::AgentError;
use crate::libs::overlay::merge::{Outcome, Report};
use crate::libs::placement::Placement;
use serde_json::json;
use wiremock::matchers::{body_bytes, body_json, header, method, path, query_param};
use wiremock::{Mock, MockServer, ResponseTemplate};

const RUNNER: &str = "/api/v1/runners/rnr_alpha";
const IMAGE_URL: &str = "https://images.example.com/naos-agents-1.0.0.qcow2";

fn api(server: &MockServer) -> HttpApi {
    HttpApi::new(parse_api_url(&server.uri()).expect("loopback url")).expect("client")
}

fn credentials() -> Credentials {
    Credentials {
        runner_id: "rnr_alpha".into(),
        token: "token-alpha".into(),
    }
}

fn placement() -> Placement {
    Placement {
        host: Some("alpha-01.example.com".into()),
        zone: Some("zone-a".into()),
        platform: "linux/amd64".into(),
        version: "0.1.0".into(),
        labels: vec!["ci".into()],
    }
}

fn placement_json() -> serde_json::Value {
    json!({
        "host": "alpha-01.example.com",
        "zone": "zone-a",
        "platform": "linux/amd64",
        "version": "0.1.0",
        "labels": ["ci"],
    })
}

#[tokio::test]
async fn register_sends_the_enrollment_bearer() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/api/v1/runners/register"))
        .and(header("authorization", "Bearer enroll-alpha"))
        .and(body_json(
            json!({ "name": "alpha", "placement": placement_json() }),
        ))
        .respond_with(ResponseTemplate::new(201).set_body_json(json!({
            "runner_id": "rnr_alpha",
            "token": { "value": "token-alpha", "expires_at": 1767312000 },
            "lease": { "id": "lease_alpha", "expires_at": 1767225660, "ttl_seconds": 60 },
        })))
        .expect(1)
        .mount(&server)
        .await;

    let registration = api(&server)
        .register("alpha", &placement(), "enroll-alpha")
        .await
        .expect("registered");

    assert_eq!(registration.runner_id, "rnr_alpha");
    assert_eq!(registration.token.value, "token-alpha");
    assert_eq!(registration.lease.ttl_seconds, 60);
}

#[tokio::test]
async fn heartbeat_and_transition_use_the_runner_token() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path(format!("{RUNNER}/heartbeat")))
        .and(header("authorization", "Bearer token-alpha"))
        .and(body_json(json!({
            "capacity": 2, "interval_seconds": 20, "placement": placement_json(),
        })))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "lease": { "id": "lease_alpha", "expires_at": 1767225660, "ttl_seconds": 60 },
            "token": null,
        })))
        .expect(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path(format!("{RUNNER}/runs/run_a/transition")))
        .and(body_json(json!({
            "lease_id": "lease_alpha", "expected": "PENDING", "target": "STARTING",
        })))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({ "status": "STARTING" })))
        .expect(1)
        .mount(&server)
        .await;
    let api = api(&server);

    let placement = placement();
    let beat = Beat {
        capacity: 2,
        interval_seconds: 20,
        placement: &placement,
        direct_console: None,
    };
    let reply = api
        .heartbeat(&credentials(), &beat)
        .await
        .expect("heartbeat");
    assert!(reply.token.is_none());
    let claim = Transition {
        lease_id: "lease_alpha",
        expected: RunStatus::Pending,
        target: RunStatus::Starting,
        reason: None,
    };
    api.transition(&credentials(), "run_a", &claim)
        .await
        .expect("claimed");
}

#[tokio::test]
async fn statuses_map_to_typed_errors() {
    let server = MockServer::start().await;
    for (code, run) in [(401, "run_a"), (409, "run_b"), (500, "run_c")] {
        Mock::given(path(format!("{RUNNER}/runs/{run}/transition")))
            .respond_with(ResponseTemplate::new(code).set_body_string("nope"))
            .mount(&server)
            .await;
    }
    let api = api(&server);

    assert!(matches!(
        claim(&api, "run_a").await,
        Err(AgentError::Unauthorized)
    ));
    assert!(matches!(
        claim(&api, "run_b").await,
        Err(AgentError::Conflict(_))
    ));
    assert!(matches!(
        claim(&api, "run_c").await,
        Err(AgentError::Api { status: 500, .. })
    ));
}

async fn claim(api: &HttpApi, run_id: &str) -> Result<(), AgentError> {
    let transition = Transition {
        lease_id: "lease_alpha",
        expected: RunStatus::Pending,
        target: RunStatus::Starting,
        reason: None,
    };
    api.transition(&credentials(), run_id, &transition).await
}

#[tokio::test]
async fn redirects_are_not_followed() {
    let server = MockServer::start().await;
    Mock::given(path(format!("{RUNNER}/runs")))
        .respond_with(
            ResponseTemplate::new(307).insert_header("location", "http://192.0.2.10/steal"),
        )
        .mount(&server)
        .await;

    let outcome = api(&server).desired(&credentials()).await;

    assert!(matches!(outcome, Err(AgentError::Api { status: 307, .. })));
}

#[tokio::test]
async fn unknown_run_status_fails_closed() {
    let server = MockServer::start().await;
    Mock::given(path(format!("{RUNNER}/runs")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "lease_id": "lease_alpha",
            "runs": [{ "id": "run_a", "status": "EXPLODED", "spec": {}, "policies": {} }],
        })))
        .mount(&server)
        .await;

    let outcome = api(&server).desired(&credentials()).await;

    assert!(matches!(outcome, Err(AgentError::Transport(_))));
}

fn digest() -> String {
    format!("sha256:{}", "a".repeat(64))
}

#[tokio::test]
async fn desired_runs_carry_spec_image_url_and_policies() {
    let server = MockServer::start().await;
    Mock::given(path(format!("{RUNNER}/runs")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "lease_id": "lease_alpha",
            "runs": [{
                "id": "run_a",
                "status": "PENDING",
                "spec": {
                    "image": { "id": "image_alpha", "digest": digest() },
                    "runtime": { "cpu": 2, "memory_mib": 1024, "disk_gib": 4 },
                    "timeout": 3600,
                    "mounts": { "policy": null },
                },
                "image_url": IMAGE_URL,
                "policies": { "mount": { "workdir": "/naos/alpha" }, "network": null },
            }],
        })))
        .mount(&server)
        .await;

    let state = api(&server).desired(&credentials()).await.expect("desired");

    let [run] = state.runs.as_slice() else {
        panic!("one run expected");
    };
    assert_eq!(run.spec.runtime.disk_gib, 4);
    assert_eq!(run.image_url, IMAGE_URL);
    assert_eq!(run.console, Console::TtyS0);
    assert_eq!(run.granted_policies(), vec!["mount"]);
}

#[tokio::test]
async fn a_desired_run_names_the_console_its_image_logs_in_on() {
    let server = MockServer::start().await;
    let run = |id: &str, console: &str| {
        json!({
            "id": id,
            "status": "PENDING",
            "spec": {
                "image": { "id": "image_alpha", "digest": digest() },
                "runtime": { "cpu": 2, "memory_mib": 1024, "disk_gib": 4 },
            },
            "image_url": IMAGE_URL,
            "console": console,
        })
    };
    Mock::given(path(format!("{RUNNER}/runs")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "lease_id": "lease_alpha",
            "runs": [run("run_a", "hvc0"), run("run_b", "ttyS0")],
        })))
        .up_to_n_times(1)
        .mount(&server)
        .await;
    Mock::given(path(format!("{RUNNER}/runs")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "lease_id": "lease_alpha",
            "runs": [run("run_a", "ttyS2")],
        })))
        .mount(&server)
        .await;

    let state = api(&server).desired(&credentials()).await.expect("desired");
    let refused = api(&server).desired(&credentials()).await;

    let consoles: Vec<Console> = state.runs.iter().map(|run| run.console).collect();
    assert_eq!(consoles, vec![Console::Hvc0, Console::TtyS0]);
    assert!(matches!(refused, Err(AgentError::Transport(_))));
}

#[tokio::test]
async fn unknown_runtime_fields_fail_closed() {
    let server = MockServer::start().await;
    Mock::given(path(format!("{RUNNER}/runs")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "lease_id": "lease_alpha",
            "runs": [{
                "id": "run_a",
                "status": "PENDING",
                "spec": {
                    "image": { "id": "image_alpha", "digest": digest() },
                    "runtime": { "cpu": 2, "memory_mib": 1024, "disk_gib": 4, "gpu": 1 },
                },
                "image_url": IMAGE_URL,
            }],
        })))
        .mount(&server)
        .await;

    let outcome = api(&server).desired(&credentials()).await;

    assert!(matches!(outcome, Err(AgentError::Transport(_))));
}

#[tokio::test]
async fn unsafe_path_segments_never_reach_the_network() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200))
        .expect(0)
        .mount(&server)
        .await;
    let forged = Credentials {
        runner_id: "../register".into(),
        token: "token-alpha".into(),
    };

    let placement = placement();
    let beat = Beat {
        capacity: 1,
        interval_seconds: 20,
        placement: &placement,
        direct_console: None,
    };
    let outcome = api(&server).heartbeat(&forged, &beat).await;

    assert!(matches!(outcome, Err(AgentError::Api { status: 0, .. })));
}

#[tokio::test]
async fn events_are_posted_as_one_flat_batch() {
    let server = MockServer::start().await;
    let fields = json!({ "run_id": "run_alpha", "vm_id": "vm_alpha" });
    let event = Event::new("vm_created", fields.as_object().cloned().expect("object")).expect("id");
    Mock::given(method("POST"))
        .and(path(format!("{RUNNER}/events")))
        .and(header("authorization", "Bearer token-alpha"))
        .and(body_json(json!({ "events": [{
            "id": event.id,
            "at": event.at,
            "event": "vm_created",
            "run_id": "run_alpha",
            "vm_id": "vm_alpha",
        }] })))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "accepted": 0,
            "refused": [event.id],
        })))
        .expect(1)
        .mount(&server)
        .await;

    let reply = api(&server)
        .report_events(&credentials(), std::slice::from_ref(&event))
        .await
        .expect("reported");

    assert_eq!(reply.refused, vec![event.id]);
}

#[tokio::test]
async fn console_output_is_posted_raw_at_its_offset() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path(format!("{RUNNER}/runs/run_alpha/console")))
        .and(header("authorization", "Bearer token-alpha"))
        .and(header("content-type", "application/octet-stream"))
        .and(query_param("offset", "7"))
        .and(body_bytes(b"naos\r\n".to_vec()))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({ "offset": 13 })))
        .expect(1)
        .mount(&server)
        .await;

    let reply = api(&server)
        .report_console(&credentials(), "run_alpha", 7, b"naos\r\n")
        .await
        .expect("reported");

    assert_eq!(reply.offset, 13);
}

#[tokio::test]
async fn a_desired_run_carries_its_open_checkpoint_and_reads_an_unknown_status() {
    let server = MockServer::start().await;
    let run = |id: &str, checkpoint: serde_json::Value| {
        json!({
            "id": id,
            "status": "STARTED",
            "spec": {
                "image": { "id": "image_alpha", "digest": digest() },
                "runtime": { "cpu": 1, "memory_mib": 512, "disk_gib": 1 },
            },
            "image_url": IMAGE_URL,
            "checkpoint": checkpoint,
        })
    };
    Mock::given(path(format!("{RUNNER}/runs")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "lease_id": "lease_alpha",
            "runs": [
                run("run_a", json!({"seq": 2, "status": "waiting", "decision": {"paths": ["a.txt"]}})),
                run("run_b", json!({"seq": 1, "status": "paused", "decision": null})),
                run("run_c", serde_json::Value::Null),
            ],
        })))
        .mount(&server)
        .await;

    let state = api(&server).desired(&credentials()).await.expect("desired");

    let open: Vec<_> = state
        .runs
        .iter()
        .map(|run| run.checkpoint.clone())
        .collect();
    let first = open[0].as_ref().expect("checkpoint");
    assert_eq!((first.seq, first.status), (2, CheckpointStatus::Waiting));
    assert_eq!(
        first.decision.as_ref().map(|d| d.paths.clone()),
        Some(vec!["a.txt".into()])
    );
    assert_eq!(
        open[1].as_ref().map(|c| c.status),
        Some(CheckpointStatus::Other)
    );
    assert!(open[2].is_none());
}

#[tokio::test]
async fn checkpoint_reports_go_to_their_own_step() {
    let server = MockServer::start().await;
    let base = format!("{RUNNER}/runs/run_alpha/checkpoints/3");
    for (step, body) in [
        ("collecting", json!({"lease_id": "lease_alpha"})),
        ("diff", json!({"lease_id": "lease_alpha", "entries": []})),
        (
            "merge",
            json!({"lease_id": "lease_alpha", "outcome": "applied", "applied": [],
                   "skipped": [], "exported": [], "backed_up": []}),
        ),
        (
            "fail",
            json!({"lease_id": "lease_alpha", "reason": "guest not frozen"}),
        ),
    ] {
        Mock::given(method("POST"))
            .and(path(format!("{base}/{step}")))
            .and(header("authorization", "Bearer token-alpha"))
            .and(body_json(body))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"seq": 3})))
            .expect(1)
            .mount(&server)
            .await;
    }
    let api = api(&server);
    let lease = "lease_alpha";

    api.checkpoint_collecting(
        &credentials(),
        "run_alpha",
        3,
        &LeaseReport { lease_id: lease },
    )
    .await
    .expect("collecting");
    let diff = DiffReport {
        lease_id: lease,
        entries: &[],
    };
    api.report_checkpoint_diff(&credentials(), "run_alpha", 3, &diff)
        .await
        .expect("diff");
    let outcome = Outcome::Applied(Report::default());
    let merge = MergeReport {
        lease_id: lease,
        outcome: &outcome,
    };
    api.report_checkpoint_merge(&credentials(), "run_alpha", 3, &merge)
        .await
        .expect("merge");
    let failure = CheckpointFailure {
        lease_id: lease,
        reason: "guest not frozen",
    };
    api.fail_checkpoint(&credentials(), "run_alpha", 3, &failure)
        .await
        .expect("fail");
}

#[test]
fn only_api_ids_are_safe_path_segments() {
    assert!(safe_segment("run_0123abc"));
    for unsafe_segment in ["", "../runs", "a/b", "run?x=1", "run%2f"] {
        assert!(!safe_segment(unsafe_segment), "{unsafe_segment}");
    }
}

#[tokio::test]
async fn an_answer_past_the_body_cap_is_refused() {
    let server = MockServer::start().await;
    Mock::given(path(format!("{RUNNER}/runs")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(vec![b' '; MAX_BODY + 1]))
        .mount(&server)
        .await;

    let outcome = api(&server).desired(&credentials()).await;

    assert!(
        matches!(&outcome, Err(AgentError::Transport(message)) if message.contains("more than")),
        "{outcome:?}"
    );
}
