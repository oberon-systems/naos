use std::collections::VecDeque;
use std::sync::Mutex;

use serde_json::json;

use super::*;
use crate::libs::testing::ScriptedAgent;

/// The API as a serving or calling runner sees it, answering from a script.
#[derive(Default)]
pub struct FakeTasks {
    pub answers: Mutex<VecDeque<Result<RunTask, AgentError>>>,
    pub calls: Mutex<Vec<Value>>,
}

impl FakeTasks {
    pub fn answer(&self, answer: Result<RunTask, AgentError>) {
        self.answers.lock().expect("answers").push_back(answer);
    }

    pub fn calls(&self) -> Vec<Value> {
        self.calls.lock().expect("calls").clone()
    }

    fn take(&self, call: Value) -> Answer<'_, RunTask> {
        self.calls.lock().expect("calls").push(call);
        let answer = self
            .answers
            .lock()
            .expect("answers")
            .pop_front()
            .unwrap_or_else(|| Ok(held("a2atask_alpha", WORKING)));
        Box::pin(async move { answer })
    }
}

impl RunTasks for FakeTasks {
    fn send<'a>(
        &'a self,
        run_id: &'a str,
        peer: &'a str,
        text: &'a str,
        data: Option<&'a Value>,
    ) -> Answer<'a, RunTask> {
        self.take(json!({"send": run_id, "peer": peer, "text": text, "data": data}))
    }

    fn read<'a>(&'a self, run_id: &'a str, task_id: &'a str) -> Answer<'a, RunTask> {
        self.take(json!({"read": run_id, "task": task_id}))
    }

    fn cancel<'a>(&'a self, run_id: &'a str, task_id: &'a str) -> Answer<'a, RunTask> {
        self.take(json!({"cancel": run_id, "task": task_id}))
    }

    fn report<'a>(
        &'a self,
        run_id: &'a str,
        task_id: &'a str,
        report: &'a TaskReport,
    ) -> Answer<'a, RunTask> {
        self.take(json!({"report": run_id, "task": task_id, "body": report}))
    }
}

pub fn held(id: &str, state: &str) -> RunTask {
    RunTask {
        id: id.into(),
        state: state.into(),
        output: None,
        output_data: None,
        error: None,
    }
}

fn served(id: &str, cancel: bool) -> ServedTask {
    ServedTask {
        id: id.into(),
        state: if cancel { WORKING } else { SUBMITTED }.into(),
        text: "review alpha".into(),
        data: Some(json!({"path": "beta"})),
        cancel,
        timeout_seconds: 120,
    }
}

fn rpc(result: Value) -> Value {
    json!({"jsonrpc": "2.0", "id": 1, "result": result})
}

fn view(state: &str, output: &str, note: Option<&str>) -> Value {
    let mut view = json!({
        "id": "task_gamma",
        "status": {"state": state},
        "artifacts": [{"artifactId": "output", "parts": [{"text": output}]}],
    });
    if let Some(note) = note {
        view["status"]["message"] = json!({"parts": [{"text": note}]});
    }
    view
}

fn reports(api: &FakeTasks) -> Vec<Value> {
    api.calls()
        .into_iter()
        .map(|call| call["body"].clone())
        .collect()
}

#[tokio::test]
async fn a_served_task_goes_to_the_guest_and_its_end_is_reported() {
    let agent = ScriptedAgent::default();
    agent.answer(
        200,
        rpc(json!({"task": view("TASK_STATE_WORKING", "", None)})),
    );
    agent.answer(200, rpc(view("TASK_STATE_COMPLETED", "beta\n", None)));
    let guest = Client::new(agent.clone());
    let api = FakeTasks::default();
    let tasks = [served("a2atask_alpha", false)];
    let mut held = HashMap::new();

    pass("run_b", Some(&guest), &api, &tasks, &mut held).await;
    pass("run_b", Some(&guest), &api, &tasks, &mut held).await;
    pass("run_b", Some(&guest), &api, &tasks, &mut held).await;

    assert_eq!(
        reports(&api),
        [
            json!({"state": "working"}),
            json!({"state": "completed", "output": "beta\n"}),
        ]
    );
    assert_eq!(api.calls()[1]["task"], "a2atask_alpha");
    let requests = agent.requests();
    assert_eq!(requests.len(), 2);
    for part in [
        "\"messageId\":\"a2atask_alpha\"",
        "\"text\":\"review alpha\"",
        "\"data\":{\"path\":\"beta\"}",
        "\"timeoutSeconds\":120",
    ] {
        assert!(requests[0].contains(part), "{}", requests[0]);
    }
    assert!(requests[1].contains("GetTask"), "{}", requests[1]);
}

