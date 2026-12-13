use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixListener;

use super::*;

type Log = Arc<Mutex<Vec<String>>>;

fn said(log: &Log, line: impl Into<String>) {
    log.lock().expect("log").push(line.into());
}

/// A guest that freezes when asked, or answers `failed` when `refuse` is set.
fn guest(socket: &Path, log: Log, refuse: bool) {
    let listener = UnixListener::bind(socket).expect("bind");
    tokio::spawn(async move {
        let (stream, _) = listener.accept().await.expect("accept");
        let (read, mut write) = stream.into_split();
        let mut lines = BufReader::new(read).lines();
        while let Ok(Some(line)) = lines.next_line().await {
            let asked: Value = serde_json::from_str(&line).expect("json");
            let (verb, id) = asked
                .as_object()
                .and_then(|o| o.iter().next())
                .expect("verb");
            said(&log, format!("guest {verb}"));
            let answer = match (verb.as_str(), refuse) {
                (_, true) => json!({ "failed": id }),
                ("freeze", _) => json!({ "frozen": id }),
                _ => json!({ "thawed": id }),
            };
            write
                .write_all(format!("{answer}\n").as_bytes())
                .await
                .expect("answer");
        }
    });
}

/// A QMP monitor that takes one command per connection, as `qemu::execute` sends them, and
/// writes the copy into the target file when the backup starts.
fn monitor(socket: &Path, log: Log, target: PathBuf) {
    let listener = UnixListener::bind(socket).expect("bind");
    tokio::spawn(async move {
        loop {
            let (stream, _) = listener.accept().await.expect("accept");
            let (read, mut write) = stream.into_split();
            let mut lines = BufReader::new(read).lines();
            write.write_all(b"{\"QMP\": {}}\n").await.expect("greeting");
            while let Ok(Some(line)) = lines.next_line().await {
                let asked: Value = serde_json::from_str(&line).expect("json");
                let command = asked["execute"].as_str().expect("execute").to_owned();
                let answer = match command.as_str() {
                    "qmp_capabilities" => json!({ "return": {} }),
                    "query-jobs" => json!({ "return": [
                        { "id": "checkpoint-2", "status": "concluded" }
                    ] }),
                    "blockdev-backup" => {
                        std::fs::write(&target, b"copied").expect("copy");
                        said(&log, "qmp blockdev-backup");
                        json!({ "return": {} })
                    }
                    "blockdev-add" | "job-dismiss" | "blockdev-del" => {
                        said(&log, format!("qmp {command}"));
                        json!({ "return": {} })
                    }
                    _ => json!({ "error": { "class": "GenericError", "desc": "no such job" } }),
                };
                let mut reply = answer.to_string();
                reply.push('\n');
                // QMP interleaves events with answers; the client has to pass them by.
                write
                    .write_all(b"{\"event\": \"JOB_STATUS_CHANGE\"}\n")
                    .await
                    .expect("event");
                write.write_all(reply.as_bytes()).await.expect("reply");
            }
        }
    });
}

fn vm(dir: &Path) -> VmPaths {
    let paths = VmPaths::new(dir.to_path_buf());
    std::fs::write(paths.upper(), vec![0u8; 8192]).expect("upper");
    std::fs::create_dir_all(paths.checkpoint(2)).expect("checkpoint");
    paths
}

#[tokio::test]
async fn the_copy_job_starts_while_the_guest_is_frozen_and_the_guest_thaws_after() {
    let dir = tempfile::tempdir().expect("tempdir");
    let paths = vm(dir.path());
    let log = Log::default();
    guest(&paths.control(), Arc::clone(&log), false);
    monitor(&paths.qmp(), Arc::clone(&log), paths.checkpoint_upper(2));

    snapshot(&paths, "run_alpha", 2).await.expect("snapshot");

    let log = log.lock().expect("log").clone();
    let order = |line: &str| log.iter().rposition(|seen| seen == line).expect(line);
    assert!(order("guest freeze") < order("qmp blockdev-backup"));
    assert!(order("qmp blockdev-backup") < order("guest thaw"));
    assert!(order("guest thaw") < order("qmp job-dismiss"), "{log:?}");
    assert_eq!(
        std::fs::read(paths.checkpoint_upper(2)).expect("copy"),
        b"copied"
    );
}

#[tokio::test]
async fn a_guest_that_cannot_freeze_fails_the_checkpoint_before_any_copy() {
    let dir = tempfile::tempdir().expect("tempdir");
    let paths = vm(dir.path());
    let log = Log::default();
    guest(&paths.control(), Arc::clone(&log), true);
    monitor(&paths.qmp(), Arc::clone(&log), paths.checkpoint_upper(2));

    let refused = snapshot(&paths, "run_alpha", 2).await;

    assert!(matches!(refused, Err(AgentError::Checkpoint { reason, .. }) if reason == NOT_FROZEN));
    let log = log.lock().expect("log").clone();
    assert!(
        !log.iter().any(|line| line == "qmp blockdev-backup"),
        "{log:?}"
    );
}

