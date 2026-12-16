use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::sync::atomic::Ordering;

use tempfile::TempDir;

use super::*;
use crate::libs::api::RunStatus;
use crate::libs::audit::Event;
use crate::libs::config::{parse_api_url, RuntimeConfig};
use crate::libs::testing::{dead_vm, desired, desired_run, vm, FakeApi, FakeRuntime, FakeSource};

fn setup(runtime: FakeRuntime) -> (TempDir, Agent<FakeApi, FakeRuntime>) {
    let dir = tempfile::tempdir().expect("tempdir");
    let enrollment = dir.path().join("enrollment");
    fs::write(&enrollment, "enroll-alpha\n").expect("write");
    fs::set_permissions(&enrollment, fs::Permissions::from_mode(0o600)).expect("chmod");
    let config = Config {
        api_url: parse_api_url("http://127.0.0.1:8000").expect("url"),
        name: "alpha".into(),
        capacity: 2,
        zone: Some("zone-a".into()),
        labels: vec!["ci".into()],
        state_dir: dir.path().to_path_buf(),
        enrollment_token_file: enrollment,
        runtime: RuntimeConfig {
            vm_dir: dir.path().join("runs"),
            qemu_binary: "/bin/false".into(),
            qemu_img: "/bin/false".into(),
            git_binary: "/bin/false".into(),
            virtiofsd_binary: "/bin/false".into(),
            image_max_bytes: 1024,
            unsecured: Default::default(),
        },
    };
    let images = Box::new(FakeSource::new(b"qcow2-alpha"));
    let agent = Agent::new(&config, FakeApi::default(), runtime, images);
    (dir, agent)
}

#[tokio::test]
async fn first_cycle_registers_and_persists_credentials() {
    let (dir, mut agent) = setup(FakeRuntime::default());
    agent.api.serve(desired(vec![]));

    agent.cycle().await.expect("cycle");

    let stored = CredentialStore::new(dir.path()).load().expect("load");
    assert_eq!(stored.map(|c| c.token), Some("token-1".into()));
    assert_eq!(agent.interval(), Duration::from_secs(20));
}

#[tokio::test]
async fn every_heartbeat_carries_where_the_agent_runs() {
    let (_dir, mut agent) = setup(FakeRuntime::default());
    agent.api.serve(desired(vec![]));

    agent.cycle().await.expect("cycle");

    let placements = agent.api.placements();
    assert_eq!(placements.len(), 1);
    assert_eq!(placements[0].zone.as_deref(), Some("zone-a"));
    assert_eq!(placements[0].labels, ["ci"]);
    assert_eq!(placements[0].version, env!("CARGO_PKG_VERSION"));
}

#[tokio::test]
async fn restart_reuses_stored_credentials() {
    let (dir, mut agent) = setup(FakeRuntime::with_vms(vec![vm("run_a")]));
    CredentialStore::new(dir.path())
        .save(&agent.api.credentials())
        .expect("save");
    agent
        .api
        .serve(desired(vec![desired_run("run_a", RunStatus::Started)]));

    assert_eq!(agent.cycle().await.expect("cycle"), 0);

    assert_eq!(agent.api.registrations.load(Ordering::SeqCst), 0);
    assert_eq!(agent.runtime.vms(), vec![vm("run_a")]);
    assert!(agent.api.transitions().is_empty());
}

