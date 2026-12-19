use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use wiremock::matchers::{method, path};
use wiremock::{Mock, MockServer, Request, ResponseTemplate};

use super::*;
use crate::libs::testing::ScriptedAgent;

pub enum Stage {
    Building,
    Starting,
    Ready(ScriptedAgent),
    Failed(String),
}

pub struct FakeSandbox {
    pub name: String,
    stage: Mutex<Stage>,
    stops: Mutex<usize>,
}

impl FakeSandbox {
    fn new(stage: Stage) -> Arc<Self> {
        Arc::new(Self {
            name: "alpha".into(),
            stage: Mutex::new(stage),
            stops: Mutex::new(0),
        })
    }

    pub(super) fn building() -> Arc<Self> {
        Self::new(Stage::Building)
    }

    fn set(&self, stage: Stage) {
        *self.stage.lock().expect("stage") = stage;
    }

    pub(super) fn state(&self) -> Peer {
        match &*self.stage.lock().expect("stage") {
            Stage::Building => Peer::Building,
            Stage::Starting => Peer::Starting,
            Stage::Ready(agent) => Peer::Ready(Remote::Fake(Client::new(agent.clone()))),
            Stage::Failed(reason) => Peer::Failed(reason.clone()),
        }
    }

    pub(super) fn stop(&self) {
        *self.stops.lock().expect("stops") += 1;
        self.set(Stage::Building);
    }
}

fn policy(max_tasks: usize) -> Value {
    json!({
        "peers": [{"name": "sandbox", "sandbox": "alpha", "skills": ["exec", "reset"]}],
        "max_tasks": max_tasks,
    })
}

fn gate(fake: &Arc<FakeSandbox>, max_tasks: usize) -> A2aGate {
    A2aGate::with_backend(
        "run_a",
        Some(&policy(max_tasks)),
        Some(Backend::Fake(Arc::clone(fake))),
    )
    .expect("policy")
}

fn task(id: &str, state: &str) -> Value {
    json!({
        "id": id,
        "status": {"state": state},
        "artifacts": [{
            "artifactId": "output",
            "parts": [{"text": "beta\n"}],
            "metadata": {"path": "/var/lib/naos-sandbox/out/task_alpha"},
        }],
        "metadata": {"skill": "exec", "exitCode": 0},
    })
}

fn rpc(result: Value) -> Value {
    json!({"jsonrpc": "2.0", "id": 1, "result": result})
}

fn parsed(text: Result<String, String>) -> Value {
    serde_json::from_str(&text.expect("answer")).expect("json")
}

async fn send(gate: &A2aGate, skill: &str) -> Result<String, String> {
    gate.call(
        "send",
        json!({"peer": "sandbox", "skill": skill, "input": {"argv": ["echo", "beta"]}}),
    )
    .await
}

#[test]
fn a_policy_names_the_sandbox_the_run_carries() {
    let fake = FakeSandbox::new(Stage::Building);
    let none = A2aGate::with_backend("run_a", Some(&policy(4)), None);
    assert!(none.is_err());
    let other = json!({"peers": [{"sandbox": "beta", "skills": ["exec"]}]});
    let wrong = A2aGate::with_backend(
        "run_a",
        Some(&other),
        Some(Backend::Fake(Arc::clone(&fake))),
    );
    assert!(wrong.is_err());
    let two = json!({"peers": [
        {"name": "a", "sandbox": "alpha", "skills": []},
        {"name": "b", "sandbox": "alpha", "skills": []},
    ]});
    assert!(A2aGate::with_backend("run_a", Some(&two), None).is_err());
    let empty = A2aGate::with_backend("run_a", None, None).expect("no policy");
    assert!(!empty.has_peers());
}

#[test]
fn a_replaced_policy_keeps_only_the_sandbox_the_run_took() {
    let fake = FakeSandbox::new(Stage::Building);
    let gate = gate(&fake, 4);
    assert!(gate.has_peers());
    gate.replace(Some(
        &json!({"peers": [{"sandbox": "beta", "skills": ["exec"]}]}),
    ));
    assert!(!gate.has_peers());
    gate.replace(Some(&json!({"peers": "broken"})));
    assert!(!gate.has_peers());
    gate.replace(Some(&policy(2)));
    assert!(gate.has_peers());
}

