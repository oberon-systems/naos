//! Branches: a sandbox image with its profile's recipe run once, kept as a standalone qcow2
//! under `branches/<key>/` until the API stops listing it.
use std::collections::{BTreeMap, HashMap, HashSet};
use std::ffi::OsStr;
use std::fs::{self, DirBuilder, File};
use std::io::ErrorKind;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::json;
use tokio::task::JoinHandle;

use super::client::{self, Client, Vsock, COMPLETED};
use super::egress::{self, Bounds};
use super::{find_pid, is_key, new_id, terminate, wait_gone, Host, Snapshot};
use crate::libs::api::BranchReport;
use crate::libs::config::prepare_private_dir;
use crate::libs::error::AgentError;
use crate::libs::network::NetworkGate;
use crate::libs::qemu::{self, VmPaths};
use crate::libs::runtime::{
    boot, check_vhost_vsock, random_cid, run_qemu_img, runtime_error, virtual_size, write_private,
    GIB,
};

const BOOT_TIMEOUT: Duration = Duration::from_secs(300);
const POWERDOWN_TIMEOUT: Duration = Duration::from_secs(60);
const SYNC_TIMEOUT: Duration = Duration::from_secs(120);
// Past the job's own timeout, so sandboxd ends the recipe and says why.
const RECIPE_GRACE: Duration = Duration::from_secs(60);
const LOG_TAIL: usize = 8192;
const BUILDING: &str = "building";
const READY: &str = "ready";
const FAILED: &str = "failed";

/// What a sandbox finds of its branch.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BranchState {
    Ready(PathBuf),
    Building,
    Failed(String),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Meta {
    disk_gib: u32,
    report: BranchReport,
}

pub struct Branches {
    dir: PathBuf,
    host: Host,
    jobs: Mutex<HashMap<String, JoinHandle<()>>>,
    users: Arc<Mutex<HashMap<String, usize>>>,
    outbox: Arc<Mutex<BTreeMap<String, BranchReport>>>,
}

/// A sandbox booted from a branch holds it, so the branch outlives an API that stopped listing it.
pub struct Held {
    key: String,
    users: Arc<Mutex<HashMap<String, usize>>>,
}

impl Drop for Held {
    fn drop(&mut self) {
        let mut users = self.users.lock().expect("users");
        if let Some(count) = users.get_mut(&self.key) {
            *count -= 1;
            if *count == 0 {
                users.remove(&self.key);
            }
        }
    }
}

impl Branches {
    pub fn new(dir: PathBuf, host: Host) -> Result<Self, AgentError> {
        prepare_private_dir(&dir)?;
        Ok(Self {
            dir,
            host,
            jobs: Mutex::new(HashMap::new()),
            users: Arc::new(Mutex::new(HashMap::new())),
            outbox: Arc::new(Mutex::new(BTreeMap::new())),
        })
    }

    pub fn path(&self, key: &str) -> Result<PathBuf, AgentError> {
        if !is_key(key) {
            return Err(AgentError::Runtime(format!(
                "refusing unsafe branch key {key:?}"
            )));
        }
        Ok(self.dir.join(key))
    }

    /// The branch of the snapshot as it stands, or None when there is none and nothing builds it.
    pub fn state(&self, snapshot: &Snapshot) -> Result<Option<BranchState>, AgentError> {
        let key = &snapshot.branch_key;
        let dir = self.path(key)?;
        if self.building(key) {
            return Ok(Some(BranchState::Building));
        }
        let Some(meta) = read_meta(&dir) else {
            return Ok(None);
        };
        let report = &meta.report;
        let recipe = snapshot.recipe.as_ref().map(|recipe| &recipe.digest);
        if report.image_digest != snapshot.image.digest
            || report.recipe_digest.as_ref() != recipe
            || meta.disk_gib != snapshot.runtime.disk_gib
        {
            return Err(AgentError::Runtime(format!(
                "branch {key} was built from another image, recipe or disk"
            )));
        }
        Ok(Some(match report.status.as_str() {
            READY => BranchState::Ready(dir.join("branch.qcow2")),
            _ => BranchState::Failed(report.log_tail.clone().unwrap_or_default()),
        }))
    }

