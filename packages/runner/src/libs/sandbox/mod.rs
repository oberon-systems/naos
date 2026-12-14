//! Sandboxes: VMs a Run's agent hands work to over A2A, booted from cached branches of a
//! sandbox image, with the egress of each going through the runner's network gate.
pub mod branch;
pub mod client;
pub mod egress;
pub mod host;
pub mod vm;

use std::path::PathBuf;
use std::time::{Duration, Instant};

use nix::errno::Errno;
use nix::sys::signal::{kill, Signal};
use nix::unistd::Pid;
use serde::Deserialize;
use serde_json::Value;

use crate::libs::api::{Console, RuntimeSpec};
use crate::libs::error::AgentError;
use crate::libs::qemu::PROCESS_PREFIX;
use crate::libs::runtime::{own_processes, KILL_TIMEOUT, POLL_INTERVAL};

pub const BRANCH_DIR: &str = "branches";
pub const SANDBOX_DIR: &str = "sandboxes";
const ID_PREFIX: &str = "sbx_";

/// The binaries a sandbox is built and booted with.
#[derive(Debug, Clone)]
pub struct Host {
    pub qemu: PathBuf,
    pub qemu_img: PathBuf,
    pub virtiofsd: PathBuf,
}

/// A sandbox profile as the API resolved it for one Run.
#[derive(Debug, Clone, Deserialize)]
pub struct Snapshot {
    pub profile_id: String,
    pub name: String,
    pub image: SandboxImage,
    pub recipe: Option<Recipe>,
    pub runtime: RuntimeSpec,
    pub network: Networks,
    pub limits: Limits,
    pub branch_key: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct SandboxImage {
    pub id: String,
    pub digest: String,
    pub url: String,
    pub console: Console,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Recipe {
    pub digest: String,
    pub script: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct Networks {
    pub build: Option<Value>,
    pub run: Option<Value>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct Limits {
    pub job_timeout_seconds: u64,
    pub max_jobs: u32,
    pub output_bytes: u64,
}

impl Snapshot {
    pub fn parse(document: &Value) -> Result<Self, AgentError> {
        let snapshot: Self = serde_json::from_value(document.clone())
            .map_err(|err| AgentError::Runtime(format!("invalid sandbox: {err}")))?;
        if !is_key(&snapshot.branch_key) {
            return Err(AgentError::Runtime(
                "invalid sandbox: the branch key is not a digest".into(),
            ));
        }
        Ok(snapshot)
    }

    /// What sandboxd reads from fw_cfg: the proxy it pipes to and the bounds of its jobs.
    fn session(&self, egress_port: u32) -> serde_json::Map<String, Value> {
        let mut session = serde_json::Map::new();
        session.insert("role".into(), "sandbox".into());
        session.insert("egress_port".into(), egress_port.into());
        session.insert("max_jobs".into(), self.limits.max_jobs.into());
        session.insert("job_timeout".into(), self.limits.job_timeout_seconds.into());
        session.insert("output_bytes".into(), self.limits.output_bytes.into());
        session
    }
}

pub fn is_key(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

pub fn is_sandbox_id(value: &str) -> bool {
    value.strip_prefix(ID_PREFIX).is_some_and(|hex| {
        hex.len() == 16 && hex.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    })
}

// Shorter than a Run's VM id: a sandbox sits one directory deeper, under the same socket limit.
fn new_id() -> Result<String, AgentError> {
    Ok(format!("{ID_PREFIX}{}", crate::libs::ids::random_hex(8)?))
}

/// The QEMU of one sandbox, found by its `-name` like the VMs of Runs.
pub const BOOT_TIMEOUT: Duration = Duration::from_secs(300);

pub fn find_pid(id: &str) -> Option<i32> {
    let name = format!("{PROCESS_PREFIX}{id}").into_bytes();
    own_processes()
        .into_iter()
        .find(|(_, args)| {
            args.windows(2)
                .any(|pair| pair[0] == b"-name" && pair[1] == name)
        })
        .map(|(pid, _)| pid)
}

pub async fn wait_gone(id: &str, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while find_pid(id).is_some() {
        if Instant::now() >= deadline {
            return false;
        }
        tokio::time::sleep(POLL_INTERVAL).await;
    }
    true
}

pub async fn terminate(id: &str) -> Result<(), AgentError> {
    let Some(pid) = find_pid(id) else {
        return Ok(());
    };
    match kill(Pid::from_raw(pid), Signal::SIGKILL) {
        Ok(()) | Err(Errno::ESRCH) => {}
        Err(err) => {
            return Err(AgentError::Runtime(format!(
                "cannot kill qemu {pid} of {id}: {err}"
            )))
        }
    }
    if wait_gone(id, KILL_TIMEOUT).await {
        Ok(())
    } else {
        Err(AgentError::Runtime(format!(
            "qemu of {id} survived SIGKILL"
        )))
    }
}

#[cfg(test)]
mod tests;