#[tokio::test]
async fn a_task_waits_for_the_sandbox_and_is_handed_over_once_it_is_ready() {
    let fake = FakeSandbox::new(Stage::Building);
    let gate = gate(&fake, 4);

    let queued = parsed(send(&gate, "exec").await);
    assert_eq!(queued["state"], SUBMITTED);
    assert_eq!(queued["note"], "the sandbox is building its branch");
    let id = queued["task_id"].as_str().expect("id").to_owned();
    assert!(id.starts_with("a2a_"));

    let agent = ScriptedAgent::default();
    agent.answer(
        200,
        rpc(json!({"task": task("task_alpha", "TASK_STATE_WORKING")})),
    );
    agent.answer(200, rpc(task("task_alpha", COMPLETED)));
    fake.set(Stage::Ready(agent.clone()));

    let working = parsed(gate.call("get", json!({"task_id": id})).await);
    assert_eq!(working["state"], "TASK_STATE_WORKING");
    let done = parsed(gate.call("get", json!({"task_id": id})).await);
    assert_eq!(done["state"], COMPLETED);
    assert_eq!(done["output"], "beta\n");
    assert_eq!(done["exit_code"], 0);
    assert_eq!(done["output_path"], "/var/lib/naos-sandbox/out/task_alpha");
    assert!(done["untrusted"].is_string());
    let requests = agent.requests();
    assert!(
        requests[0].contains("\"skill\":\"exec\""),
        "{}",
        requests[0]
    );
    assert!(
        requests[1].contains("\"id\":\"task_alpha\""),
        "{}",
        requests[1]
    );
}

#[tokio::test]
async fn a_send_names_a_peer_and_a_skill_of_the_policy() {
    let fake = FakeSandbox::new(Stage::Building);
    let gate = gate(&fake, 4);
    let peer = gate
        .call("send", json!({"peer": "beta", "skill": "exec"}))
        .await;
    assert!(peer.expect_err("peer").contains("no peer"));
    let skill = send(&gate, "http").await;
    assert!(skill.expect_err("skill").contains("no skill"));
    let wait = gate
        .call(
            "send",
            json!({"peer": "sandbox", "skill": "exec", "wait_seconds": 31}),
        )
        .await;
    assert!(wait.is_err());
    let unknown = gate.call("get", json!({"task_id": "a2a_00"})).await;
    assert!(unknown.expect_err("task").contains("no task"));
}

#[tokio::test]
async fn running_tasks_are_bounded_and_one_canceled_early_frees_its_place() {
    let fake = FakeSandbox::new(Stage::Starting);
    let gate = gate(&fake, 1);
    let first = parsed(send(&gate, "exec").await);
    assert_eq!(first["note"], "the sandbox is starting");
    assert!(send(&gate, "exec")
        .await
        .expect_err("bound")
        .contains("allows 1"));

    let canceled = parsed(
        gate.call("cancel", json!({"task_id": first["task_id"]}))
            .await,
    );
    assert_eq!(canceled["state"], CANCELED);
    assert!(send(&gate, "exec").await.is_ok());
}

#[tokio::test]
async fn a_sandbox_that_failed_fails_its_tasks() {
    let fake = FakeSandbox::new(Stage::Failed("recipe exited 1".into()));
    let gate = gate(&fake, 4);
    let failed = parsed(send(&gate, "exec").await);
    assert_eq!(failed["state"], FAILED);
    assert!(failed["note"]
        .as_str()
        .expect("note")
        .contains("recipe exited 1"));
}

#[tokio::test]
async fn reset_stops_the_sandbox_and_cancels_what_it_held() {
    let fake = FakeSandbox::new(Stage::Starting);
    let gate = gate(&fake, 4);
    let open = parsed(send(&gate, "exec").await);
    let reset = parsed(send(&gate, "reset").await);
    assert_eq!(reset["state"], COMPLETED);
    assert_eq!(*fake.stops.lock().expect("stops"), 1);
    let after = parsed(gate.call("get", json!({"task_id": open["task_id"]})).await);
    assert_eq!(after["state"], CANCELED);
}