    /// Starts the build of a branch that does not exist; `base` is the verified sandbox image.
    /// Its network decisions are audited under `run_id`, the Run that asked for it first.
    pub fn prepare(
        &self,
        run_id: &str,
        snapshot: &Snapshot,
        base: File,
    ) -> Result<BranchState, AgentError> {
        if let Some(state) = self.state(snapshot)? {
            return Ok(state);
        }
        let key = snapshot.branch_key.clone();
        let dir = self.path(&key)?;
        match DirBuilder::new().mode(0o700).create(&dir) {
            Err(err) if err.kind() != ErrorKind::AlreadyExists => return Err(err.into()),
            _ => {}
        }
        self.queue(&key, report_of(snapshot, BUILDING));
        let (host, run_id, snapshot) = (self.host.clone(), run_id.to_owned(), snapshot.clone());
        let outbox = Arc::clone(&self.outbox);
        let job = tokio::spawn(async move {
            let report = match build(&host, &dir, &run_id, &snapshot, base).await {
                Ok(report) => report,
                Err(err) => {
                    tracing::warn!(key = %snapshot.branch_key, error = %err, "the branch was not built");
                    let mut report = report_of(&snapshot, FAILED);
                    report.log_tail = Some(tail(&err.to_string()));
                    report
                }
            };
            let meta = Meta {
                disk_gib: snapshot.runtime.disk_gib,
                report: report.clone(),
            };
            if let Err(err) = save_meta(&dir, &meta) {
                tracing::error!(key = %snapshot.branch_key, error = %err, "cannot record the branch");
            }
            outbox
                .lock()
                .expect("outbox")
                .insert(snapshot.branch_key.clone(), report);
        });
        self.jobs.lock().expect("jobs").insert(key, job);
        Ok(BranchState::Building)
    }

    /// Holds a ready branch for one sandbox and tells the API it was used.
    pub fn hold(&self, key: &str) -> Result<Held, AgentError> {
        let dir = self.path(key)?;
        let mut meta = read_meta(&dir)
            .filter(|meta| meta.report.status == READY)
            .ok_or_else(|| AgentError::Runtime(format!("branch {key} is not ready")))?;
        meta.report.used_at = Some(now());
        save_meta(&dir, &meta)?;
        self.queue(key, meta.report);
        *self
            .users
            .lock()
            .expect("users")
            .entry(key.to_owned())
            .or_default() += 1;
        Ok(Held {
            key: key.to_owned(),
            users: Arc::clone(&self.users),
        })
    }

    /// Drops every branch the API does not list and no sandbox holds; a build of one is stopped.
    pub async fn keep_only(&self, listed: &HashSet<String>) -> Result<(), AgentError> {
        for entry in fs::read_dir(&self.dir)? {
            let entry = entry?;
            let Some(key) = entry.file_name().to_str().map(str::to_owned) else {
                continue;
            };
            if !is_key(&key)
                || listed.contains(&key)
                || self.users.lock().expect("users").contains_key(&key)
            {
                continue;
            }
            if let Some(job) = self.jobs.lock().expect("jobs").remove(&key) {
                job.abort();
            }
            let build = work_dir(&entry.path());
            if let Ok(id) = fs::read_to_string(build.join("id")) {
                terminate(id.trim()).await?;
                crate::libs::runtime::release_share(&VmPaths::new(build.clone())).await?;
            }
            match fs::remove_dir_all(&build) {
                Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
                _ => {}
            }
            fs::remove_dir_all(entry.path())?;
            self.outbox.lock().expect("outbox").remove(&key);
            tracing::info!(key, "dropped a branch the API no longer lists");
        }
        Ok(())
    }

    pub fn reports(&self) -> Vec<(String, BranchReport)> {
        std::mem::take(&mut *self.outbox.lock().expect("outbox"))
            .into_iter()
            .collect()
    }

