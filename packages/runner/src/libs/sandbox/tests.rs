use std::collections::HashSet;
use std::fs::{self, File};
use std::net::{IpAddr, Ipv4Addr};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tempfile::TempDir;
use tokio::io::{duplex, AsyncReadExt, AsyncWriteExt, DuplexStream};
use tokio::net::TcpListener;

use super::branch::{self, BranchState, Branches};
use super::client::{self, Client};
use super::egress::{serve, Bounds};
use super::vm::{self, Changes, Workspace};
use super::*;
use crate::libs::network::NetworkGate;
use crate::libs::testing::ScriptedAgent;

const KEY: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

fn snapshot_json(recipe: Option<&str>) -> Value {
    json!({
        "profile_id": format!("sbxprof_{}", "0".repeat(32)),
        "name": "alpha",
        "digest": "3".repeat(64),
        "image": {
            "id": "img_alpha",
            "digest": "1".repeat(64),
            "url": "http://192.0.2.1/alpha.qcow2",
            "console": "hvc0",
        },
        "recipe": recipe.map(|script| json!({"digest": "2".repeat(64), "script": script})),
        "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8},
        "network": {"build": null, "run": null},
        "limits": {"job_timeout_seconds": 600, "max_jobs": 4, "output_bytes": 65536},
        "branch_key": KEY,
    })
}

fn snapshot(recipe: Option<&str>) -> Snapshot {
    Snapshot::parse(&snapshot_json(recipe)).expect("snapshot")
}

fn false_host() -> Host {
    Host {
        qemu: "/bin/false".into(),
        qemu_img: "/bin/false".into(),
        virtiofsd: "/bin/false".into(),
    }
}

fn branches(dir: &TempDir) -> Branches {
    Branches::new(dir.path().join(BRANCH_DIR), false_host()).expect("branches")
}

fn write_branch(dir: &TempDir, key: &str, status: &str, disk_gib: u32) -> PathBuf {
    let branch = dir.path().join(BRANCH_DIR).join(key);
    fs::create_dir_all(&branch).expect("mkdir");
    let meta = json!({
        "disk_gib": disk_gib,
        "report": {
            "profile_id": null, "profile_name": "alpha", "image_id": "img_alpha",
            "image_digest": "1".repeat(64), "recipe_digest": "2".repeat(64), "status": status,
            "size_bytes": 1, "exit_code": null, "log_tail": "recipe output", "built_at": 1,
            "used_at": null,
        },
    });
    fs::write(branch.join("branch.json"), meta.to_string()).expect("meta");
    fs::write(branch.join("branch.qcow2"), b"qcow2").expect("image");
    branch
}

#[test]
fn a_branch_builds_under_a_short_name_beside_it() {
    let dir = Path::new("/var/lib/naos/vms/branches").join(KEY);
    let work = branch::work_dir(&dir);
    assert_eq!(
        work,
        Path::new("/var/lib/naos/vms/branches/build-aaaaaaaaaaaaaaaa")
    );
    assert!(work.join("console.sock").as_os_str().len() < 108);
}

#[test]
fn a_snapshot_parses_and_names_what_sandboxd_reads() {
    let snapshot = snapshot(Some("true"));
    assert_eq!(snapshot.image.console, crate::libs::api::Console::Hvc0);
    let session = Value::Object(snapshot.session(4242));
    assert_eq!(
        session,
        json!({
            "role": "sandbox", "egress_port": 4242, "max_jobs": 4, "job_timeout": 600,
            "output_bytes": 65536,
        })
    );
}

#[test]
fn a_snapshot_with_an_unsafe_branch_key_is_refused() {
    let mut document = snapshot_json(None);
    document["branch_key"] = json!("../images");
    assert!(Snapshot::parse(&document).is_err());
    assert!(Snapshot::parse(&json!({"name": "alpha"})).is_err());
}

#[test]
fn sandbox_ids_and_keys_are_checked() {
    let id = new_id().expect("id");
    assert!(is_sandbox_id(&id));
    assert!(
        format!("{id}-file").len() <= 31,
        "a QEMU node name holds 31 bytes"
    );
    assert!(!is_sandbox_id("vm_00000000000000000000000000000000"));
    assert!(!is_sandbox_id("sbx_../.."));
    assert!(is_key(KEY));
    assert!(!is_key("branch"));
}