#[tokio::test]
async fn peers_lists_the_policy_with_the_sandbox_state() {
    let fake = FakeSandbox::new(Stage::Building);
    let gate = gate(&fake, 4);
    let peers = parsed(gate.call("peers", json!({})).await);
    assert_eq!(peers[0]["name"], "sandbox");
    assert_eq!(peers[0]["skills"], json!(["exec", "reset"]));
    assert_eq!(peers[0]["state"], "building its branch");
    assert!(gate.call("peers", json!({"x": 1})).await.is_err());
}

type Seen = Arc<Mutex<Vec<(String, Value, Option<String>)>>>;

/// A remote A2A agent on loopback: its card at /card, JSON-RPC at /a2a answered by `answer`.
async fn remote_agent(
    answer: impl Fn(&str, &Value) -> Value + Send + Sync + 'static,
    interface: Option<&str>,
) -> (MockServer, Value, Seen) {
    let server = MockServer::start().await;
    let url = interface.map_or_else(|| format!("{}/a2a", server.uri()), str::to_owned);
    let card = json!({
        "name": "Beta",
        "description": "Finds things.",
        "version": "1",
        "supportedInterfaces": [{"url": url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "skills": [{"id": "search", "name": "Search", "description": "Searches.", "tags": []}],
    });
    Mock::given(method("GET"))
        .and(path("/card"))
        .respond_with(ResponseTemplate::new(200).set_body_json(card.clone()))
        .mount(&server)
        .await;
    let seen: Seen = Arc::default();
    let held = Arc::clone(&seen);
    Mock::given(method("POST"))
        .and(path("/a2a"))
        .respond_with(move |request: &Request| {
            let message: Value = serde_json::from_slice(&request.body).expect("json");
            let name = message["method"].as_str().expect("method").to_owned();
            let credential = request
                .headers
                .get("authorization")
                .or_else(|| request.headers.get("x-api-key"))
                .and_then(|value| value.to_str().ok())
                .map(str::to_owned);
            let result = answer(&name, &message["params"]);
            held.lock()
                .expect("seen")
                .push((name, message["params"].clone(), credential));
            ResponseTemplate::new(200)
                .set_body_json(json!({"jsonrpc": "2.0", "id": message["id"], "result": result}))
        })
        .mount(&server)
        .await;
    (server, card, seen)
}

fn agent_policy(server: &MockServer, card: &Value, auth: &str, header: Option<&str>) -> Value {
    json!({"peers": [{
        "name": "beta",
        "agent": "beta",
        "card_url": format!("{}/card", server.uri()),
        "card_digest": remote::digest(card),
        "interface_url": format!("{}/a2a", server.uri()),
        "credential": "beta-token",
        "auth": auth,
        "header": header,
        "timeout_seconds": 5,
        "max_calls_per_minute": 600,
        "max_input_bytes": 1024,
    }], "max_tasks": 2})
}

fn agent_gate(policy: &Value) -> A2aGate {
    let gate = A2aGate::with_backend("run_a", Some(policy), None).expect("policy");
    let credential = RunCredential {
        value: "beta-secret\n".into(),
        expires_at: u64::MAX,
    };
    gate.refresh(&BTreeMap::from([("beta-token".to_owned(), credential)]));
    gate
}

async fn send_to(gate: &A2aGate, arguments: Value) -> Value {
    let text = gate.call("send", arguments).await.expect("send");
    serde_json::from_str(&text).expect("json")
}

fn task_view(state: &str) -> Value {
    json!({"id": "t1", "contextId": "c1", "status": {"state": state}})
}

#[tokio::test]
async fn a_remote_agent_answers_a_task_and_its_words_are_marked() {
    let (server, card, seen) = remote_agent(
        |name, _| match name {
            "SendMessage" => json!({"task": task_view("TASK_STATE_WORKING")}),
            _ => json!({
                "id": "t1",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"artifactId": "a", "parts": [
                    {"text": "found beta-secret"},
                    {"data": {"n": 1}},
                    {"filename": "x.txt", "mediaType": "text/plain", "url": "https://example.com/x"},
                ]}],
            }),
        },
        None,
    )
    .await;
    let gate = agent_gate(&agent_policy(&server, &card, "bearer", None));

    let task = send_to(
        &gate,
        json!({"peer": "beta", "text": "find", "wait_seconds": 5}),
    )
    .await;

    assert_eq!(task["state"], "TASK_STATE_COMPLETED");
    assert_eq!(task["output"], "found <redacted>");
    assert_eq!(task["data"], json!([{"n": 1}]));
    assert_eq!(
        task["files"],
        json!([{"name": "x.txt", "media_type": "text/plain"}])
    );
    assert!(task["untrusted"]
        .as_str()
        .expect("marked")
        .contains("remote agent beta"));
    assert!(task.get("skill").is_none());
    let seen = seen.lock().expect("seen").clone();
    assert_eq!(seen[0].0, "SendMessage");
    assert_eq!(seen[0].1["message"]["parts"], json!([{"text": "find"}]));
    assert_eq!(seen[0].2.as_deref(), Some("Bearer beta-secret"));
    assert_eq!(seen[1].0, "GetTask");
    assert_eq!(seen[1].1, json!({"id": "t1"}));
}

