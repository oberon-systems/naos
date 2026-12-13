use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::ErrorKind;
use std::os::unix::fs::{FileExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock, Mutex};
use std::time::{Duration, Instant};

use nix::fcntl::{fallocate, FallocateFlags};
use serde_json::{json, Value};

use crate::libs::audit;
use crate::libs::console::control;
use crate::libs::error::AgentError;
use crate::libs::qemu::{self, VmPaths};

pub const NOT_FROZEN: &str = "guest not frozen";
pub const SNAPSHOT_FAILED: &str = "snapshot failed";
pub const COLLECTION_FAILED: &str = "collection failed";
pub const MERGE_FAILED: &str = "merge failed";

// The guest thaws by itself after this long, so the copy job has to be started well before.
const JOB_TIMEOUT: Duration = Duration::from_secs(3600);
const JOB_POLL: Duration = Duration::from_millis(100);
const HOLE: usize = 4096;
const CHUNK: usize = 1 << 20;

pub fn failed(reason: &'static str, err: impl std::fmt::Display) -> AgentError {
    AgentError::Checkpoint {
        reason,
        detail: err.to_string(),
    }
}

/// The names one checkpoint's copy job uses inside QEMU.
struct Job {
    id: String,
    file: String,
    node: String,
}

// QEMU refuses a block node name longer than this.
const MAX_NODE_NAME: usize = 31;

type Copying = Arc<tokio::sync::Mutex<()>>;

// QEMU refuses a second backup of `upper` while one runs, so a checkpoint and a sandbox's copy
// of the same VM take turns.
static COPYING: LazyLock<Mutex<HashMap<PathBuf, Copying>>> = LazyLock::new(Mutex::default);

fn copying(qmp: &Path) -> Copying {
    let mut held = COPYING
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    held.retain(|path, _| path.exists());
    Arc::clone(held.entry(qmp.to_path_buf()).or_default())
}

impl Job {
    fn named(name: &str) -> Self {
        debug_assert!(
            name.len() + "-file".len() <= MAX_NODE_NAME,
            "{name} is too long"
        );
        Self {
            id: name.to_owned(),
            file: format!("{name}-file"),
            node: name.to_owned(),
        }
    }

    /// Whatever a runner that stopped halfway left in QEMU; each step may find nothing to do.
    async fn clear(&self, qmp: &Path) {
        let _ = qemu::execute(qmp, "job-cancel", json!({ "id": self.id, "force": true })).await;
        let _ = wait_job(qmp, &self.id).await;
        let _ = qemu::execute(qmp, "job-dismiss", json!({ "id": self.id })).await;
        for node in [&self.node, &self.file] {
            let _ = qemu::execute(qmp, "blockdev-del", json!({ "node-name": node })).await;
        }
    }
}

/// Copies the upper disk of a running VM as it stood at one instant into `checkpoints/<seq>/`.
///
/// The guest freezes the disk only until the copy job is started: QEMU copies a block before the
/// guest overwrites it, so the copy keeps that instant while the guest goes on writing.
pub async fn snapshot(paths: &VmPaths, run_id: &str, seq: u64) -> Result<(), AgentError> {
    let job = Job::named(&format!("checkpoint-{seq}"));
    copy(paths, job, paths.checkpoint_upper(seq), |held| {
        audit::checkpoint_frozen(run_id, seq, held);
    })
    .await
}

/// The same copy as a checkpoint takes, into `target`: what a sandbox sees of the agent's changes.
pub async fn copy_upper(paths: &VmPaths, name: &str, target: PathBuf) -> Result<(), AgentError> {
    copy(paths, Job::named(name), target, |_| {}).await
}

