//! Where the sandboxes of every Run are kept: the branch cache, the image downloads and the VMs,
//! each started apart from the call that asked for it.
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use tokio::task::JoinHandle;

use super::branch::{BranchState, Branches};
use super::client::{Client, Vsock};
use super::vm::{self, Changes, SandboxVm, Workspace};
use super::{find_pid, Host, Snapshot, BRANCH_DIR, SANDBOX_DIR};
use crate::libs::api::BranchReport;
use crate::libs::audit;
use crate::libs::error::AgentError;
use crate::libs::image::{ImageCache, ImageSource};
use crate::libs::qemu::VmPaths;
use crate::libs::runtime::{runtime_error, scan};

/// The Run's workspace as its sandbox gets it; a writable one is seen with the agent's changes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Share {
    pub host: PathBuf,
    pub guest: String,
    pub writable: bool,
}

/// What one Run's sandbox is made of, fixed when the Run was claimed.
#[derive(Debug, Clone)]
pub struct Wanted {
    pub run_id: String,
    pub snapshot: Snapshot,
    pub share: Option<Share>,
}

/// Where the sandbox of a Run stands when its agent reaches for it.
pub enum SandboxState {
    Ready(Client<Vsock>),
    Starting,
    Building,
    Failed(String),
}

type Job = JoinHandle<Result<(), AgentError>>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Step {
    Fetch,
    Start,
}

pub struct SandboxHost {
    host: Host,
    vm_dir: PathBuf,
    root: PathBuf,
    branches: Branches,
    images: ImageCache,
    source: Arc<dyn ImageSource>,
    running: tokio::sync::Mutex<HashMap<String, SandboxVm>>,
    jobs: Mutex<HashMap<String, (Step, Job)>>,
    failed: Mutex<HashMap<String, String>>,
}

impl SandboxHost {
    pub fn new(
        host: Host,
        vm_dir: PathBuf,
        images: ImageCache,
        source: Arc<dyn ImageSource>,
    ) -> Result<Arc<Self>, AgentError> {
        let branches = Branches::new(vm_dir.join(BRANCH_DIR), host.clone())?;
        Ok(Arc::new(Self {
            host,
            root: vm_dir.join(SANDBOX_DIR),
            vm_dir,
            branches,
            images,
            source,
            running: tokio::sync::Mutex::new(HashMap::new()),
            jobs: Mutex::new(HashMap::new()),
            failed: Mutex::new(HashMap::new()),
        }))
    }

    /// The sandbox of the Run once it runs; until then each call moves it one step on: the
    /// image is fetched and the branch built, then the VM started.
    pub async fn state(self: &Arc<Self>, wanted: &Wanted) -> Result<SandboxState, AgentError> {
        let run_id = &wanted.run_id;
        let lost = {
            let mut running = self.running.lock().await;
            match running.get(run_id) {
                Some(vm) if find_pid(&vm.id).is_some() => {
                    return Ok(SandboxState::Ready(vm.client()))
                }
                _ => running.remove(run_id),
            }
        };
        if let Some(lost) = lost {
            audit::sandbox_failed(run_id, &lost.name, "the sandbox VM is gone");
            lost.stop().await?;
            self.fail(run_id, "the sandbox VM is gone");
        }
        if let Some(reason) = self.failed.lock().expect("failed").get(run_id) {
            return Ok(SandboxState::Failed(reason.clone()));
        }
        let finished = {
            let mut jobs = self.jobs.lock().expect("jobs");
            match jobs.get(run_id) {
                Some((Step::Fetch, job)) if !job.is_finished() => {
                    return Ok(SandboxState::Building)
                }
                Some((Step::Start, job)) if !job.is_finished() => {
                    return Ok(SandboxState::Starting)
                }
                _ => jobs.remove(run_id),
            }
        };
        if let Some((_, job)) = finished {
            if let Err(err) = job.await.map_err(runtime_error).and_then(|done| done) {
                audit::sandbox_failed(run_id, &wanted.snapshot.name, &err.to_string());
                self.fail(run_id, &err.to_string());
                return Ok(SandboxState::Failed(err.to_string()));
            }
            if let Some(vm) = self.running.lock().await.get(run_id) {
                return Ok(SandboxState::Ready(vm.client()));
            }
        }
        match self.branches.state(&wanted.snapshot)? {
            Some(BranchState::Ready(path)) => {
                self.spawn(
                    run_id,
                    Step::Start,
                    Arc::clone(self).start(wanted.clone(), path),
                );
                Ok(SandboxState::Starting)
            }
            Some(BranchState::Building) => Ok(SandboxState::Building),
            Some(BranchState::Failed(log)) => Ok(SandboxState::Failed(log)),
            None => {
                self.spawn(run_id, Step::Fetch, Arc::clone(self).fetch(wanted.clone()));
                Ok(SandboxState::Building)
            }
        }
    }