#[tokio::test]
async fn a_card_changed_since_it_was_pinned_refuses_the_agent() {
    let (server, card, seen) = remote_agent(|_, _| json!({}), None).await;
    let mut policy = agent_policy(&server, &card, "bearer", None);
    policy["peers"][0]["card_digest"] = json!(remote::digest(&json!({"name": "Other"})));
    let gate = agent_gate(&policy);

    let task = send_to(&gate, json!({"peer": "beta", "text": "find"})).await;

    assert_eq!(task["state"], "TASK_STATE_FAILED");
    assert!(task["note"]
        .as_str()
        .expect("note")
        .contains("changed since an operator pinned it"));
    assert!(seen.lock().expect("seen").is_empty());
}

#[tokio::test]
async fn a_task_waiting_for_input_takes_the_answer() {
    let (server, card, seen) = remote_agent(
        |name, params| match (name, params["message"].get("taskId")) {
            ("SendMessage", None) => json!({"task": task_view("TASK_STATE_INPUT_REQUIRED")}),
            ("SendMessage", Some(_)) => json!({"task": task_view("TASK_STATE_COMPLETED")}),
            _ => task_view("TASK_STATE_INPUT_REQUIRED"),
        },
        None,
    )
    .await;
    let gate = agent_gate(&agent_policy(&server, &card, "bearer", None));

    let asked = send_to(
        &gate,
        json!({"peer": "beta", "text": "book", "wait_seconds": 5}),
    )
    .await;
    let task_id = asked["task_id"].as_str().expect("id").to_owned();
    let answered = send_to(
        &gate,
        json!({"peer": "beta", "text": "tuesday", "task_id": task_id}),
    )
    .await;

    assert_eq!(asked["state"], "TASK_STATE_INPUT_REQUIRED");
    assert_eq!(answered["state"], "TASK_STATE_COMPLETED");
    assert_eq!(answered["task_id"], json!(task_id));
    let seen = seen.lock().expect("seen").clone();
    let message = &seen.last().expect("answer").1["message"];
    assert_eq!(
        (message["taskId"].clone(), message["contextId"].clone()),
        (json!("t1"), json!("c1"))
    );
    let again = gate
        .call(
            "send",
            json!({"peer": "beta", "text": "x", "task_id": task_id}),
        )
        .await;
    assert!(again.is_err());
}

#[tokio::test]
async fn an_agent_asking_for_credentials_fails_the_task() {
    let (server, card, _) = remote_agent(
        |_, _| json!({"task": task_view("TASK_STATE_AUTH_REQUIRED")}),
        None,
    )
    .await;
    let gate = agent_gate(&agent_policy(&server, &card, "bearer", None));

    let task = send_to(&gate, json!({"peer": "beta", "text": "find"})).await;

    assert_eq!(task["state"], "TASK_STATE_FAILED");
    assert!(task["note"]
        .as_str()
        .expect("note")
        .contains("naos passes none"));
}

#[tokio::test]
async fn a_message_over_the_agent_limit_is_not_sent() {
    let (server, card, seen) = remote_agent(|_, _| json!({}), None).await;
    let gate = agent_gate(&agent_policy(&server, &card, "bearer", None));

    let task = send_to(&gate, json!({"peer": "beta", "text": "x".repeat(2000)})).await;
    let skill = gate
        .call(
            "send",
            json!({"peer": "beta", "skill": "exec", "text": "x"}),
        )
        .await;

    assert_eq!(task["state"], "TASK_STATE_FAILED");
    assert!(task["note"].as_str().expect("note").contains("1024 bytes"));
    assert!(seen.lock().expect("seen").is_empty());
    assert!(skill.is_err());
}