#[test]
fn a_ready_branch_is_found_and_one_built_otherwise_is_refused() {
    let dir = tempfile::tempdir().expect("tempdir");
    let branches = branches(&dir);
    assert_eq!(
        branches.state(&snapshot(Some("true"))).expect("state"),
        None
    );

    let path = write_branch(&dir, KEY, "ready", 8);
    assert_eq!(
        branches.state(&snapshot(Some("true"))).expect("state"),
        Some(BranchState::Ready(path.join("branch.qcow2")))
    );
    assert!(branches.state(&snapshot(None)).is_err());
    assert!(branches.path("../images").is_err());
}

#[test]
fn a_failed_branch_answers_with_its_log() {
    let dir = tempfile::tempdir().expect("tempdir");
    let branches = branches(&dir);
    write_branch(&dir, KEY, "failed", 8);

    assert_eq!(
        branches.state(&snapshot(Some("true"))).expect("state"),
        Some(BranchState::Failed("recipe output".into()))
    );
    assert!(branches.hold(KEY).is_err());
}

#[tokio::test]
async fn a_held_branch_outlives_its_listing() {
    let dir = tempfile::tempdir().expect("tempdir");
    let branches = branches(&dir);
    let kept = write_branch(&dir, KEY, "ready", 8);
    let other = write_branch(&dir, &"b".repeat(64), "ready", 8);
    fs::create_dir(dir.path().join(BRANCH_DIR).join("stray")).expect("mkdir");

    let held = branches.hold(KEY).expect("hold");
    let reports = branches.reports();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0].0, KEY);
    assert!(reports[0].1.used_at.is_some());

    branches.keep_only(&HashSet::new()).await.expect("keep");
    assert!(kept.exists());
    assert!(!other.exists());
    assert!(dir.path().join(BRANCH_DIR).join("stray").exists());

    drop(held);
    branches.keep_only(&HashSet::new()).await.expect("keep");
    assert!(!kept.exists());
}

#[test]
fn a_report_handed_back_never_hides_a_newer_one() {
    let dir = tempfile::tempdir().expect("tempdir");
    let branches = branches(&dir);
    write_branch(&dir, KEY, "ready", 8);
    let _held = branches.hold(KEY).expect("hold");
    let (key, report) = branches.reports().remove(0);

    let mut older = report.clone();
    older.used_at = None;
    branches.unreported(key.clone(), older.clone());
    assert_eq!(branches.reports(), vec![(key.clone(), older)]);

    let _again = branches.hold(KEY).expect("hold");
    branches.unreported(key, report);
    assert!(branches.reports()[0].1.used_at.is_some());
}