    pub fn unreported(&self, key: String, report: BranchReport) {
        self.outbox
            .lock()
            .expect("outbox")
            .entry(key)
            .or_insert(report);
    }

    fn building(&self, key: &str) -> bool {
        let mut jobs = self.jobs.lock().expect("jobs");
        match jobs.get(key) {
            Some(job) if !job.is_finished() => true,
            Some(_) => {
                jobs.remove(key);
                false
            }
            None => false,
        }
    }

    fn queue(&self, key: &str, report: BranchReport) {
        self.outbox
            .lock()
            .expect("outbox")
            .insert(key.to_owned(), report);
    }
}

fn report_of(snapshot: &Snapshot, status: &str) -> BranchReport {
    BranchReport {
        profile_id: Some(snapshot.profile_id.clone()),
        profile_name: snapshot.name.clone(),
        image_id: snapshot.image.id.clone(),
        image_digest: snapshot.image.digest.clone(),
        recipe_digest: snapshot.recipe.as_ref().map(|recipe| recipe.digest.clone()),
        status: status.into(),
        size_bytes: None,
        exit_code: None,
        log_tail: None,
        built_at: None,
        used_at: None,
    }
}

/// Where the VM that builds a branch lives: beside it under a short name, so its sockets fit
/// the 108 bytes a unix socket path may take.
pub(crate) fn work_dir(dir: &Path) -> PathBuf {
    let key = dir
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or_default();
    dir.with_file_name(format!("build-{}", &key[..key.len().min(16)]))
}

/// Boots the sandbox image on a fresh overlay, runs the recipe through sandboxd with the build
/// network, powers it down and flattens the overlay with its base into `branch.qcow2`.
async fn build(
    host: &Host,
    dir: &Path,
    run_id: &str,
    snapshot: &Snapshot,
    base: File,
) -> Result<BranchReport, AgentError> {
    let work = work_dir(dir);
    // A build a stopped runner left halfway starts again from the image.
    if let Ok(left) = fs::read_to_string(work.join("id")) {
        terminate(left.trim()).await?;
    }
    match fs::remove_dir_all(&work) {
        Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
        _ => {}
    }
    DirBuilder::new().mode(0o700).create(&work)?;
    let paths = VmPaths::new(work.clone());
    let id = new_id()?;
    write_private(&work.join("id"), id.as_bytes())?;
    let base_path = PathBuf::from(format!(
        "/proc/{}/fd/{}",
        std::process::id(),
        base.as_raw_fd()
    ));
    let result = run_recipe(host, &id, &paths, &base_path, run_id, snapshot).await;
    if find_pid(&id).is_some() {
        terminate(&id).await?;
    }
    let mut report = result?;
    if report.status == READY {
        let target = dir.join("branch.qcow2");
        flatten(host, &paths.overlay(), &base_path, &target).await?;
        report.size_bytes = Some(fs::metadata(&target)?.len());
        report.built_at = Some(now());
    }
    drop(base);
    fs::remove_dir_all(&work)?;
    Ok(report)
}