#[tokio::test]
async fn a_header_credential_is_sent_in_its_header_and_an_answer_with_no_task_completes() {
    let (server, card, seen) = remote_agent(
        |_, _| json!({"message": {"role": "ROLE_AGENT", "parts": [{"text": "hello"}]}}),
        None,
    )
    .await;
    let gate = agent_gate(&agent_policy(&server, &card, "header", Some("X-Api-Key")));

    let task = send_to(&gate, json!({"peer": "beta", "input": {"q": 1}})).await;

    assert_eq!(task["state"], "TASK_STATE_COMPLETED");
    assert_eq!(task["output"], "hello");
    let seen = seen.lock().expect("seen").clone();
    assert_eq!(seen[0].1["message"]["parts"], json!([{"data": {"q": 1}}]));
    assert_eq!(seen[0].2.as_deref(), Some("beta-secret"));
}

#[tokio::test]
async fn the_peers_describe_a_remote_agent_from_its_card() {
    let (server, card, _) = remote_agent(|_, _| json!({}), None).await;
    let gate = agent_gate(&agent_policy(&server, &card, "bearer", None));

    let peers: Value =
        serde_json::from_str(&gate.call("peers", json!({})).await.expect("peers")).expect("json");

    assert_eq!(peers[0]["state"], "ready");
    assert_eq!(peers[0]["description"], "Finds things.");
    assert_eq!(peers[0]["skills"][0]["id"], "search");
    assert!(peers[0]["untrusted"].is_string());
}

#[tokio::test]
async fn an_agent_without_its_credential_is_unavailable() {
    let (server, card, _) = remote_agent(|_, _| json!({}), None).await;
    let gate = A2aGate::with_backend(
        "run_a",
        Some(&agent_policy(&server, &card, "bearer", None)),
        None,
    )
    .expect("policy");

    let peers: Value =
        serde_json::from_str(&gate.call("peers", json!({})).await.expect("peers")).expect("json");

    assert_eq!(
        peers[0]["state"],
        "unavailable: the agent's credential is unavailable"
    );
}