#[tokio::test]
async fn a_guest_without_a_control_port_fails_the_checkpoint() {
    let dir = tempfile::tempdir().expect("tempdir");
    let paths = vm(dir.path());

    let refused = snapshot(&paths, "run_alpha", 2).await;

    assert!(matches!(refused, Err(AgentError::Checkpoint { reason, .. }) if reason == NOT_FROZEN));
}

#[test]
fn blocks_of_zeros_go_back_to_the_host_and_the_content_stays() {
    let dir = tempfile::tempdir().expect("tempdir");
    let path = dir.path().join("copy.img");
    let mut body = vec![0u8; 4 << 20];
    body[5000] = 7;
    body[(3 << 20) + 1] = 9;
    std::fs::write(&path, &body).expect("write");
    let before = std::fs::metadata(&path).expect("meta").blocks();

    dig_holes(&path).expect("dig");

    let after = std::fs::metadata(&path).expect("meta");
    assert_eq!(std::fs::read(&path).expect("read"), body);
    assert_eq!(after.len(), body.len() as u64);
    assert!(
        after.blocks() < before / 4,
        "{} of {before} blocks left",
        after.blocks()
    );
}

/// A QMP monitor that runs one backup of `upper` at a time, as QEMU does, each for a while.
fn busy_monitor(socket: &Path, log: Log) {
    let listener = UnixListener::bind(socket).expect("bind");
    let running: Arc<Mutex<Option<(String, std::time::Instant)>>> = Arc::default();
    tokio::spawn(async move {
        loop {
            let (stream, _) = listener.accept().await.expect("accept");
            let (log, running) = (Arc::clone(&log), Arc::clone(&running));
            tokio::spawn(async move {
                let (read, mut write) = stream.into_split();
                let mut lines = BufReader::new(read).lines();
                write.write_all(b"{\"QMP\": {}}\n").await.expect("greeting");
                while let Ok(Some(line)) = lines.next_line().await {
                    let asked: Value = serde_json::from_str(&line).expect("json");
                    let command = asked["execute"].as_str().expect("execute");
                    let answer = {
                        let mut job = running.lock().expect("running");
                        match command {
                            "blockdev-backup" if job.is_some() => json!({ "error": {
                            "class": "GenericError",
                            "desc": "Node 'upper' is busy: block device is in use by block job: backup"
                        } }),
                            "blockdev-backup" => {
                                let id = asked["arguments"]["job-id"].as_str().expect("id");
                                said(&log, format!("backup {id}"));
                                *job = Some((id.to_owned(), std::time::Instant::now()));
                                json!({ "return": {} })
                            }
                            "query-jobs" => match job.as_ref() {
                                Some((id, at)) => {
                                    let done = at.elapsed() > Duration::from_millis(300);
                                    let status = if done { "concluded" } else { "running" };
                                    json!({ "return": [{ "id": id, "status": status }] })
                                }
                                None => json!({ "return": [] }),
                            },
                            "job-dismiss" => {
                                if job.as_ref().map(|(id, _)| id.as_str())
                                    == asked["arguments"]["id"].as_str()
                                {
                                    said(&log, "dismissed");
                                    *job = None;
                                }
                                json!({ "return": {} })
                            }
                            _ => json!({ "return": {} }),
                        }
                    };
                    let mut reply = answer.to_string();
                    reply.push('\n');
                    write.write_all(reply.as_bytes()).await.expect("reply");
                }
            });
        }
    });
}

#[tokio::test]
async fn a_checkpoint_and_a_sandbox_copy_of_one_vm_take_turns() {
    let dir = tempfile::tempdir().expect("tempdir");
    let paths = vm(dir.path());
    let log = Log::default();
    guest(&paths.control(), Arc::clone(&log), false);
    busy_monitor(&paths.qmp(), Arc::clone(&log));

    let (checkpoint, sandbox) = tokio::join!(
        snapshot(&paths, "run_alpha", 2),
        copy_upper(&paths, "sbx_alpha", dir.path().join("sandbox-upper")),
    );

    checkpoint.expect("checkpoint");
    sandbox.expect("sandbox copy");
    let log = log.lock().expect("log").clone();
    let backups: Vec<_> = log
        .iter()
        .filter(|line| line.starts_with("backup"))
        .collect();
    assert_eq!(backups.len(), 2, "{log:?}");
    let second = log
        .iter()
        .position(|line| line == backups[1])
        .expect("second");
    assert!(
        log[..second].iter().any(|line| line == "dismissed"),
        "{log:?}"
    );
}
