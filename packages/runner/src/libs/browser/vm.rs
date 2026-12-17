//! One running browser VM: an overlay on the sandbox image, its proxy on vsock, nothing shared.
use std::ffi::OsStr;
use std::fs::{self, DirBuilder, File};
use std::io::ErrorKind;
use std::os::fd::AsRawFd;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio::task::AbortHandle;

use super::client::{McpClient, VsockPort};
use super::{is_browser_id, new_id, Snapshot, MCP_PORT};
use crate::libs::config::prepare_private_dir;
use crate::libs::error::AgentError;
use crate::libs::network::NetworkGate;
use crate::libs::qemu::{self, VmPaths};
use crate::libs::runtime::{
    base_size, boot, check_vhost_vsock, random_cid, run_qemu_img, runtime_error, write_private, GIB,
};
use crate::libs::sandbox::egress::{self, Bounds};
use crate::libs::sandbox::{find_pid, terminate, Host, BOOT_TIMEOUT};

#[derive(Debug, Serialize, Deserialize)]
pub struct BrowserMeta {
    pub id: String,
    pub run_id: String,
    pub cid: u32,
}

pub struct BrowserVm {
    pub id: String,
    pub client: Arc<McpClient<VsockPort>>,
    paths: VmPaths,
    proxy: AbortHandle,
}

impl BrowserVm {
    pub fn alive(&self) -> bool {
        find_pid(&self.id).is_some()
    }

    /// Kills the browser and drops its disk: no page, cookie or login survives it.
    pub async fn stop(self) -> Result<(), AgentError> {
        self.proxy.abort();
        remove(&self.id, &self.paths).await
    }
}

/// Boots the browser of `run_id` on the cached image `base`, its egress through `gate`.
pub async fn start(
    host: &Host,
    root: &Path,
    run_id: &str,
    snapshot: &Snapshot,
    base: File,
    gate: (NetworkGate, Bounds),
) -> Result<BrowserVm, AgentError> {
    check_vhost_vsock()?;
    prepare_private_dir(root)?;
    let id = new_id()?;
    let paths = VmPaths::new(root.join(&id));
    DirBuilder::new().mode(0o700).create(&paths.dir)?;
    let cid = random_cid()?;
    match launch(host, &id, &paths, run_id, snapshot, &base, cid, gate).await {
        Ok((proxy, client)) => Ok(BrowserVm {
            id,
            client,
            paths,
            proxy,
        }),
        Err(err) => {
            if let Err(cleanup) = remove(&id, &paths).await {
                tracing::error!(error = %cleanup, browser = %id, "cleanup after a failed start failed");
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
    base: &File,
    cid: u32,
    (gate, bounds): (NetworkGate, Bounds),
) -> Result<(AbortHandle, Arc<McpClient<VsockPort>>), AgentError> {
    let meta = BrowserMeta {
        id: id.to_owned(),
        run_id: run_id.to_owned(),
        cid,
    };
    write_private(
        &paths.meta(),
        &serde_json::to_vec(&meta).map_err(runtime_error)?,
    )?;
    // QEMU reopens the verified descriptor through /proc, so it stays open until QEMU is up.
    let base_path = PathBuf::from(format!(
        "/proc/{}/fd/{}",
        std::process::id(),
        base.as_raw_fd()
    ));
    let info = run_qemu_img(
        &host.qemu_img,
        &[
            OsStr::new("info"),
            OsStr::new("-f"),
            OsStr::new("qcow2"),
            OsStr::new("--output=json"),
            base_path.as_os_str(),
        ],
    )
    .await?;
    let info: Value = serde_json::from_slice(&info).map_err(runtime_error)?;
    let size = base_size(&info)?.max(u64::from(snapshot.runtime.disk_gib) * GIB);
    let overlay = paths.overlay();
    run_qemu_img(
        &host.qemu_img,
        &[
            OsStr::new("create"),
            OsStr::new("-f"),
            OsStr::new("qcow2"),
            overlay.as_os_str(),
            OsStr::new(&size.to_string()),
        ],
    )
    .await?;
    write_private(
        &paths.session(),
        snapshot.session(cid).to_string().as_bytes(),
    )?;
    let proxy = egress::listen(cid, Arc::new(gate), bounds)?;
    let args = qemu::argv(
        id,
        &base_path,
        paths,
        &snapshot.runtime,
        None,
        Some(cid),
        false,
        snapshot.image.console,
    );
    let client = Arc::new(McpClient::new(VsockPort(cid, MCP_PORT)));
    let booted = async {
        boot(&host.qemu, args, paths).await?;
        client.ready(BOOT_TIMEOUT, || find_pid(id).is_some()).await
    };
    if let Err(err) = booted.await {
        proxy.abort();
        return Err(err);
    }
    Ok((proxy, client))
}

async fn remove(id: &str, paths: &VmPaths) -> Result<(), AgentError> {
    terminate(id).await?;
    match fs::remove_dir_all(&paths.dir) {
        Err(err) if err.kind() != ErrorKind::NotFound => Err(err.into()),
        _ => Ok(()),
    }
}

/// Every browser VM under `root` with its meta, running or left behind.
pub fn listed(root: &Path) -> Result<Vec<(BrowserMeta, VmPaths)>, AgentError> {
    let entries = match fs::read_dir(root) {
        Ok(entries) => entries,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(Vec::new()),
        Err(err) => return Err(err.into()),
    };
    let mut found = Vec::new();
    for entry in entries {
        let entry = entry?;
        if !entry.file_name().to_str().is_some_and(is_browser_id) {
            continue;
        }
        let paths = VmPaths::new(entry.path());
        let meta: Option<BrowserMeta> = fs::read(paths.meta())
            .ok()
            .and_then(|raw| serde_json::from_slice(&raw).ok());
        match meta.filter(|meta| is_browser_id(&meta.id)) {
            Some(meta) => found.push((meta, paths)),
            None => {
                let id = entry.file_name().to_string_lossy().into_owned();
                found.push((
                    BrowserMeta {
                        id,
                        run_id: String::new(),
                        cid: 0,
                    },
                    paths,
                ));
            }
        }
    }
    Ok(found)
}

/// Removes every browser VM of one Run under `root`.
pub async fn remove_run(root: &Path, run_id: &str) -> Result<(), AgentError> {
    for (meta, paths) in listed(root)? {
        if meta.run_id == run_id {
            remove(&meta.id, &paths).await?;
        }
    }
    Ok(())
}

/// Removes every browser VM a stopped runner left behind: none of them has a proxy.
pub async fn sweep(root: &Path) -> Result<(), AgentError> {
    for (meta, paths) in listed(root)? {
        remove(&meta.id, &paths).await?;
    }
    Ok(())
}