async fn run_recipe(
    host: &Host,
    id: &str,
    paths: &VmPaths,
    base: &Path,
    run_id: &str,
    snapshot: &Snapshot,
) -> Result<BranchReport, AgentError> {
    check_vhost_vsock()?;
    let disk = u64::from(snapshot.runtime.disk_gib) * GIB;
    let size = virtual_size(&host.qemu_img, base).await?;
    if disk < size {
        return Err(AgentError::Runtime(format!(
            "disk_gib {} is smaller than the sandbox image ({size} bytes)",
            snapshot.runtime.disk_gib
        )));
    }
    let cid = random_cid()?;
    let gate = Arc::new(NetworkGate::from_snapshot(
        run_id,
        snapshot.network.build.as_ref(),
    )?);
    let overlay = paths.overlay();
    let disk_bytes = disk.to_string();
    run_qemu_img(
        &host.qemu_img,
        &[
            OsStr::new("create"),
            OsStr::new("-f"),
            OsStr::new("qcow2"),
            overlay.as_os_str(),
            OsStr::new(&disk_bytes),
        ],
    )
    .await?;
    write_private(
        &paths.session(),
        serde_json::Value::Object(snapshot.session(cid))
            .to_string()
            .as_bytes(),
    )?;
    let proxy = egress::listen(cid, gate, Bounds::default())?;
    let args = qemu::argv(
        id,
        base,
        paths,
        &snapshot.runtime,
        None,
        Some(cid),
        false,
        snapshot.image.console,
    );
    let ran = async {
        boot(&host.qemu, args, paths).await?;
        let agent = Client::new(Vsock(cid));
        agent.ready(BOOT_TIMEOUT, || find_pid(id).is_some()).await?;
        let mut report = report_of(snapshot, READY);
        if let Some(recipe) = &snapshot.recipe {
            let timeout = Duration::from_secs(snapshot.limits.job_timeout_seconds);
            let task = agent
                .send(json!({
                    "skill": "exec",
                    "argv": ["sh", "-s"],
                    "stdin": recipe.script,
                    "timeout_seconds": snapshot.limits.job_timeout_seconds,
                }))
                .await?;
            let task = agent.finish(task, timeout + RECIPE_GRACE).await?;
            report.exit_code = client::exit_code(&task);
            report.log_tail = Some(tail(&client::output(&task)));
            if client::state(&task) != COMPLETED {
                report.status = FAILED.into();
                return Ok(report);
            }
        }
        let synced = agent
            .send(json!({"skill": "exec", "argv": ["sync"], "timeout_seconds": 60}))
            .await?;
        let synced = agent.finish(synced, SYNC_TIMEOUT).await?;
        if client::state(&synced) != COMPLETED {
            return Err(AgentError::Runtime(
                "the branch did not sync its disk".into(),
            ));
        }
        let _ = qemu::qmp(&paths.qmp(), "system_powerdown").await;
        wait_gone(id, POWERDOWN_TIMEOUT).await;
        Ok(report)
    }
    .await;
    proxy.abort();
    ran
}

/// One standalone image of the overlay and its base, so the branch outlives the cached image.
async fn flatten(
    host: &Host,
    overlay: &Path,
    base: &Path,
    target: &Path,
) -> Result<(), AgentError> {
    let source = json!({
        "driver": "qcow2",
        "file": {"driver": "file", "filename": overlay.to_string_lossy()},
        "backing": {
            "driver": "qcow2",
            "file": {"driver": "file", "filename": base.to_string_lossy(), "read-only": true},
            "backing": null,
        },
    });
    let staged = target.with_extension("qcow2.tmp");
    match fs::remove_file(&staged) {
        Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
        _ => {}
    }
    let source = format!("json:{source}");
    run_qemu_img(
        &host.qemu_img,
        &[
            OsStr::new("convert"),
            OsStr::new("-O"),
            OsStr::new("qcow2"),
            OsStr::new(&source),
            staged.as_os_str(),
        ],
    )
    .await?;
    fs::set_permissions(&staged, fs::Permissions::from_mode(0o600))?;
    File::open(&staged)?.sync_all()?;
    fs::rename(&staged, target)?;
    Ok(())
}

fn read_meta(dir: &Path) -> Option<Meta> {
    serde_json::from_slice(&fs::read(dir.join("branch.json")).ok()?).ok()
}

fn save_meta(dir: &Path, meta: &Meta) -> Result<(), AgentError> {
    let staged = dir.join("branch.json.tmp");
    match fs::remove_file(&staged) {
        Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
        _ => {}
    }
    write_private(&staged, &serde_json::to_vec(meta).map_err(runtime_error)?)?;
    fs::rename(&staged, dir.join("branch.json"))?;
    Ok(())
}

fn tail(text: &str) -> String {
    let mut start = text.len().saturating_sub(LOG_TAIL);
    while !text.is_char_boundary(start) {
        start += 1;
    }
    text[start..].to_owned()
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |since| since.as_secs())
}