#[tokio::test]
async fn a_build_that_cannot_start_fails_with_the_reason() {
    let dir = tempfile::tempdir().expect("tempdir");
    let branches = branches(&dir);
    let base = File::open("/proc/self/exe").expect("base");
    let snapshot = snapshot(Some("true"));

    let state = branches
        .prepare("run_alpha", &snapshot, base)
        .expect("prepare");
    assert_eq!(state, BranchState::Building);
    let reports = branches.reports();
    assert_eq!(reports[0].1.status, "building");
    assert_eq!(reports[0].1.recipe_digest, Some("2".repeat(64)));

    let deadline = Instant::now() + Duration::from_secs(10);
    let log = loop {
        match branches.state(&snapshot).expect("state") {
            Some(BranchState::Failed(log)) => break log,
            _ => assert!(Instant::now() < deadline, "the build never ended"),
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    };
    assert!(!log.is_empty());
    let reports = branches.reports();
    assert_eq!(reports[0].1.status, "failed");
    assert_eq!(reports[0].1.log_tail.as_deref(), Some(log.as_str()));
    let again = File::open("/proc/self/exe").expect("base");
    assert_eq!(
        branches
            .prepare("run_alpha", &snapshot, again)
            .expect("prepare"),
        BranchState::Failed(log)
    );
}

fn task(state: &str) -> Value {
    json!({
        "id": "task_alpha",
        "status": {"state": state},
        "artifacts": [{"artifactId": "output", "parts": [{"text": "built\n"}]}],
        "metadata": {"skill": "exec", "exitCode": 0},
    })
}

fn rpc(result: Value) -> Value {
    json!({"jsonrpc": "2.0", "id": 1, "result": result})
}

#[tokio::test]
async fn the_client_hands_a_task_over_and_waits_for_its_end() {
    let agent = ScriptedAgent::default();
    agent.answer(200, rpc(json!({"task": task("TASK_STATE_WORKING")})));
    agent.answer(200, rpc(task("TASK_STATE_COMPLETED")));
    let client = Client::new(agent.clone());

    let started = client
        .send(json!({"skill": "exec", "argv": ["true"]}))
        .await
        .expect("send");
    let done = client
        .finish(started, Duration::from_secs(10))
        .await
        .expect("finish");

    assert_eq!(client::state(&done), client::COMPLETED);
    assert_eq!(client::output(&done), "built\n");
    assert_eq!(client::exit_code(&done), Some(0));
    let requests = agent.requests();
    assert!(requests[0].starts_with("POST / HTTP/1.1\r\n"));
    assert!(requests[0].contains("A2A-Version: 1.0\r\n"));
    assert!(requests[0].contains("\"method\":\"SendMessage\""));
    assert!(requests[0].contains("\"returnImmediately\":true"));
    assert!(requests[1].contains("\"method\":\"GetTask\""));
}

#[tokio::test]
async fn the_client_cancels_a_task_past_its_deadline() {
    let agent = ScriptedAgent::default();
    agent.answer(200, rpc(task("TASK_STATE_CANCELED")));
    let client = Client::new(agent.clone());

    let done = client
        .finish(task("TASK_STATE_WORKING"), Duration::ZERO)
        .await
        .expect("finish");

    assert_eq!(client::state(&done), "TASK_STATE_CANCELED");
    assert!(agent.requests()[0].contains("\"method\":\"CancelTask\""));
}

#[tokio::test]
async fn the_client_reads_the_card_and_reports_refusals() {
    let agent = ScriptedAgent::default();
    agent.answer(200, json!({"name": "naos-sandbox"}));
    let refusal = json!({"code": -32001, "message": "no task"});
    agent.answer(200, json!({"jsonrpc": "2.0", "id": 1, "error": refusal}));
    agent.answer(413, json!({"error": "too large"}));
    let client = Client::new(agent.clone());

    let card = client
        .ready(Duration::from_secs(5), || true)
        .await
        .expect("card");
    assert_eq!(card["name"], "naos-sandbox");
    let card_request = format!("GET {} HTTP/1.1", client::CARD_PATH);
    assert!(agent.requests()[0].starts_with(&card_request));

    let refused = client.get("task_alpha").await.expect_err("refused");
    assert!(refused.to_string().contains("-32001"), "{refused}");
    let large = client.cancel("task_alpha").await.expect_err("413");
    assert!(large.to_string().contains("413"), "{large}");
}

#[tokio::test]
async fn the_client_gives_up_on_an_agent_that_is_gone() {
    let client = Client::new(ScriptedAgent::default());
    let started = Instant::now();
    assert!(client
        .ready(Duration::from_secs(30), || false)
        .await
        .is_err());
    assert!(started.elapsed() < Duration::from_secs(5));
}

fn gate() -> Arc<NetworkGate> {
    let document = json!({"allow": [{"host": "alpha.example.com"}]});
    let loopback = vec![IpAddr::V4(Ipv4Addr::LOCALHOST)];
    Arc::new(NetworkGate::local(&document, loopback).expect("gate"))
}

fn bounds(port: u16) -> Bounds {
    Bounds {
        https_port: port,
        http_port: port,
        idle: Duration::from_secs(5),
        max_bytes: 1 << 20,
    }
}

/// Starts a proxied connection and returns the guest's end of it.
fn proxied(
    bounds: Bounds,
) -> (
    DuplexStream,
    tokio::task::JoinHandle<Result<(), AgentError>>,
) {
    let (near, far) = duplex(1 << 16);
    let gate = gate();
    let served = tokio::spawn(async move { serve(&gate, far, bounds).await });
    (near, served)
}

async fn read_all(stream: &mut DuplexStream) -> String {
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).await.expect("read");
    String::from_utf8_lossy(&raw).into_owned()
}

async fn echo_server() -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let port = listener.local_addr().expect("addr").port();
    tokio::spawn(async move {
        while let Ok((mut stream, _)) = listener.accept().await {
            tokio::spawn(async move {
                let (mut read, mut write) = stream.split();
                let _ = tokio::io::copy(&mut read, &mut write).await;
            });
        }
    });
    port
}