#[tokio::test]
async fn rejected_credentials_are_dropped_and_reregistered() {
    let (dir, mut agent) = setup(FakeRuntime::default());
    agent.api.serve(desired(vec![]));
    agent.cycle().await.expect("first cycle");
    agent.api.reject_next_heartbeats(1);

    assert!(matches!(agent.cycle().await, Err(AgentError::Unauthorized)));
    assert_eq!(CredentialStore::new(dir.path()).load().expect("load"), None);

    agent.cycle().await.expect("third cycle");
    assert_eq!(agent.api.registrations.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn a_refused_first_heartbeat_fences_before_dropping_the_credentials() {
    let (_dir, mut agent) = setup(FakeRuntime::with_vms(vec![vm("run_a")]));
    agent
        .api
        .serve(desired(vec![desired_run("run_a", RunStatus::Started)]));
    agent.cycle().await.expect("first cycle");
    agent.api.reject_next_heartbeats(1);

    assert!(matches!(agent.cycle().await, Err(AgentError::Unauthorized)));

    assert_eq!(agent.runtime.revoked(), 1);
    assert!(agent.runtime.vms().is_empty());
}

/// Runs passes the way `serve` does until the lease is fenced; answers when that happened.
async fn fenced_after(heartbeat: Duration) -> Duration {
    let (_dir, mut agent) = setup(FakeRuntime::with_vms(vec![vm("run_a")]));
    agent.api.grant_lease_ttl(6);
    agent
        .api
        .serve(desired(vec![desired_run("run_a", RunStatus::Started)]));
    agent.api.lose_heartbeats_after(1, heartbeat);
    let started = Instant::now();
    agent.cycle().await.expect("first cycle");

    while agent.runtime.revoked() == 0 && started.elapsed() < Duration::from_secs(12) {
        tokio::time::sleep(agent.pause()).await;
        let _ = agent.cycle().await;
    }
    assert_eq!(agent.runtime.revoked(), 1);
    started.elapsed()
}

#[tokio::test]
async fn a_heartbeat_failing_past_the_deadline_fences_at_once() {
    let fenced = fenced_after(Duration::from_millis(1500)).await;

    assert!(fenced < Duration::from_secs(8), "{fenced:?}");
}

#[tokio::test]
async fn the_wait_between_passes_ends_at_the_deadline() {
    let (_dir, mut agent) = setup(FakeRuntime::default());
    agent.lease.renewed(
        Instant::now() - Duration::from_millis(5500),
        Duration::from_secs(6),
    );

    assert_eq!(agent.interval(), Duration::from_secs(2));
    assert!(
        agent.pause() <= Duration::from_millis(500),
        "{:?}",
        agent.pause()
    );
}

#[tokio::test]
async fn rotated_token_is_persisted() {
    let (dir, mut agent) = setup(FakeRuntime::default());
    agent.api.serve(desired(vec![]));
    agent.api.rotate_to("token-rotated");

    agent.cycle().await.expect("cycle");

    let stored = CredentialStore::new(dir.path()).load().expect("load");
    assert_eq!(stored.map(|c| c.token), Some("token-rotated".into()));
}

#[tokio::test]
async fn unknown_desired_state_destroys_nothing() {
    let (_dir, mut agent) = setup(FakeRuntime::with_vms(vec![vm("run_a")]));

    assert!(matches!(agent.cycle().await, Err(AgentError::Transport(_))));

    assert_eq!(agent.runtime.vms(), vec![vm("run_a")]);
}

#[tokio::test]
async fn unavailable_runtime_offers_no_capacity() {
    let runtime = FakeRuntime::default();
    runtime.make_unavailable();
    let (_dir, mut agent) = setup(runtime);
    agent.api.serve(desired(vec![]));

    assert!(matches!(agent.cycle().await, Err(AgentError::Runtime(_))));

    assert_eq!(agent.api.capacities(), vec![0]);
    assert!(agent.api.transitions().is_empty());
}

#[tokio::test]
async fn slow_start_keeps_the_lease_alive() {
    let runtime = FakeRuntime::default();
    runtime.delay_ensure(Duration::from_millis(2500));
    let (_dir, mut agent) = setup(runtime);
    agent.api.grant_lease_ttl(3);
    agent
        .api
        .serve(desired(vec![desired_run("run_a", RunStatus::Pending)]));

    assert_eq!(agent.cycle().await.expect("cycle"), 0);

    assert!(agent.api.capacities().len() >= 2);
    assert_eq!(
        agent.api.transitions(),
        vec![
            ("run_a".into(), RunStatus::Pending, RunStatus::Starting),
            ("run_a".into(), RunStatus::Starting, RunStatus::Started),
        ]
    );
}

#[tokio::test]
async fn a_lease_lost_during_reconcile_fences_before_the_pass_ends() {
    let runtime = FakeRuntime::default();
    runtime.delay_ensure(Duration::from_secs(5));
    let (_dir, mut agent) = setup(runtime);
    agent.api.grant_lease_ttl(3);
    agent.api.reject_heartbeats_after(1);
    agent
        .api
        .serve(desired(vec![desired_run("run_a", RunStatus::Pending)]));

    let started = Instant::now();
    let outcome = agent.cycle().await;

    assert!(matches!(outcome, Err(AgentError::Unauthorized)));
    assert!(started.elapsed() < Duration::from_secs(4));
    assert_eq!(agent.runtime.revoked(), 1);
}

#[tokio::test]
async fn expired_lease_fences_every_vm() {
    let (_dir, mut agent) = setup(FakeRuntime::with_vms(vec![vm("run_a"), vm("run_b")]));
    agent.lease = LeaseClock::starting(Instant::now(), Duration::ZERO);

    let _ = agent.cycle().await;

    assert!(agent.runtime.vms().is_empty());
}

#[tokio::test]
async fn an_expired_lease_revokes_every_run_even_when_the_vms_cannot_be_listed() {
    let runtime = FakeRuntime::with_vms(vec![vm("run_a")]);
    runtime.make_unavailable();
    let (_dir, mut agent) = setup(runtime);
    agent.lease = LeaseClock::starting(Instant::now(), Duration::ZERO);

    let _ = agent.cycle().await;

    assert_eq!(agent.runtime.revoked(), 1);
}

#[tokio::test]
async fn a_live_lease_revokes_nothing() {
    let (_dir, mut agent) = setup(FakeRuntime::with_vms(vec![vm("run_a")]));

    let _ = agent.cycle().await;

    assert_eq!(agent.runtime.revoked(), 0);
}

#[tokio::test]
async fn an_expired_lease_leaves_stopped_vms_to_the_reconciler() {
    let (_dir, mut agent) = setup(FakeRuntime::with_vms(vec![vm("run_a"), dead_vm("run_b")]));
    agent.lease = LeaseClock::starting(Instant::now(), Duration::ZERO);

    let _ = agent.cycle().await;

    assert_eq!(agent.runtime.vms(), vec![dead_vm("run_b")]);
}

fn spooled(dir: &TempDir) -> Event {
    let fields = serde_json::json!({ "run_id": "run_a" });
    let event =
        Event::new("run_claimed", fields.as_object().cloned().expect("object")).expect("id");
    Spool::new(dir.path()).append(&event).expect("append");
    event
}

#[tokio::test]
async fn a_cycle_posts_spooled_events_and_acks_them() {
    let (dir, mut agent) = setup(FakeRuntime::default());
    agent.api.serve(desired(vec![]));
    let event = spooled(&dir);

    agent.cycle().await.expect("cycle");

    assert_eq!(agent.api.events(), vec![event]);
    assert!(Spool::new(dir.path())
        .take(10)
        .expect("take")
        .events
        .is_empty());
}

#[tokio::test]
async fn a_failed_post_keeps_the_spool() {
    let (dir, mut agent) = setup(FakeRuntime::default());
    agent.api.serve(desired(vec![]));
    agent.api.fail_events(true);
    let event = spooled(&dir);

    agent.cycle().await.expect("cycle");
    assert_eq!(
        Spool::new(dir.path()).take(10).expect("take").events,
        vec![event.clone()]
    );

    agent.api.fail_events(false);
    agent.cycle().await.expect("cycle");
    assert_eq!(agent.api.events(), vec![event]);
}

fn branch_report(status: &str) -> crate::libs::api::BranchReport {
    crate::libs::api::BranchReport {
        profile_id: None,
        profile_name: "alpha".into(),
        image_id: "img_alpha".into(),
        image_digest: "0".repeat(64),
        recipe_digest: None,
        status: status.into(),
        size_bytes: None,
        exit_code: None,
        log_tail: None,
        built_at: None,
        used_at: None,
    }
}

#[tokio::test]
async fn listed_branches_are_kept_and_an_older_api_drops_none() {
    let (_dir, mut agent) = setup(FakeRuntime::default());
    agent.api.serve(desired(vec![]));
    agent.cycle().await.expect("cycle");
    assert!(agent.runtime.kept_branches().is_empty());

    let mut state = desired(vec![]);
    state.branches = Some(vec!["a".repeat(64)]);
    agent.api.serve(state);
    agent.cycle().await.expect("cycle");

    let kept = agent.runtime.kept_branches();
    assert_eq!(kept.len(), 1);
    assert!(kept[0].contains(&"a".repeat(64)));
}

#[tokio::test]
async fn branch_reports_reach_the_api_once_and_wait_while_it_is_down() {
    let (_dir, mut agent) = setup(FakeRuntime::default());
    agent.api.serve(desired(vec![]));
    let key = "b".repeat(64);
    agent.runtime.queue_branch(&key, branch_report("building"));
    agent.api.branches_down(true);

    agent.cycle().await.expect("cycle");
    assert!(agent.api.branch_reports().is_empty());
    assert_eq!(agent.runtime.pending_branches().len(), 1);

    agent.api.branches_down(false);
    agent.cycle().await.expect("cycle");
    agent.cycle().await.expect("cycle");
    assert_eq!(
        agent.api.branch_reports(),
        vec![(key, branch_report("building"))]
    );
    assert!(agent.runtime.pending_branches().is_empty());
}