#[test]
fn a_card_digest_ignores_key_order_and_whitespace() {
    let one: Value = serde_json::from_str(r#"{"b": 1, "a": {"d": [2, {"f": 1, "e": 0}], "c": 3}}"#)
        .expect("json");
    let two: Value =
        serde_json::from_str(r#"{"a":{"c":3,"d":[2,{"e":0,"f":1}]},"b":1}"#).expect("json");

    assert_eq!(remote::digest(&one), remote::digest(&two));
    assert_ne!(remote::digest(&one), remote::digest(&json!({"b": 2})));
    assert!(remote::digest(&one).starts_with("sha256:"));
}

#[tokio::test]
async fn the_operator_reads_a_card_with_its_digest_and_interface() {
    let (server, card, _) = remote_agent(|_, _| json!({}), None).await;
    let (elsewhere, _, _) =
        remote_agent(|_, _| json!({}), Some("https://beta.example.com/a2a")).await;

    let read = remote::card_for_operator(
        &json!({"card_url": format!("{}/card", server.uri()), "timeout_seconds": 5}),
        None,
        Arc::default(),
    )
    .await
    .expect("card");
    let off = remote::card_for_operator(
        &json!({"card_url": format!("{}/card", elsewhere.uri())}),
        None,
        Arc::default(),
    )
    .await
    .expect("card");

    assert_eq!(read["digest"], json!(remote::digest(&card)));
    assert_eq!(
        read["interface_url"],
        json!(format!("{}/a2a", server.uri()))
    );
    assert!(read["problem"].is_null());
    assert!(off["interface_url"].is_null());
    assert_eq!(
        off["problem"],
        "the card's JSON-RPC interface is on another host"
    );
}

#[test]
fn an_agent_whose_interface_is_off_its_card_host_is_refused() {
    let policy = json!({"peers": [{
        "name": "beta", "agent": "beta",
        "card_url": "https://beta.example.com/card", "card_digest": "sha256:00",
        "interface_url": "https://gamma.example.com/a2a", "credential": null,
        "auth": "bearer", "header": null, "timeout_seconds": 5,
        "max_calls_per_minute": 60, "max_input_bytes": 1024,
    }]});

    assert!(A2aGate::with_backend("run_a", Some(&policy), None).is_err());
}

fn run_gate(api: &Arc<runs::tests::FakeTasks>) -> A2aGate {
    let policy = json!({"peers": [{"name": "reviewer", "run": "review"}], "max_tasks": 1});
    A2aGate::with_runs("run_a", &policy, Arc::clone(api) as Arc<dyn RunTasks>)
}

#[tokio::test]
async fn a_task_for_another_run_goes_through_the_api_and_its_answer_is_marked() {
    let api = Arc::new(runs::tests::FakeTasks::default());
    let gate = run_gate(&api);
    let mut done = runs::tests::held("a2atask_alpha", "completed");
    done.output = Some("looks fine".into());
    api.answer(Ok(runs::tests::held("a2atask_alpha", "submitted")));
    api.answer(Ok(done));

    let sent = send_to(
        &gate,
        json!({"peer": "reviewer", "text": "review alpha", "input": {"path": "beta"}, "wait_seconds": 2}),
    )
    .await;

    assert_eq!(sent["state"], COMPLETED);
    assert_eq!(sent["run"], "review");
    assert_eq!(sent["output"], "looks fine");
    assert!(sent["untrusted"]
        .as_str()
        .expect("marked")
        .contains("another run serving review"));
    assert!(sent.get("skill").is_none());
    let calls = api.calls();
    assert_eq!(
        calls[0],
        json!({"send": "run_a", "peer": "reviewer", "text": "review alpha", "data": {"path": "beta"}})
    );
    assert_eq!(calls[1], json!({"read": "run_a", "task": "a2atask_alpha"}));
    let listed = parsed(gate.call("peers", json!({})).await);
    assert_eq!(listed[0]["run"], "review");
}

#[tokio::test]
async fn a_refused_task_for_another_run_is_worded_and_holds_no_place() {
    let api = Arc::new(runs::tests::FakeTasks::default());
    let gate = run_gate(&api);
    api.answer(Err(AgentError::Conflict(
        json!({"error": "a2a_run_unaccepted"}).to_string(),
    )));

    let refused = gate
        .call("send", json!({"peer": "reviewer", "text": "review alpha"}))
        .await;

    assert_eq!(
        refused.expect_err("refused"),
        "the runs serving review do not accept the a2a policy of this run"
    );
    for arguments in [
        json!({"peer": "reviewer"}),
        json!({"peer": "reviewer", "text": "a", "skill": "exec"}),
        json!({"peer": "reviewer", "text": "a", "task_id": "a2a_x"}),
    ] {
        assert!(gate.call("send", arguments).await.is_err());
    }
    let sent = send_to(&gate, json!({"peer": "reviewer", "text": "review alpha"})).await;
    assert_eq!(sent["state"], "TASK_STATE_WORKING");
}

#[tokio::test]
async fn a_task_for_another_run_is_canceled_through_the_api() {
    let api = Arc::new(runs::tests::FakeTasks::default());
    let gate = run_gate(&api);
    api.answer(Ok(runs::tests::held("a2atask_alpha", "working")));
    let sent = send_to(&gate, json!({"peer": "reviewer", "text": "review alpha"})).await;
    api.answer(Ok(runs::tests::held("a2atask_alpha", "canceled")));

    let canceled = parsed(
        gate.call("cancel", json!({"task_id": sent["task_id"]}))
            .await,
    );

    assert_eq!(canceled["state"], CANCELED);
    assert_eq!(
        api.calls()[2],
        json!({"cancel": "run_a", "task": "a2atask_alpha"})
    );
}

#[test]
fn a_policy_that_serves_and_names_a_run_peer_parses() {
    let policy = json!({
        "peers": [{"name": "reviewer", "run": "review"}],
        "max_tasks": 2,
        "serve": {"name": "builder", "accept": ["a2apol_alpha"], "max_tasks": 1, "task_timeout_seconds": 600},
    });
    let (peers, max_tasks) = parse(Some(&policy)).expect("parsed");
    assert_eq!(max_tasks, 2);
    assert!(matches!(&peers[0], PeerDoc::Run(doc) if doc.run == "review"));
    assert!(parse(Some(&json!({"peers": [], "serve": {"name": "builder"}}))).is_ok());
}