async fn copy(
    paths: &VmPaths,
    job: Job,
    target: PathBuf,
    frozen_for: impl FnOnce(u128),
) -> Result<(), AgentError> {
    let size = fs::metadata(paths.upper())?.len();
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&target)?
        .set_len(size)?;
    let qmp = paths.qmp();
    let _turn = copying(&qmp).lock_owned().await;
    job.clear(&qmp).await;
    let frozen = control::freeze(&paths.control(), &job.id)
        .await
        .map_err(|err| failed(NOT_FROZEN, err))?;
    let held = Instant::now();
    let started = start_job(&qmp, &job, &target).await;
    let thawed = frozen.thaw().await;
    frozen_for(held.elapsed().as_millis());
    let copied = match (started, thawed) {
        (Ok(()), Ok(())) => wait_job(&qmp, &job.id).await,
        (Err(err), _) | (_, Err(err)) => Err(err),
    };
    job.clear(&qmp).await;
    copied.map_err(|err| failed(SNAPSHOT_FAILED, err))?;
    tokio::task::spawn_blocking(move || dig_holes(&target))
        .await
        .map_err(|err| failed(SNAPSHOT_FAILED, err))?
        .map_err(|err| failed(SNAPSHOT_FAILED, err))
}

async fn start_job(qmp: &Path, job: &Job, target: &Path) -> Result<(), AgentError> {
    qemu::execute(
        qmp,
        "blockdev-add",
        json!({ "driver": "file", "node-name": job.file, "filename": target.to_string_lossy() }),
    )
    .await?;
    qemu::execute(
        qmp,
        "blockdev-add",
        json!({ "driver": "raw", "node-name": job.node, "file": job.file }),
    )
    .await?;
    qemu::execute(
        qmp,
        "blockdev-backup",
        json!({ "job-id": job.id, "device": "upper", "target": job.node, "sync": "top" }),
    )
    .await
    .map(drop)
}

/// Waits until the job ends, and fails with its own error when it ended in one.
async fn wait_job(qmp: &Path, id: &str) -> Result<(), AgentError> {
    let deadline = Instant::now() + JOB_TIMEOUT;
    loop {
        let jobs = qemu::execute(qmp, "query-jobs", Value::Null).await?;
        let Some(job) = jobs
            .as_array()
            .into_iter()
            .flatten()
            .find(|job| job.get("id").and_then(Value::as_str) == Some(id))
        else {
            return Ok(());
        };
        if matches!(
            job.get("status").and_then(Value::as_str),
            Some("concluded" | "null")
        ) {
            return match job.get("error").and_then(Value::as_str) {
                Some(error) => Err(AgentError::Runtime(format!("the copy failed: {error}"))),
                None => Ok(()),
            };
        }
        if Instant::now() >= deadline {
            return Err(AgentError::Runtime(
                "the copy did not finish in time".into(),
            ));
        }
        tokio::time::sleep(JOB_POLL).await;
    }
}

/// Gives the blocks of zeros back to the host: QEMU writes the empty ranges of a copy as data.
pub fn dig_holes(path: &Path) -> Result<(), AgentError> {
    let file = OpenOptions::new().read(true).write(true).open(path)?;
    let mut buffer = vec![0u8; CHUNK];
    let mut offset: u64 = 0;
    loop {
        let read = read_full(&file, offset, &mut buffer)?;
        if read == 0 {
            return Ok(());
        }
        let mut at = 0;
        while at < read {
            let start = at;
            while at < read && buffer[at..(at + HOLE).min(read)].iter().all(|b| *b == 0) {
                at = (at + HOLE).min(read);
            }
            if at > start {
                punch(&file, offset + start as u64, (at - start) as u64)?;
            } else {
                at = (at + HOLE).min(read);
            }
        }
        offset += read as u64;
    }
}

fn read_full(file: &File, offset: u64, buffer: &mut [u8]) -> Result<usize, AgentError> {
    let mut filled = 0;
    while filled < buffer.len() {
        match file.read_at(&mut buffer[filled..], offset + filled as u64) {
            Ok(0) => break,
            Ok(read) => filled += read,
            Err(err) if err.kind() == ErrorKind::Interrupted => {}
            Err(err) => return Err(err.into()),
        }
    }
    Ok(filled)
}

fn punch(file: &File, offset: u64, length: u64) -> Result<(), AgentError> {
    let flags = FallocateFlags::FALLOC_FL_PUNCH_HOLE | FallocateFlags::FALLOC_FL_KEEP_SIZE;
    let to = |value: u64| i64::try_from(value).map_err(|err| AgentError::Runtime(err.to_string()));
    fallocate(file, flags, to(offset)?, to(length)?)
        .map_err(|err| AgentError::Runtime(format!("cannot punch a hole: {err}")))
}

#[cfg(test)]
mod tests;
