//! One running sandbox: an overlay on its branch, the Run's workspace shared read-only with a
//! copy of the agent's changes over it, and its proxy on vsock.
use std::ffi::OsStr;
use std::fs::{self, DirBuilder};
use std::io::ErrorKind;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio::task::AbortHandle;

use super::branch::Held;
use super::client::{Client, Vsock};
use super::egress::{self, Bounds};
use super::{find_pid, is_sandbox_id, new_id, terminate, Host, Snapshot, BOOT_TIMEOUT};
use crate::libs::checkpoint;
use crate::libs::config::prepare_private_dir;
use crate::libs::error::AgentError;
use crate::libs::network::NetworkGate;
use crate::libs::qemu::{self, VmPaths, WorkspaceMode};
use crate::libs::runtime::{
    boot, check_vhost_vsock, random_cid, release_share, run_qemu_img, runtime_error, share_dir,
    write_private, GIB,
};

/// Where the agent's changes the sandbox sees come from.
#[derive(Debug)]
pub enum Changes {
    /// The upper disk of the agent's running VM, copied at this instant.
    Agent(VmPaths),
    /// An upper disk already taken.
    #[cfg(test)]
    Disk(PathBuf),
}

/// The Run's workspace as the sandbox mounts it; without changes it stays read-only.
#[derive(Debug)]
pub struct Workspace {
    pub host: PathBuf,
    pub guest: String,
    pub changes: Option<Changes>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct SandboxMeta {
    pub id: String,
    pub run_id: String,
    pub branch_key: String,
    pub cid: u32,
}

pub struct SandboxVm {
    pub id: String,
    pub name: String,
    pub cid: u32,
    paths: VmPaths,
    proxy: AbortHandle,
    _branch: Held,
}

impl SandboxVm {
    pub fn client(&self) -> Client<Vsock> {
        Client::new(Vsock(self.cid))
    }

    /// Kills the sandbox and drops everything it wrote; nothing of it goes back to the Run.
    pub async fn stop(self) -> Result<(), AgentError> {
        self.proxy.abort();
        remove(&self.id, &self.paths).await
    }
}

/// Boots one sandbox of `run_id` from the branch it holds.
pub async fn start(
    host: &Host,
    root: &Path,
    run_id: &str,
    snapshot: &Snapshot,
    branch: (Held, PathBuf),
    workspace: Option<Workspace>,
) -> Result<SandboxVm, AgentError> {
    check_vhost_vsock()?;
    prepare_private_dir(root)?;
    let id = new_id()?;
    let paths = VmPaths::new(root.join(&id));
    DirBuilder::new().mode(0o700).create(&paths.dir)?;
    let cid = random_cid()?;
    let started = launch(
        host, &id, &paths, run_id, snapshot, &branch.1, cid, workspace,
    )
    .await;
    match started {
        Ok(proxy) => Ok(SandboxVm {
            id,
            name: snapshot.name.clone(),
            cid,
            paths,
            proxy,
            _branch: branch.0,
        }),
        Err(err) => {
            if let Err(cleanup) = remove(&id, &paths).await {
                tracing::error!(error = %cleanup, sandbox = %id, "cleanup after a failed start failed");
            }
            Err(err)
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn launch(
    host: &Host,
    id: &str,
    paths: &VmPaths,
    run_id: &str,
    snapshot: &Snapshot,
    branch: &Path,
    cid: u32,
    workspace: Option<Workspace>,
) -> Result<AbortHandle, AgentError> {
    let meta = SandboxMeta {
        id: id.to_owned(),
        run_id: run_id.to_owned(),
        branch_key: snapshot.branch_key.clone(),
        cid,
    };
    write_private(
        &paths.meta(),
        &serde_json::to_vec(&meta).map_err(runtime_error)?,
    )?;
    let gate = Arc::new(NetworkGate::from_snapshot(
        run_id,
        snapshot.network.run.as_ref(),
    )?);
    let disk = (u64::from(snapshot.runtime.disk_gib) * GIB).to_string();
    let overlay = paths.overlay();
    run_qemu_img(
        &host.qemu_img,
        &[
            OsStr::new("create"),
            OsStr::new("-f"),
            OsStr::new("qcow2"),
            overlay.as_os_str(),
            OsStr::new(&disk),
        ],
    )
    .await?;
    let mut session = snapshot.session(cid);
    let mut mode = None;
    if let Some(workspace) = workspace {
        mode = Some(match workspace.changes {
            Some(Changes::Agent(agent)) => {
                checkpoint::copy_upper(&agent, id, paths.upper()).await?;
                WorkspaceMode::ReadWrite
            }
            #[cfg(test)]
            Some(Changes::Disk(disk)) => {
                fs::rename(disk, paths.upper())?;
                WorkspaceMode::ReadWrite
            }
            None => WorkspaceMode::ReadOnly,
        });
        let name = if mode == Some(WorkspaceMode::ReadWrite) {
            "rw"
        } else {
            "ro"
        };
        session.insert("workspace".into(), Value::from(workspace.guest));
        session.insert("workspace_mode".into(), name.into());
        share_dir(&host.virtiofsd, &workspace.host, paths).await?;
    }
    write_private(
        &paths.session(),
        Value::Object(session).to_string().as_bytes(),
    )?;
    let proxy = egress::listen(cid, gate, Bounds::default())?;
    let args = qemu::argv(
        id,
        branch,
        paths,
        &snapshot.runtime,
        mode,
        Some(cid),
        false,
        snapshot.image.console,
    );
    // A task handed over before the agent listens would fail, so the sandbox is ready only once it answers.
    let booted = async {
        boot(&host.qemu, args, paths).await?;
        Client::new(Vsock(cid))
            .ready(BOOT_TIMEOUT, || find_pid(id).is_some())
            .await
    };
    if let Err(err) = booted.await {
        proxy.abort();
        return Err(err);
    }
    Ok(proxy)
}

async fn remove(id: &str, paths: &VmPaths) -> Result<(), AgentError> {
    terminate(id).await?;
    release_share(paths).await?;
    match fs::remove_dir_all(&paths.dir) {
        Err(err) if err.kind() != ErrorKind::NotFound => Err(err.into()),
        _ => Ok(()),
    }
}

/// Removes every sandbox of one Run under `root`.
pub async fn remove_run(root: &Path, run_id: &str) -> Result<(), AgentError> {
    let entries = match fs::read_dir(root) {
        Ok(entries) => entries,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(()),
        Err(err) => return Err(err.into()),
    };
    for entry in entries {
        let entry = entry?;
        let paths = VmPaths::new(entry.path());
        let meta: Option<SandboxMeta> = fs::read(paths.meta())
            .ok()
            .and_then(|raw| serde_json::from_slice(&raw).ok());
        if let Some(meta) = meta.filter(|meta| meta.run_id == run_id && is_sandbox_id(&meta.id)) {
            remove(&meta.id, &paths).await?;
        }
    }
    Ok(())
}

/// Removes every sandbox under `root` a stopped runner left behind: none of them has a proxy.
pub async fn sweep(root: &Path) -> Result<(), AgentError> {
    let entries = match fs::read_dir(root) {
        Ok(entries) => entries,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(()),
        Err(err) => return Err(err.into()),
    };
    for entry in entries {
        let entry = entry?;
        let Some(id) = entry.file_name().to_str().map(str::to_owned) else {
            continue;
        };
        if is_sandbox_id(&id) {
            remove(&id, &VmPaths::new(entry.path())).await?;
        }
    }
    Ok(())
}