#[tokio::test]
async fn connect_tunnels_to_an_allowed_host() {
    let port = echo_server().await;
    let (mut guest, served) = proxied(bounds(port));

    let request = format!("CONNECT alpha.example.com:{port} HTTP/1.1\r\nHost: x\r\n\r\nping");
    guest.write_all(request.as_bytes()).await.expect("write");
    guest.shutdown().await.expect("shutdown");

    assert_eq!(
        read_all(&mut guest).await,
        "HTTP/1.1 200 Connection established\r\n\r\nping"
    );
    served.await.expect("join").expect("served");
}

#[tokio::test]
async fn a_plain_request_goes_in_origin_form_to_the_named_host_alone() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let port = listener.local_addr().expect("addr").port();
    let upstream = tokio::spawn(async move {
        let (mut stream, _) = listener.accept().await.expect("accept");
        let mut raw = Vec::new();
        stream.read_to_end(&mut raw).await.expect("read");
        let head = String::from_utf8_lossy(&raw).into_owned();
        let reply = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{head}",
            head.len()
        );
        stream.write_all(reply.as_bytes()).await.expect("write");
        head
    });
    let (mut guest, served) = proxied(bounds(port));

    let request = format!(
        "GET http://alpha.example.com:{port}/a?b=1 HTTP/1.1\r\nHost: beta.example.com\r\n\
         Proxy-Authorization: Basic eA==\r\nProxy-Connection: keep-alive\r\nAccept: */*\r\n\r\n"
    );
    guest.write_all(request.as_bytes()).await.expect("write");
    guest.shutdown().await.expect("shutdown");

    let answer = read_all(&mut guest).await;
    let head = upstream.await.expect("upstream");
    assert!(answer.starts_with("HTTP/1.1 200 OK"), "{answer}");
    assert_eq!(
        head,
        format!(
            "GET /a?b=1 HTTP/1.1\r\nHost: alpha.example.com:{port}\r\nAccept: */*\r\n\
             Connection: close\r\n\r\n"
        )
    );
    served.await.expect("join").expect("served");
}

#[tokio::test]
async fn the_proxy_refuses_what_the_policy_or_its_ports_do_not_allow() {
    let port = echo_server().await;
    let cases = [
        (
            format!("CONNECT beta.example.com:{port} HTTP/1.1\r\n\r\n"),
            "403",
        ),
        (
            "CONNECT alpha.example.com:22 HTTP/1.1\r\n\r\n".to_owned(),
            "400",
        ),
        (
            format!("GET https://alpha.example.com:{port}/ HTTP/1.1\r\n\r\n"),
            "400",
        ),
        (
            "GET http://alpha.example.com:22/ HTTP/1.1\r\n\r\n".to_owned(),
            "400",
        ),
        (
            format!("GET http://u:p@alpha.example.com:{port}/ HTTP/1.1\r\n\r\n"),
            "400",
        ),
        (
            "GET / HTTP/1.1\r\nHost: alpha.example.com\r\n\r\n".to_owned(),
            "400",
        ),
        (format!("CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n"), "403"),
    ];
    for (request, status) in cases {
        let (mut guest, served) = proxied(bounds(port));
        guest.write_all(request.as_bytes()).await.expect("write");
        let answer = read_all(&mut guest).await;
        let expected = format!("HTTP/1.1 {status} ");
        assert!(answer.starts_with(&expected), "{request:?}: {answer}");
        served.await.expect("join").expect("served");
    }
}

#[tokio::test]
async fn a_quiet_or_oversized_connection_is_cut() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let port = listener.local_addr().expect("addr").port();
    tokio::spawn(async move {
        let mut held = Vec::new();
        while let Ok((stream, _)) = listener.accept().await {
            held.push(stream);
        }
    });
    let connect = format!("CONNECT alpha.example.com:{port} HTTP/1.1\r\n\r\n");

    let quiet = Bounds {
        idle: Duration::from_millis(200),
        ..bounds(port)
    };
    let (mut guest, served) = proxied(quiet);
    guest.write_all(connect.as_bytes()).await.expect("write");
    let err = served.await.expect("join").expect_err("idle");
    assert!(err.to_string().contains("quiet"), "{err}");
    drop(guest);

    let small = Bounds {
        max_bytes: 8,
        ..bounds(port)
    };
    let (mut guest, served) = proxied(small);
    guest.write_all(connect.as_bytes()).await.expect("write");
    guest.write_all(&[0u8; 16]).await.expect("write");
    let err = served.await.expect("join").expect_err("cap");
    assert!(err.to_string().contains("byte cap"), "{err}");
}

