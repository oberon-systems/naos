use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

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