    /// Stops the Run's sandbox and drops whatever it was doing; the next call starts it afresh.
    pub async fn stop(&self, run_id: &str) -> Result<(), AgentError> {
        if let Some((_, job)) = self.jobs.lock().expect("jobs").remove(run_id) {
            job.abort();
        }
        self.failed.lock().expect("failed").remove(run_id);
        let vm = self.running.lock().await.remove(run_id);
        if let Some(vm) = vm {
            let name = vm.name.clone();
            vm.stop().await?;
            audit::sandbox_stopped(run_id, &name);
        }
        // A start cut short may have left its VM behind.
        vm::remove_run(&self.root, run_id).await
    }

    /// Removes every sandbox a stopped runner left behind: their proxies died with it.
    pub async fn sweep(&self) -> Result<(), AgentError> {
        vm::sweep(&self.root).await
    }

    pub async fn keep_branches(&self, listed: &HashSet<String>) -> Result<(), AgentError> {
        self.branches.keep_only(listed).await
    }

    pub fn branch_reports(&self) -> Vec<(String, BranchReport)> {
        self.branches.reports()
    }

    pub fn branch_unreported(&self, key: String, report: BranchReport) {
        self.branches.unreported(key, report);
    }

    fn spawn(
        &self,
        run_id: &str,
        step: Step,
        work: impl std::future::Future<Output = Result<(), AgentError>> + Send + 'static,
    ) {
        let job = tokio::spawn(work);
        self.jobs
            .lock()
            .expect("jobs")
            .insert(run_id.to_owned(), (step, job));
    }

    fn fail(&self, run_id: &str, reason: &str) {
        self.failed
            .lock()
            .expect("failed")
            .insert(run_id.to_owned(), reason.to_owned());
    }

    async fn fetch(self: Arc<Self>, wanted: Wanted) -> Result<(), AgentError> {
        let image = &wanted.snapshot.image;
        self.images
            .fetch(self.source.as_ref(), &image.url, &image.digest)
            .await?;
        let cache = self.images.clone();
        let digest = image.digest.clone();
        let base = tokio::task::spawn_blocking(move || cache.open_cached(&digest))
            .await
            .map_err(runtime_error)??;
        self.branches
            .prepare(&wanted.run_id, &wanted.snapshot, base)
            .map(drop)
    }

    async fn start(self: Arc<Self>, wanted: Wanted, branch: PathBuf) -> Result<(), AgentError> {
        let held = self.branches.hold(&wanted.snapshot.branch_key)?;
        let workspace = match &wanted.share {
            Some(share) => Some(Workspace {
                host: share.host.clone(),
                guest: share.guest.clone(),
                changes: match share.writable {
                    true => Some(Changes::Agent(self.agent_paths(&wanted.run_id)?)),
                    false => None,
                },
            }),
            None => None,
        };
        let vm = vm::start(
            &self.host,
            &self.root,
            &wanted.run_id,
            &wanted.snapshot,
            (held, branch),
            workspace,
        )
        .await?;
        audit::sandbox_started(&wanted.run_id, &wanted.snapshot.name);
        self.running.lock().await.insert(wanted.run_id.clone(), vm);
        Ok(())
    }

    fn agent_paths(&self, run_id: &str) -> Result<VmPaths, AgentError> {
        scan(&self.vm_dir)?
            .into_iter()
            .find(|vm| vm.run_id == run_id && vm.running)
            .map(|vm| VmPaths::new(self.vm_dir.join(vm.vm_id)))
            .ok_or_else(|| AgentError::Runtime(format!("run {run_id} has no running VM")))
    }
}