// A one-file image from the sandbox's own static busybox, so compose needs no registry.
const COMPOSE: &str = r#"set -e
root="$(mktemp -d)"
mkdir "$root/bin"
cp /bin/busybox.static "$root/bin/sh"
tar -C "$root" -c . | docker import - naos-test-mini >/dev/null
mkdir -p /srv/compose
printf 'services:\n  hello:\n    image: naos-test-mini\n    command: ["/bin/sh", "-c", "echo compose-$$((6 * 7))"]\n' >/srv/compose/compose.yaml
docker compose -f /srv/compose/compose.yaml up --no-color 2>&1 | grep -o 'compose-[0-9][0-9]*' | head -n 1
"#;

/// An upper disk as the agent leaves it: ext4 with its changes under `data/`.
fn agent_changes(dir: &Path) -> PathBuf {
    let source = dir.join("changes");
    fs::create_dir_all(source.join("data")).expect("mkdir");
    fs::create_dir_all(source.join("work")).expect("mkdir");
    fs::write(source.join("data/agent.txt"), "agent\n").expect("write");
    let disk = dir.join("upper.img");
    File::create(&disk)
        .expect("create")
        .set_len(1 << 30)
        .expect("size");
    let made = Command::new("mkfs.ext4")
        .args(["-q", "-d"])
        .arg(&source)
        .arg(&disk)
        .status()
        .expect("mkfs.ext4");
    assert!(made.success());
    disk
}

async fn exec(agent: &Client<client::Vsock>, argv: &[&str]) -> (String, String) {
    let task = agent
        .send(json!({"skill": "exec", "argv": argv, "timeout_seconds": 120}))
        .await
        .expect("send");
    let task = agent
        .finish(task, Duration::from_secs(180))
        .await
        .expect("finish");
    (client::state(&task).to_owned(), client::output(&task))
}