#[tokio::test]
async fn a_canceled_task_is_canceled_in_the_guest_and_one_the_api_dropped_too() {
    let agent = ScriptedAgent::default();
    agent.answer(
        200,
        rpc(json!({"task": view("TASK_STATE_WORKING", "", None)})),
    );
    agent.answer(200, rpc(view("TASK_STATE_CANCELED", "", Some("canceled"))));
    let guest = Client::new(agent.clone());
    let api = FakeTasks::default();
    let mut held = HashMap::new();

    pass(
        "run_b",
        Some(&guest),
        &api,
        &[served("a2atask_alpha", true)],
        &mut held,
    )
    .await;
    pass(
        "run_b",
        Some(&guest),
        &api,
        &[served("a2atask_alpha", true)],
        &mut held,
    )
    .await;

    assert_eq!(
        reports(&api),
        [json!({"state": "canceled", "error": "canceled"})]
    );
    assert!(agent.requests()[1].contains("CancelTask"));

    agent.answer(
        200,
        rpc(json!({"task": view("TASK_STATE_WORKING", "", None)})),
    );
    agent.answer(200, rpc(view("TASK_STATE_CANCELED", "", None)));
    pass(
        "run_b",
        Some(&guest),
        &api,
        &[served("a2atask_beta", false)],
        &mut held,
    )
    .await;
    pass("run_b", Some(&guest), &api, &[], &mut held).await;

    assert!(held.is_empty());
    assert!(agent.requests()[3].contains("CancelTask"));
    assert_eq!(agent.requests().len(), 4);
}

#[tokio::test]
async fn a_run_started_without_serving_fails_its_tasks_once() {
    let api = FakeTasks::default();
    let tasks = [served("a2atask_alpha", false)];
    let mut held = HashMap::new();

    pass::<ScriptedAgent>("run_b", None, &api, &tasks, &mut held).await;
    pass::<ScriptedAgent>("run_b", None, &api, &tasks, &mut held).await;

    assert_eq!(
        reports(&api),
        [json!({"state": "failed", "error": NOT_SERVING})]
    );
}

#[tokio::test]
async fn a_guest_not_up_yet_is_tried_again() {
    let agent = ScriptedAgent::default();
    let guest = Client::new(agent.clone());
    let api = FakeTasks::default();
    let tasks = [served("a2atask_alpha", false)];
    let mut held = HashMap::new();

    agent.answer(503, json!({}));
    pass("run_b", Some(&guest), &api, &tasks, &mut held).await;
    assert!(held.is_empty());
    assert!(api.calls().is_empty());

    agent.answer(
        200,
        rpc(json!({"task": view("TASK_STATE_REJECTED", "", Some("1 tasks are open already"))})),
    );
    pass("run_b", Some(&guest), &api, &tasks, &mut held).await;
    assert_eq!(
        reports(&api),
        [json!({"state": "failed", "error": "1 tasks are open already"})]
    );
}

#[test]
fn a_refusal_of_the_api_is_worded_for_the_agent() {
    let conflict =
        |code: &str| AgentError::Conflict(json!({"error": code, "error_id": "x"}).to_string());
    assert_eq!(
        refusal(&conflict("a2a_run_unserved"), "reviewer"),
        "no started run serves reviewer"
    );
    assert_eq!(
        refusal(&conflict("a2a_run_unaccepted"), "reviewer"),
        "the runs serving reviewer do not accept the a2a policy of this run"
    );
    assert_eq!(
        refusal(&AgentError::Unauthorized, "reviewer"),
        AgentError::Unauthorized.to_string()
    );
    assert_eq!(a2a_state("submitted"), "TASK_STATE_SUBMITTED");
    assert_eq!(a2a_state("beta"), "TASK_STATE_FAILED");
}

#[test]
fn an_output_is_cut_to_its_tail_on_a_char_boundary() {
    let text = format!("{}é", "a".repeat(MAX_OUTPUT));
    let cut = tail(&text, MAX_OUTPUT);
    assert!(cut.len() <= MAX_OUTPUT);
    assert!(cut.ends_with('é'));
    assert_eq!(head("éa", 1), "");
}