#[tokio::test]
#[ignore = "boots the sandbox image: NAOS_TEST_SANDBOX=<qcow2> cargo test -p naos-runner -- --ignored real_sandbox"]
async fn real_sandbox_builds_its_branch_and_runs_over_the_workspace() {
    let image = std::env::var("NAOS_TEST_SANDBOX").expect("NAOS_TEST_SANDBOX names the image");
    let dir = tempfile::tempdir().expect("tempdir");
    let host = Host {
        qemu: crate::libs::config::DEFAULT_QEMU_BINARY.into(),
        qemu_img: crate::libs::config::DEFAULT_QEMU_IMG.into(),
        virtiofsd: crate::libs::config::DEFAULT_VIRTIOFSD_BINARY.into(),
    };
    let branches = Branches::new(dir.path().join(BRANCH_DIR), host.clone()).expect("branches");
    let snapshot = snapshot(Some("set -e\necho branch-built > /etc/naos-branch\n"));

    let base = File::open(&image).expect("image");
    let state = branches
        .prepare("run_alpha", &snapshot, base)
        .expect("prepare");
    assert_eq!(state, BranchState::Building);
    let deadline = Instant::now() + Duration::from_secs(900);
    let path = loop {
        match branches.state(&snapshot).expect("state") {
            Some(BranchState::Ready(path)) => break path,
            Some(BranchState::Failed(log)) => panic!("the branch failed:\n{log}"),
            _ => assert!(Instant::now() < deadline, "the branch never finished"),
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    };
    let built = branches.reports().remove(0).1;
    assert_eq!(built.status, "ready");
    assert!(built.size_bytes.is_some_and(|size| size > 0));
    assert!(!branch::work_dir(&dir.path().join(BRANCH_DIR).join(KEY)).exists());

    let workspace = dir.path().join("alpha");
    fs::create_dir(&workspace).expect("mkdir");
    fs::write(workspace.join("host.txt"), "host\n").expect("write");
    let held = branches.hold(KEY).expect("hold");
    let sandbox = vm::start(
        &host,
        &dir.path().join(SANDBOX_DIR),
        "run_alpha",
        &snapshot,
        (held, path),
        Some(Workspace {
            host: workspace.clone(),
            guest: "/naos/work".into(),
            changes: Some(Changes::Disk(agent_changes(dir.path()))),
        }),
    )
    .await
    .expect("start");
    let id = sandbox.id.clone();
    let agent = sandbox.client();
    let card = agent
        .ready(Duration::from_secs(300), || find_pid(&id).is_some())
        .await
        .expect("card");
    assert!(card["skills"]
        .as_array()
        .is_some_and(|skills| !skills.is_empty()));

    let ok = || client::COMPLETED.to_owned();
    let read = |path: &'static str| ["cat", path];
    assert_eq!(
        exec(&agent, &read("/etc/naos-branch")).await,
        (ok(), "branch-built\n".into())
    );
    assert_eq!(
        exec(&agent, &read("/naos/work/host.txt")).await,
        (ok(), "host\n".into())
    );
    assert_eq!(
        exec(&agent, &read("/naos/work/agent.txt")).await,
        (ok(), "agent\n".into())
    );
    let wrote = exec(&agent, &["sh", "-c", "echo sandbox > /naos/work/host.txt"]).await;
    assert_eq!(wrote.0, ok());
    let kept = fs::read_to_string(workspace.join("host.txt")).expect("read");
    assert_eq!(kept, "host\n");
    let curl = [
        "curl",
        "-sS",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "http://alpha.example.com/",
    ];
    assert_eq!(exec(&agent, &curl).await, (ok(), "403".into()));
    let compose = exec(&agent, &["sh", "-c", COMPOSE]).await;
    assert_eq!(compose, (ok(), "compose-42\n".into()), "{}", compose.1);

    sandbox.stop().await.expect("stop");
    assert!(find_pid(&id).is_none());
    assert!(!dir.path().join(SANDBOX_DIR).join(&id).exists());
    branches.keep_only(&HashSet::new()).await.expect("keep");
    assert!(!dir.path().join(BRANCH_DIR).join(KEY).exists());
}

#[tokio::test]
#[ignore = "boots the sandbox image NAOS_TEST_SANDBOX names, on /dev/kvm and /dev/vhost-vsock"]
async fn real_sandbox_host_fetches_its_image_and_runs_a_task() {
    use super::host::{SandboxHost, SandboxState, Wanted};
    use crate::libs::image::ImageCache;
    use crate::libs::testing::FakeSource;
    use sha2::{Digest, Sha256};

    let image = std::env::var("NAOS_TEST_SANDBOX").expect("NAOS_TEST_SANDBOX names the image");
    let bytes = fs::read(&image).expect("image");
    let digest = format!("sha256:{}", crate::libs::ids::hex(&Sha256::digest(&bytes)));
    let temp = tempfile::tempdir().expect("tempdir");
    // A runner directory deeper than a smoke run's, where a long socket path would overflow.
    let root = temp.path().join("runs-of-a-runner-under-a-long-path");
    fs::create_dir_all(root.join("images")).expect("mkdir");
    let host = Host {
        qemu: crate::libs::config::DEFAULT_QEMU_BINARY.into(),
        qemu_img: crate::libs::config::DEFAULT_QEMU_IMG.into(),
        virtiofsd: crate::libs::config::DEFAULT_VIRTIOFSD_BINARY.into(),
    };
    let cache = ImageCache::new(root.join("images"), 1 << 34);
    let sandboxes = SandboxHost::new(host, root.clone(), cache, Arc::new(FakeSource::new(bytes)))
        .expect("host");
    let mut document = snapshot_json(Some("set -e\necho branch-built > /etc/naos-branch\n"));
    document["image"]["digest"] = json!(digest);
    let wanted = Wanted {
        run_id: "run_alpha".into(),
        snapshot: Snapshot::parse(&document).expect("snapshot"),
        share: None,
    };

    let deadline = Instant::now() + Duration::from_secs(900);
    let agent = loop {
        match sandboxes.state(&wanted).await.expect("state") {
            SandboxState::Ready(agent) => break agent,
            SandboxState::Failed(log) => panic!("the sandbox failed:\n{log}"),
            _ => assert!(Instant::now() < deadline, "the sandbox never started"),
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    };
    agent
        .ready(Duration::from_secs(300), || true)
        .await
        .expect("card");
    let task = agent
        .send(json!({"skill": "exec", "argv": ["cat", "/etc/naos-branch"]}))
        .await
        .expect("send");
    let done = agent
        .finish(task, Duration::from_secs(60))
        .await
        .expect("finish");
    assert_eq!(client::output(&done), "branch-built\n");

    sandboxes.stop("run_alpha").await.expect("stop");
    assert!(fs::read_dir(root.join(SANDBOX_DIR))
        .expect("sandboxes")
        .next()
        .is_none());
}
