use std::collections::{BTreeMap, HashMap, HashSet};
use std::ffi::{OsStr, OsString};
use std::fmt::Display;
use std::fs::{self, DirBuilder, OpenOptions};
use std::future::Future;
use std::io::{ErrorKind, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use nix::errno::Errno;
use nix::sys::signal::{kill, Signal};
use nix::unistd::Pid;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::net::UnixStream;
use tokio::process::{Child, Command};
use tokio::sync::watch;
use tokio::task::{AbortHandle, JoinHandle, JoinSet};
use tokio_vsock::{VsockAddr, VsockListener, VMADDR_CID_ANY};

use crate::libs::a2a::runs::{self, RunTasks, Unreachable};
use crate::libs::a2a::A2aGate;
use crate::libs::api::{BranchReport, DesiredRun, ServedTask};
use crate::libs::audit;
use crate::libs::browser::gate::BrowserGate;
use crate::libs::browser::host::BrowserHost;
use crate::libs::checkpoint::{self, COLLECTION_FAILED, MERGE_FAILED, SNAPSHOT_FAILED};
use crate::libs::config::{prepare_private_dir, RuntimeConfig};
use crate::libs::console::control;
use crate::libs::error::{unparsed, AgentError};
use crate::libs::ids::random_hex;
use crate::libs::image::HttpImages;
use crate::libs::image::{ImageCache, ImageSource};
use crate::libs::mcp::{self, McpGate};
use crate::libs::model::{self, ModelGate};
use crate::libs::network::{NetworkGate, Unsecured};
use crate::libs::overlay::merge::{Decision, Outcome};
use crate::libs::overlay::{self, Diff};
use crate::libs::qemu::{self, VmPaths, WorkspaceMode, PROCESS_PREFIX};
use crate::libs::sandbox::client::{Client, Vsock};
use crate::libs::sandbox::host::{SandboxHost, Share, Wanted};
use crate::libs::sandbox::{Host, Snapshot};
use crate::libs::secrets::{self, link};
use crate::libs::shell::ShellGate;

pub(crate) const MAX_CPU: u32 = 64;
pub(crate) const MAX_MEMORY_MIB: u32 = 262_144;
pub(crate) const MAX_DISK_GIB: u32 = 2048;
pub(crate) const READY_TIMEOUT: Duration = Duration::from_secs(30);
pub(crate) const POWERDOWN_TIMEOUT: Duration = Duration::from_secs(30);
pub(crate) const KILL_TIMEOUT: Duration = Duration::from_secs(5);
pub(crate) const POLL_INTERVAL: Duration = Duration::from_millis(100);
pub(crate) const GIB: u64 = 1024 * 1024 * 1024;
const ARCHIVE_DIR: &str = "archive";
pub(crate) const PRIVATE_MODE: u32 = 0o600;
// How long a VM that is ending may take to follow its secret mount, before it is killed.
const MOUNT_GRACE: Duration = Duration::from_secs(1);
// What naos-session can start; the name ends up in its boot script.
const HARNESSES: &[&str] = &[
    "goose", "claude", "gemini", "opencode", "pi", "codex", "kimi",
];
const IMAGE_DIR: &str = "images";
const VIRTIOFSD_MIN: (u64, u64) = (1, 13);
// The uid and gid of `naos`, the first user setup-alpine creates in the image.
const GUEST_ID: u32 = 1000;
const VHOST_VSOCK: &str = "/dev/vhost-vsock";
// Guest CIDs are host-wide; 0 to 2 are reserved and low numbers are what other tools pick.
const CID_FIRST: u32 = 1000;
const CID_LAST: u32 = 0x7fff_ffff;
// A checkpoint is waited for this long in the pass; a longer one is answered on a later pass.
const CHECKPOINT_WAIT: Duration = Duration::from_secs(3);
const RUNNING: &str = "running";
const PAUSED: &str = "paused";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LocalVm {
    pub vm_id: String,
    pub run_id: String,
    pub running: bool,
}

pub trait Runtime {
    fn list(&self) -> impl Future<Output = Result<Vec<LocalVm>, AgentError>> + Send;

    /// Returns the VM already running for `run.id` instead of creating a second one.
    fn ensure(
        &self,
        run: &DesiredRun,
        images: &dyn ImageSource,
    ) -> impl Future<Output = Result<LocalVm, AgentError>> + Send;

    /// Keeps a running VM in step with its Run: fresh credentials and a live MCP session.
    fn sync(
        &self,
        run: &DesiredRun,
        vm: &LocalVm,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    fn stop(&self, vm: &LocalVm) -> impl Future<Output = Result<(), AgentError>> + Send;

    /// Writes the workspace diff of a stopped Run once and returns it; a Run without a writable
    /// workspace gets an empty one.
    fn collect(
        &self,
        run: &DesiredRun,
        vm: &LocalVm,
    ) -> impl Future<Output = Result<Diff, AgentError>> + Send;

    /// Applies the decided part of the collected diff to the workspace; repeating it returns the
    /// same result.
    fn merge(
        &self,
        run: &DesiredRun,
        vm: &LocalVm,
        decision: &Decision,
    ) -> impl Future<Output = Result<Outcome, AgentError>> + Send;

    /// Copies the upper disk of a running VM and writes the diff of that copy once; repeating it
    /// returns the same diff. None while the copy is still being taken.
    fn checkpoint(
        &self,
        run: &DesiredRun,
        vm: &LocalVm,
        seq: u64,
    ) -> impl Future<Output = Result<Option<Diff>, AgentError>> + Send;

    /// Applies the decided part of a checkpoint's diff from its copy; the VM keeps running.
    /// None while it is still being applied.
    fn merge_checkpoint(
        &self,
        run: &DesiredRun,
        vm: &LocalVm,
        seq: u64,
        decision: &Decision,
    ) -> impl Future<Output = Result<Option<Outcome>, AgentError>> + Send;

    /// Removes the VM; one that holds the agent's changes is archived instead of deleted.
    fn destroy(&self, vm: &LocalVm) -> impl Future<Output = Result<(), AgentError>> + Send;

    /// Drops every cached image whose digest the API does not list.
    fn keep_images(&self, listed: &HashSet<String>) -> Result<(), AgentError>;

    /// Drops every sandbox branch the API does not list, unless a sandbox still boots from it.
    fn keep_branches(
        &self,
        listed: &HashSet<String>,
    ) -> impl Future<Output = Result<(), AgentError>> + Send;

    /// What the API has not been told about the branches yet; each is handed out once.
    fn branch_reports(&self) -> Vec<(String, BranchReport)>;

    /// Hands back a report the API did not take, unless a newer one of the branch is waiting.
    fn branch_unreported(&self, key: String, report: BranchReport);

    /// Lets go of what every Run holds in memory: the lease is gone, so nothing is served under it.
    fn revoke(&self);
}

#[derive(Debug, Serialize, Deserialize)]
struct VmMeta {
    vm_id: String,
    run_id: String,
    image_id: String,
    digest: String,
    #[serde(default)]
    model_cid: Option<u32>,
    /// The guest CID of a Run that serves its agent and has no model gateway to share one with.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    a2a_cid: Option<u32>,
    /// The guest was started serving its agent to other Runs.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    serving: bool,
    /// The host workspace a writable Run was laid over, where its diff reads the host's side.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    workspace: Option<PathBuf>,
    /// The secrets mounted at boot and their guest paths, which a running VM cannot change.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    mounts: BTreeMap<String, String>,
}

/// What one VM is started with besides its image.
struct Devices<'a> {
    workspace: Option<&'a Workspace>,
    model_cid: Option<u32>,
    a2a_cid: Option<u32>,
    mounts: &'a BTreeMap<String, String>,
}

/// The worker that hands a serving Run's tasks to its guest, and the tasks it is to work on.
struct Served {
    tasks: watch::Sender<Vec<ServedTask>>,
    task: AbortHandle,
}

/// The connection to the secret mount of one VM; its values last as long as the task.
struct MountLink {
    mounts: BTreeMap<String, String>,
    values: watch::Sender<link::Values>,
    task: AbortHandle,
}

#[derive(Debug, Deserialize)]
struct MountDoc {
    workdir: String,
    mounts: Vec<MountEntry>,
}

#[derive(Debug, Deserialize)]
struct MountEntry {
    host_path: String,
    guest_path: String,
    mode: String,
}

/// The mount the guest works in, shared read-only by virtiofsd.
#[derive(Debug)]
struct Workspace {
    host: PathBuf,
    guest: String,
    mode: WorkspaceMode,
}

/// The host-side capabilities of one Run, built once and dropped with its VM.
#[derive(Debug)]
pub struct RunGates {
    pub network: NetworkGate,
    pub shell: ShellGate,
    pub mcp: McpGate,
    pub model: ModelGate,
    pub a2a: A2aGate,
    pub browser: BrowserGate,
}

pub struct QemuRuntime {
    vm_dir: PathBuf,
    images: ImageCache,
    qemu_binary: PathBuf,
    qemu_img: PathBuf,
    git_binary: PathBuf,
    virtiofsd_binary: PathBuf,
    unsecured: Arc<Unsecured>,
    /// This program, which also serves the secret mounts.
    own_binary: PathBuf,
    mount_links: Mutex<HashMap<String, MountLink>>,
    gates: Mutex<HashMap<String, Arc<RunGates>>>,
    sessions: Mutex<HashMap<String, AbortHandle>>,
    model_sessions: Mutex<HashMap<String, AbortHandle>>,
    served: Mutex<HashMap<String, Served>>,
    runs: Arc<dyn RunTasks>,
    checkpoints: Mutex<HashMap<String, CheckpointJob>>,
    sandboxes: Arc<SandboxHost>,
    browsers: Arc<BrowserHost>,
    swept: tokio::sync::OnceCell<()>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Step {
    Take,
    Apply,
}

enum Done {
    Taken(Diff),
    Applied(Outcome),
}

/// The copy or the merge of one checkpoint, run apart from the reconcile pass.
struct CheckpointJob {
    seq: u64,
    step: Step,
    handle: JoinHandle<Result<Done, AgentError>>,
}

impl QemuRuntime {
    pub fn new(config: &RuntimeConfig) -> Result<Self, AgentError> {
        Self::with_source(config, Arc::new(HttpImages::new()?))
    }

    /// `source` is where the sandbox images come from; the Runs' own come through the reconciler.
    pub fn with_source(
        config: &RuntimeConfig,
        source: Arc<dyn ImageSource>,
    ) -> Result<Self, AgentError> {
        prepare_private_dir(&config.vm_dir)?;
        // Not a VM id, so `scan` passes it by; nothing but this process puts an image there.
        let image_dir = config.vm_dir.join(IMAGE_DIR);
        prepare_private_dir(&image_dir)?;
        let images = ImageCache::new(image_dir, config.image_max_bytes);
        images.adopt()?;
        let host = Host {
            qemu: config.qemu_binary.clone(),
            qemu_img: config.qemu_img.clone(),
            virtiofsd: config.virtiofsd_binary.clone(),
        };
        let browsers = BrowserHost::new(
            host.clone(),
            &config.vm_dir,
            images.clone(),
            Arc::clone(&source),
        );
        let sandboxes = SandboxHost::new(host, config.vm_dir.clone(), images.clone(), source)?;
        Ok(Self {
            vm_dir: config.vm_dir.clone(),
            images,
            qemu_binary: config.qemu_binary.clone(),
            qemu_img: config.qemu_img.clone(),
            git_binary: config.git_binary.clone(),
            virtiofsd_binary: config.virtiofsd_binary.clone(),
            unsecured: Arc::clone(&config.unsecured),
            own_binary: std::env::current_exe()?,
            mount_links: Mutex::new(HashMap::new()),
            gates: Mutex::new(HashMap::new()),
            sessions: Mutex::new(HashMap::new()),
            model_sessions: Mutex::new(HashMap::new()),
            served: Mutex::new(HashMap::new()),
            runs: Arc::new(Unreachable),
            checkpoints: Mutex::new(HashMap::new()),
            sandboxes,
            browsers,
            swept: tokio::sync::OnceCell::new(),
        })
    }

    /// The API routes the Runs of this runtime hand tasks to each other through.
    #[must_use]
    pub fn with_tasks(mut self, runs: Arc<dyn RunTasks>) -> Self {
        self.runs = runs;
        self
    }

    /// Admission check and gate registration: an unusable policy fails the run before an image is
    /// ever fetched, and every call hands the kept MCP gate the latest credentials.
    fn admit(&self, run: &DesiredRun) -> Result<RunGates, AgentError> {
        let policy = |kind: &str| run.policies.get(kind).and_then(Option::as_ref);
        let gates = RunGates {
            network: NetworkGate::from_snapshot(&run.id, policy("network"))?,
            shell: ShellGate::from_snapshot(
                &run.id,
                policy("shell"),
                policy("mount"),
                &self.git_binary,
            )?,
            mcp: McpGate::reaching(&run.id, policy("mcp"), Arc::clone(&self.unsecured))?,
            model: ModelGate::from_snapshot(&run.id, policy("model"))?,
            a2a: A2aGate::from_snapshot(
                &run.id,
                policy("a2a"),
                self.wanted(run)?,
                Arc::clone(&self.unsecured),
                Arc::clone(&self.runs),
            )?,
            browser: BrowserGate::from_snapshot(&run.id, run.browser.as_ref(), &self.browsers)?,
        };
        let granted: Vec<&str> = run
            .granted_policies()
            .into_iter()
            .filter(|kind| {
                !matches!(
                    *kind,
                    "network" | "shell" | "mount" | "mcp" | "model" | "a2a"
                )
            })
            .collect();
        if !granted.is_empty() {
            return Err(AgentError::Runtime(format!(
                "run {} grants {} which this runtime cannot enforce yet",
                run.id,
                granted.join(", ")
            )));
        }
        Ok(gates)
    }

    /// The sandbox the Run took when it was claimed, with the workspace it shares.
    fn wanted(&self, run: &DesiredRun) -> Result<Option<(Arc<SandboxHost>, Wanted)>, AgentError> {
        let Some(document) = &run.sandbox else {
            return Ok(None);
        };
        let share = workspace_of(run)?.map(|workspace| Share {
            host: workspace.host,
            guest: workspace.guest,
            writable: workspace.mode == WorkspaceMode::ReadWrite,
        });
        let wanted = Wanted {
            run_id: run.id.clone(),
            snapshot: Snapshot::parse(document)?,
            share,
        };
        Ok(Some((Arc::clone(&self.sandboxes), wanted)))
    }

    fn register(&self, run: &DesiredRun) -> Result<(), AgentError> {
        let policy = |kind: &str| run.policies.get(kind).and_then(Option::as_ref);
        // Before the admission below, so a document it refuses is not left granting.
        let held = self.gates(&run.id);
        if let Some(kept) = &held {
            kept.network.replace(policy("network"));
            kept.shell.replace(policy("shell"));
            kept.model.replace(policy("model"));
            kept.mcp.replace(policy("mcp"));
            kept.a2a.replace(policy("a2a"));
        }
        let gates = match self.admit(run) {
            Ok(gates) => gates,
            Err(err) => {
                if let Some(kept) = &held {
                    kept.mcp.refresh(&BTreeMap::new(), &BTreeMap::new());
                    kept.a2a.refresh(&BTreeMap::new());
                }
                self.share_values(run);
                return Err(err);
            }
        };
        // A reconcile keeps the gate it registered, so budgets survive a tick; every policy but
        // mount can change under a running VM, and its gate swaps it in place.
        let kept = self
            .gates
            .lock()
            .expect("gates")
            .entry(run.id.clone())
            .or_insert_with(|| Arc::new(gates))
            .clone();
        kept.mcp.replace(policy("mcp"));
        kept.mcp.answered(&run.grants);
        kept.mcp.refresh(&run.credentials, &run.secrets);
        kept.model.refresh(&run.credentials);
        kept.a2a.refresh(&run.credentials);
        self.share_values(run);
        Ok(())
    }

    /// Hands the secret mount what the Run may read now. A secret whose path changed since the VM
    /// started is not at the place its operator means, so it has no value.
    fn share_values(&self, run: &DesiredRun) {
        let links = self.mount_links.lock().expect("mount links");
        let Some(link) = links.get(&run.id) else {
            return;
        };
        let names = link
            .mounts
            .iter()
            .filter(|(name, path)| run.mounts.get(*name) == Some(*path))
            .map(|(name, _)| name);
        let values = self
            .gates(&run.id)
            .map(|gates| gates.mcp.mounted(names, subscription_token(run)))
            .unwrap_or_default();
        link.values.send_replace(values);
    }

    /// The gates of a running Run, which its MCP session borrows.
    pub fn gates(&self, run_id: &str) -> Option<Arc<RunGates>> {
        self.gates.lock().expect("gates").get(run_id).cloned()
    }

    /// Lets go of everything held for one Run: its gates with their credentials and secrets,
    /// the guest sessions that borrowed them and the sessions it opened on external servers.
    fn release(&self, run_id: &str) {
        let gates = self.gates.lock().expect("gates").remove(run_id);
        if let Some(link) = self.mount_links.lock().expect("mount links").remove(run_id) {
            link.task.abort();
        }
        if let Some(session) = self.sessions.lock().expect("sessions").remove(run_id) {
            session.abort();
        }
        if let Some(session) = self.model_sessions.lock().expect("sessions").remove(run_id) {
            session.abort();
        }
        if let Some(served) = self.served.lock().expect("served").remove(run_id) {
            served.task.abort();
        }
        self.drop_copy(run_id);
        if let Some(gates) = gates {
            gates.mcp.close();
            gates.model.refresh(&BTreeMap::new());
            gates.a2a.refresh(&BTreeMap::new());
        }
    }

    /// Serves the guest's gate ports unless live sessions already do; a session that ended is
    /// replaced, which is also how a restarted runner reattaches to a running VM.
    fn attach(&self, run: &DesiredRun, vm: &LocalVm, paths: &VmPaths) {
        let Some(gates) = self.gates(&vm.run_id) else {
            tracing::warn!(run_id = %vm.run_id, "no gates registered, the ports stay closed");
            return;
        };
        self.attach_mcp(vm, paths, Arc::clone(&gates));
        self.attach_model(vm, paths, gates);
        self.attach_secrets(vm, paths);
        self.attach_served(run, vm, paths);
        self.share_values(run);
    }

    /// Hands the worker of a serving Run the tasks the API lists now, starting it on the first.
    fn attach_served(&self, run: &DesiredRun, vm: &LocalVm, paths: &VmPaths) {
        let mut served = self.served.lock().expect("served");
        if let Some(held) = served
            .get(&vm.run_id)
            .filter(|held| !held.task.is_finished())
        {
            held.tasks.send_replace(run.a2a_tasks.clone());
            return;
        }
        if run.a2a_tasks.is_empty() {
            return;
        }
        let guest = read_meta(&paths.dir)
            .filter(|meta| meta.serving)
            .and_then(|meta| meta.model_cid.or(meta.a2a_cid))
            .map(|cid| Client::new(Vsock(cid)));
        let (tasks, wanted) = watch::channel(run.a2a_tasks.clone());
        let task = tokio::spawn(runs::serve(
            vm.run_id.clone(),
            guest,
            Arc::clone(&self.runs),
            wanted,
        ));
        served.insert(
            vm.run_id.clone(),
            Served {
                tasks,
                task: task.abort_handle(),
            },
        );
    }

    /// Connects to the secret mount of a VM that has one. A read in the guest hangs for good once
    /// the mount is gone, so a VM that outlives it, or that a restarted runner finds without it,
    /// is killed.
    fn attach_secrets(&self, vm: &LocalVm, paths: &VmPaths) {
        let mounts = read_meta(&paths.dir).map_or_else(BTreeMap::new, |meta| meta.mounts);
        let mut links = self.mount_links.lock().expect("mount links");
        if mounts.is_empty()
            || links
                .get(&vm.run_id)
                .is_some_and(|link| !link.task.is_finished())
        {
            return;
        }
        let (values, held) = watch::channel(link::Values::new());
        let run_id = vm.run_id.clone();
        let vm_id = vm.vm_id.clone();
        let control = paths.secrets_control();
        let known = mounts.clone();
        let task = tokio::spawn(async move {
            let opened = |name: &str| {
                if known.contains_key(name) {
                    audit::secret_file_read(&run_id, name);
                }
            };
            let Err(err) = link::hold(&control, held, opened).await else {
                return;
            };
            if wait_gone(&vm_id, MOUNT_GRACE).await {
                return;
            }
            tracing::error!(run_id = %run_id, error = %err, "the secret mount is gone");
            audit::run_failed(&run_id, "the secret mount is gone");
            if let Err(err) = kill_vm(&vm_id).await {
                tracing::error!(run_id = %run_id, error = %err, "cannot stop the VM");
            }
        });
        let task = task.abort_handle();
        links.insert(
            vm.run_id.clone(),
            MountLink {
                mounts,
                values,
                task,
            },
        );
    }

    fn attach_mcp(&self, vm: &LocalVm, paths: &VmPaths, gates: Arc<RunGates>) {
        let mut sessions = self.sessions.lock().expect("sessions");
        if sessions
            .get(&vm.run_id)
            .is_some_and(|session| !session.is_finished())
        {
            return;
        }
        let run_id = vm.run_id.clone();
        let socket = paths.mcp();
        let task = tokio::spawn(async move {
            let stream = match UnixStream::connect(&socket).await {
                Ok(stream) => stream,
                Err(err) => {
                    tracing::warn!(run_id = %run_id, error = %err, "cannot reach the mcp port");
                    return;
                }
            };
            audit::mcp_attached(&run_id);
            let (read, write) = stream.into_split();
            if let Err(err) = mcp::serve(&run_id, &gates, read, write).await {
                tracing::warn!(run_id = %run_id, error = %err, "mcp session ended");
            }
        });
        sessions.insert(vm.run_id.clone(), task.abort_handle());
    }

    /// Serves the model gateway of a Run with a model policy: one vsock listener per VM, each
    /// guest connection its own task, and a connection from any other CID refused.
    fn attach_model(&self, vm: &LocalVm, paths: &VmPaths, gates: Arc<RunGates>) {
        let Some(cid) = read_meta(&paths.dir).and_then(|meta| meta.model_cid) else {
            return;
        };
        let mut sessions = self.model_sessions.lock().expect("sessions");
        if sessions
            .get(&vm.run_id)
            .is_some_and(|session| !session.is_finished())
        {
            return;
        }
        let run_id = vm.run_id.clone();
        let vm_id = vm.vm_id.clone();
        let task = tokio::spawn(async move {
            // The port is the guest's CID, so every VM listens on its own and a restart finds it again.
            let listener = match VsockListener::bind(VsockAddr::new(VMADDR_CID_ANY, cid)) {
                Ok(listener) => listener,
                Err(err) => {
                    // Whoever holds the port would take the guest's model calls, so the VM stops.
                    tracing::error!(run_id = %run_id, error = %err, "cannot listen for the model gateway");
                    audit::run_failed(&run_id, "the model gateway could not listen");
                    if let Err(err) = kill_vm(&vm_id).await {
                        tracing::error!(run_id = %run_id, error = %err, "cannot stop the VM");
                    }
                    return;
                }
            };
            audit::model_attached(&run_id);
            let mut connections = JoinSet::new();
            loop {
                tokio::select! {
                    accepted = listener.accept() => match accepted {
                        Ok((stream, peer)) if peer.cid() == cid => {
                            let gates = Arc::clone(&gates);
                            connections.spawn(async move {
                                let (read, write) = tokio::io::split(stream);
                                if let Err(err) = model::serve(&gates.model, read, write).await {
                                    tracing::debug!(error = %err, "model connection ended");
                                }
                            });
                        }
                        Ok((_, peer)) => audit::model_rejected(
                            &run_id,
                            &format!("connection from cid {}", peer.cid()),
                        ),
                        Err(err) => {
                            tracing::warn!(run_id = %run_id, error = %err, "model gateway stopped");
                            return;
                        }
                    },
                    Some(_) = connections.join_next(), if !connections.is_empty() => {}
                }
            }
        });
        sessions.insert(vm.run_id.clone(), task.abort_handle());
    }

    fn paths(&self, vm_id: &str) -> Result<VmPaths, AgentError> {
        if !is_vm_id(vm_id) {
            return Err(AgentError::Runtime(format!(
                "refusing unsafe vm id {vm_id:?}"
            )));
        }
        Ok(VmPaths::new(self.vm_dir.join(vm_id)))
    }

    /// Moves the agent's changes, the diff and the merge record out of the VM directory; they stay
    /// under `archive/<vm_id>` until an operator removes them.
    fn archive(&self, paths: &VmPaths) -> Result<(), AgentError> {
        let archive = self.vm_dir.join(ARCHIVE_DIR);
        prepare_private_dir(&archive)?;
        let Some(vm_id) = paths.dir.file_name() else {
            return Err(AgentError::Runtime("a vm directory without a name".into()));
        };
        let target = archive.join(vm_id);
        match DirBuilder::new().mode(0o700).create(&target) {
            Err(err) if err.kind() != ErrorKind::AlreadyExists => return Err(err.into()),
            _ => {}
        }
        for kept in [
            paths.upper(),
            paths.diff(),
            paths.merge(),
            paths.meta(),
            paths.checkpoints(),
        ] {
            let Some(name) = kept.file_name() else {
                continue;
            };
            match fs::rename(&kept, target.join(name)) {
                Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
                _ => {}
            }
        }
        Ok(())
    }

    async fn qemu_img(&self, args: &[&OsStr]) -> Result<Vec<u8>, AgentError> {
        run_qemu_img(&self.qemu_img, args).await
    }

    async fn base_virtual_size(&self, base: &Path) -> Result<u64, AgentError> {
        virtual_size(&self.qemu_img, base).await
    }

    async fn check_virtiofsd(&self) -> Result<(), AgentError> {
        let refused =
            || AgentError::Runtime("a workspace needs virtiofsd 1.13 or newer (--readonly)".into());
        let output = Command::new(&self.virtiofsd_binary)
            .arg("--version")
            .stdin(Stdio::null())
            .output()
            .await
            .map_err(|_| refused())?;
        let text = String::from_utf8_lossy(&output.stdout);
        let version = text.split_whitespace().nth(1).and_then(|version| {
            let mut parts = version.split('.').map(str::parse::<u64>);
            Some((parts.next()?.ok()?, parts.next()?.ok()?))
        });
        match version {
            Some(found) if output.status.success() && found >= VIRTIOFSD_MIN => Ok(()),
            _ => Err(refused()),
        }
    }

    async fn share(&self, workspace: &Workspace, paths: &VmPaths) -> Result<(), AgentError> {
        share_dir(&self.virtiofsd_binary, &workspace.host, paths).await
    }

    /// Starts the helper that serves the mounted secrets. It is told their names only.
    async fn mount_secrets<'a>(
        &self,
        names: impl Iterator<Item = &'a String>,
        paths: &VmPaths,
    ) -> Result<(), AgentError> {
        let log = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(PRIVATE_MODE)
            .open(paths.secrets_log())?;
        let mut child = Command::new(&self.own_binary)
            .arg(secrets::COMMAND)
            .arg(paths.secrets_socket())
            .arg(paths.secrets_control())
            .args(names)
            .env_clear()
            .current_dir(&paths.dir)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::from(log))
            .process_group(0)
            .spawn()?;
        listening(
            "the secret mount",
            &mut child,
            &paths.secrets_socket(),
            &paths.secrets_log(),
        )
        .await
    }

    async fn launch(
        &self,
        run: &DesiredRun,
        vm_id: &str,
        paths: &VmPaths,
        base: &Path,
        devices: &Devices<'_>,
    ) -> Result<(), AgentError> {
        let &Devices {
            workspace,
            model_cid,
            a2a_cid,
            mounts,
        } = devices;
        let serve = serve_of(run);
        let meta = VmMeta {
            vm_id: vm_id.to_owned(),
            run_id: run.id.clone(),
            image_id: run.spec.image.id.clone(),
            digest: run.spec.image.digest.clone(),
            model_cid,
            a2a_cid,
            serving: serve.is_some(),
            workspace: workspace
                .filter(|workspace| workspace.mode == WorkspaceMode::ReadWrite)
                .map(|workspace| workspace.host.clone()),
            mounts: mounts.clone(),
        };
        write_private(
            &paths.meta(),
            &serde_json::to_vec(&meta).map_err(runtime_error)?,
        )?;
        let models = models_of(run);
        let mut session = json!({
            "run_id": run.id,
            "vm_id": vm_id,
            "agent": run.spec.harness,
            "model_api": models.first().map(|model| &model["api"]),
            "model": models.first().map(|model| &model["name"]),
            "start_model": start_of(run, &models),
            "models": models,
            "workspace": workspace.map(|workspace| workspace.guest.as_str()),
            "workspace_mode": workspace.map(|workspace| mode_name(workspace.mode)),
            "model_port": model_cid,
            "secret_mounts": secrets::listed(mounts),
            "claude_token": subscription_of(run, mounts),
        });
        // The guest's naos-a2a starts on the key alone, so a Run that does not serve has none.
        if let Some(serve) = serve {
            session["a2a_serve"] = serve;
        }
        write_private(&paths.session(), session.to_string().as_bytes())?;

        let spec = &run.spec.runtime;
        // The API bounds these the same way; a runner never trusts it to.
        if spec.cpu > MAX_CPU || spec.memory_mib > MAX_MEMORY_MIB || spec.disk_gib > MAX_DISK_GIB {
            return Err(AgentError::Runtime(
                "the runtime spec is past the runner's ceiling".into(),
            ));
        }
        let disk = u64::from(run.spec.runtime.disk_gib) * GIB;
        let size = self.base_virtual_size(base).await?;
        if disk < size {
            return Err(AgentError::Runtime(format!(
                "disk_gib {} is smaller than the image ({size} bytes)",
                run.spec.runtime.disk_gib
            )));
        }
        let overlay = paths.overlay();
        let disk_bytes = disk.to_string();
        self.qemu_img(&[
            OsStr::new("create"),
            OsStr::new("-f"),
            OsStr::new("qcow2"),
            overlay.as_os_str(),
            OsStr::new(&disk_bytes),
        ])
        .await?;
        if let Some(workspace) = workspace {
            if workspace.mode == WorkspaceMode::ReadWrite {
                OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .mode(PRIVATE_MODE)
                    .open(paths.upper())?
                    .set_len(disk)?;
            }
            self.share(workspace, paths).await?;
        }
        if !mounts.is_empty() {
            self.mount_secrets(mounts.keys(), paths).await?;
        }

        let args = qemu::argv(
            vm_id,
            base,
            paths,
            &run.spec.runtime,
            workspace.map(|workspace| workspace.mode),
            model_cid.or(a2a_cid),
            !mounts.is_empty(),
            run.console,
        );
        boot(&self.qemu_binary, args, paths).await
    }
}

impl Runtime for QemuRuntime {
    fn keep_images(&self, listed: &HashSet<String>) -> Result<(), AgentError> {
        self.images.keep_only(listed)
    }

    async fn keep_branches(&self, listed: &HashSet<String>) -> Result<(), AgentError> {
        self.sandboxes.keep_branches(listed).await
    }

    fn branch_reports(&self) -> Vec<(String, BranchReport)> {
        self.sandboxes.branch_reports()
    }

    fn branch_unreported(&self, key: String, report: BranchReport) {
        self.sandboxes.branch_unreported(key, report);
    }

    async fn list(&self) -> Result<Vec<LocalVm>, AgentError> {
        // A restarted runner lost the proxies of the sandboxes it ran, so they go first.
        self.swept
            .get_or_try_init(|| async {
                self.sandboxes.sweep().await?;
                self.browsers.sweep().await
            })
            .await?;
        scan(&self.vm_dir)
    }

    async fn ensure(
        &self,
        run: &DesiredRun,
        images: &dyn ImageSource,
    ) -> Result<LocalVm, AgentError> {
        self.register(run)?;
        let started = self.start(run, images).await;
        // A start that failed before a VM existed has nothing to destroy, so the gates go here.
        if started.is_err() {
            self.release(&run.id);
        }
        started
    }

    async fn sync(&self, run: &DesiredRun, vm: &LocalVm) -> Result<(), AgentError> {
        self.register(run)?;
        let paths = self.paths(&vm.vm_id)?;
        self.attach(run, vm, &paths);
        prune_checkpoints(&paths, run.checkpoint.as_ref().map(|open| open.seq))?;
        // The gates are in step whatever QEMU answers; the next pass tries the pause again.
        if let Err(err) = hold(&paths, vm, run.suspended).await {
            tracing::warn!(run_id = vm.run_id, error = %err, "the vm was not paused or resumed");
        }
        Ok(())
    }

    async fn stop(&self, vm: &LocalVm) -> Result<(), AgentError> {
        self.release(&vm.run_id);
        self.stop_sandbox(&vm.run_id).await?;
        let paths = self.paths(&vm.vm_id)?;
        if find_pid(&vm.vm_id).is_some() {
            // A paused guest never sees the power button; one that stays paused is killed below.
            if qemu::status(&paths.qmp())
                .await
                .is_ok_and(|status| status == PAUSED)
            {
                let _ = qemu::qmp(&paths.qmp(), "cont").await;
            }
            let powered_down = qemu::qmp(&paths.qmp(), "system_powerdown").await.is_ok()
                && wait_gone(&vm.vm_id, POWERDOWN_TIMEOUT).await;
            if !powered_down {
                terminate(&vm.vm_id).await?;
            }
        }
        release_share(&paths).await?;
        audit::vm_stopped(&vm.vm_id, &vm.run_id);
        Ok(())
    }

    async fn collect(&self, run: &DesiredRun, vm: &LocalVm) -> Result<Diff, AgentError> {
        self.release(&vm.run_id);
        self.stop_sandbox(&vm.run_id).await?;
        let paths = self.paths(&vm.vm_id)?;
        if let Ok(raw) = fs::read(paths.diff()) {
            return serde_json::from_slice(&raw).map_err(runtime_error);
        }
        terminate(&vm.vm_id).await?;
        release_share(&paths).await?;
        let diff = match workspace_of(run)? {
            Some(workspace) if workspace.mode == WorkspaceMode::ReadWrite => {
                let upper = paths.upper();
                tokio::task::spawn_blocking(move || overlay::collect(&upper, &workspace.host))
                    .await
                    .map_err(runtime_error)??
            }
            _ => Diff::default(),
        };
        let staged = paths.dir.join("diff.json.tmp");
        match fs::remove_file(&staged) {
            Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
            _ => {}
        }
        write_private(&staged, &serde_json::to_vec(&diff).map_err(runtime_error)?)?;
        fs::rename(&staged, paths.diff())?;
        audit::workspace_collected(&vm.run_id, diff.entries.len(), diff.rejected());
        Ok(diff)
    }

    async fn merge(
        &self,
        run: &DesiredRun,
        vm: &LocalVm,
        decision: &Decision,
    ) -> Result<Outcome, AgentError> {
        let paths = self.paths(&vm.vm_id)?;
        let diff: Diff = serde_json::from_slice(&fs::read(paths.diff())?).map_err(runtime_error)?;
        let workspace = workspace_of(run)?
            .filter(|workspace| workspace.mode == WorkspaceMode::ReadWrite)
            .map(|workspace| workspace.host);
        let decision = decision.clone();
        let outcome = tokio::task::spawn_blocking(move || {
            overlay::merge::merge(
                &paths.upper(),
                workspace.as_deref(),
                &diff,
                &decision,
                &paths.merge(),
            )
        })
        .await
        .map_err(runtime_error)??;
        match &outcome {
            Outcome::Applied(report) => audit::merge_applied(
                &vm.run_id,
                report.applied.len(),
                report.backed_up.len(),
                report.exported.len(),
            ),
            Outcome::Conflict { conflicts } => audit::merge_conflict(&vm.run_id, conflicts.len()),
        }
        Ok(outcome)
    }

    async fn checkpoint(
        &self,
        run: &DesiredRun,
        vm: &LocalVm,
        seq: u64,
    ) -> Result<Option<Diff>, AgentError> {
        let paths = self.paths(&vm.vm_id)?;
        if let Ok(raw) = fs::read(paths.checkpoint_diff(seq)) {
            return serde_json::from_slice(&raw)
                .map(Some)
                .map_err(runtime_error);
        }
        let workspace = writable(run)?;
        let run_id = vm.run_id.clone();
        let done = self
            .job(&vm.run_id, seq, Step::Take, || {
                take_checkpoint(paths, workspace, run_id, seq)
            })
            .await?;
        Ok(done.map(|done| match done {
            Done::Taken(diff) => diff,
            Done::Applied(_) => unreachable!("a copy job answers with a diff"),
        }))
    }

    async fn merge_checkpoint(
        &self,
        run: &DesiredRun,
        vm: &LocalVm,
        seq: u64,
        decision: &Decision,
    ) -> Result<Option<Outcome>, AgentError> {
        let paths = self.paths(&vm.vm_id)?;
        let workspace = writable(run)?;
        let (run_id, decision) = (vm.run_id.clone(), decision.clone());
        let done = self
            .job(&vm.run_id, seq, Step::Apply, || {
                apply_checkpoint(paths, workspace, run_id, seq, decision)
            })
            .await?;
        Ok(done.map(|done| match done {
            Done::Applied(outcome) => outcome,
            Done::Taken(_) => unreachable!("a merge job answers with an outcome"),
        }))
    }

    async fn destroy(&self, vm: &LocalVm) -> Result<(), AgentError> {
        self.teardown(vm, true).await
    }

    fn revoke(&self) {
        let held: Vec<String> = self.gates.lock().expect("gates").keys().cloned().collect();
        for run_id in held {
            self.release(&run_id);
        }
    }
}

impl QemuRuntime {
    async fn start(
        &self,
        run: &DesiredRun,
        images: &dyn ImageSource,
    ) -> Result<LocalVm, AgentError> {
        if let Some(existing) = scan(&self.vm_dir)?
            .into_iter()
            .find(|vm| vm.run_id == run.id && vm.running)
        {
            self.attach(run, &existing, &self.paths(&existing.vm_id)?);
            return Ok(existing);
        }

        if !HARNESSES.contains(&run.spec.harness.as_str()) {
            return Err(AgentError::Runtime(format!(
                "run {} names a harness this runner does not know",
                run.id
            )));
        }
        let workspace = workspace_of(run)?;
        if workspace.is_some() {
            self.check_virtiofsd().await?;
        }
        let model_cid = if run.policies.get("model").is_some_and(Option::is_some) {
            check_vhost_vsock()?;
            Some(random_cid()?)
        } else {
            None
        };
        let a2a_cid = if model_cid.is_none() && serve_of(run).is_some() {
            check_vhost_vsock()?;
            Some(random_cid()?)
        } else {
            None
        };
        // Before the image download, like every other part of the Run that can be refused.
        let mounts = self.mounts_of(run)?;
        let digest = run.spec.image.digest.clone();
        self.images.fetch(images, &run.image_url, &digest).await?;
        let cache = self.images.clone();
        let base = tokio::task::spawn_blocking(move || cache.open_cached(&digest))
            .await
            .map_err(runtime_error)??;
        // QEMU reopens the verified descriptor through /proc, so it has to stay open until QEMU is up.
        let base_path = PathBuf::from(format!(
            "/proc/{}/fd/{}",
            std::process::id(),
            base.as_raw_fd()
        ));

        let vm = LocalVm {
            vm_id: format!("vm_{}", random_hex(16)?),
            run_id: run.id.clone(),
            running: true,
        };
        let paths = self.paths(&vm.vm_id)?;
        DirBuilder::new().mode(0o700).create(&paths.dir)?;
        let launched = self
            .launch(
                run,
                &vm.vm_id,
                &paths,
                &base_path,
                &Devices {
                    workspace: workspace.as_ref(),
                    model_cid,
                    a2a_cid,
                    mounts: &mounts,
                },
            )
            .await;
        drop(base);
        match launched {
            Ok(()) => {
                let granted = |kind: &str| run.policies.get(kind).is_some_and(Option::is_some);
                if granted("network") {
                    audit::network_policy_configured(&vm.run_id);
                }
                if granted("shell") {
                    audit::shell_policy_configured(&vm.run_id);
                }
                if granted("mcp") {
                    audit::mcp_policy_configured(&vm.run_id);
                }
                if granted("model") {
                    audit::model_policy_configured(&vm.run_id);
                }
                if granted("a2a") {
                    audit::a2a_policy_configured(&vm.run_id);
                }
                if let Some(workspace) = &workspace {
                    audit::workspace_shared(&vm.run_id, mode_name(workspace.mode));
                }
                audit::vm_created(&vm.vm_id, &vm.run_id);
                for name in mounts.keys() {
                    audit::secret_mounted(&vm.run_id, name);
                }
                self.attach(run, &vm, &paths);
                Ok(vm)
            }
            Err(err) => {
                if let Err(cleanup) = self.teardown(&vm, false).await {
                    tracing::error!(error = %cleanup, vm_id = %vm.vm_id, "cleanup after a failed start failed");
                }
                Err(err)
            }
        }
    }

    /// The secrets to mount: those the API gives a path and the Run's own policy lets it read,
    /// and the token of its subscription.
    fn mounts_of(&self, run: &DesiredRun) -> Result<BTreeMap<String, String>, AgentError> {
        let Some(gates) = self.gates(&run.id) else {
            return Ok(BTreeMap::new());
        };
        let subscription = subscription_token(run);
        let mut mounts = run.mounts.clone();
        mounts.retain(|name, _| gates.mcp.mountable(name) || subscription == Some(name.as_str()));
        secrets::check(&mounts)?;
        Ok(mounts)
    }

    async fn stop_sandbox(&self, run_id: &str) -> Result<(), AgentError> {
        self.browsers.stop(run_id).await?;
        self.sandboxes.stop(run_id).await
    }

    /// Stops everything the VM holds; `keep_changes` archives an upper disk instead of deleting it.
    /// Starts the step of a checkpoint unless it already runs, and answers once it has finished.
    /// A job of another checkpoint or step is dropped; a merge already started runs to its end.
    async fn job<F, Fut>(
        &self,
        run_id: &str,
        seq: u64,
        step: Step,
        start: F,
    ) -> Result<Option<Done>, AgentError>
    where
        F: FnOnce() -> Fut,
        Fut: Future<Output = Result<Done, AgentError>> + Send + 'static,
    {
        let mut handle = {
            let mut jobs = self.checkpoints.lock().expect("checkpoints");
            match jobs.remove(run_id) {
                Some(job) if job.seq == seq && job.step == step && job.handle.is_finished() => {
                    job.handle
                }
                Some(job)
                    if !job.handle.is_finished()
                        && (job.step == Step::Apply || (job.seq, job.step) == (seq, step)) =>
                {
                    jobs.insert(run_id.to_owned(), job);
                    return Ok(None);
                }
                stale => {
                    if let Some(job) = stale {
                        job.handle.abort();
                    }
                    tokio::spawn(start())
                }
            }
        };
        match tokio::time::timeout(CHECKPOINT_WAIT, &mut handle).await {
            Ok(done) => done.map_err(runtime_error)?.map(Some),
            Err(_) => {
                let job = CheckpointJob { seq, step, handle };
                self.checkpoints
                    .lock()
                    .expect("checkpoints")
                    .insert(run_id.to_owned(), job);
                Ok(None)
            }
        }
    }

    /// Ends the copy a checkpoint is taking of the Run's disk; the guest thaws when its port closes.
    fn drop_copy(&self, run_id: &str) {
        let mut jobs = self.checkpoints.lock().expect("checkpoints");
        if jobs.get(run_id).is_some_and(|job| job.step == Step::Take) {
            if let Some(job) = jobs.remove(run_id) {
                job.handle.abort();
            }
        }
    }

    fn applying(&self, run_id: &str) -> bool {
        self.checkpoints
            .lock()
            .expect("checkpoints")
            .get(run_id)
            .is_some_and(|job| job.step == Step::Apply && !job.handle.is_finished())
    }

    async fn teardown(&self, vm: &LocalVm, keep_changes: bool) -> Result<(), AgentError> {
        if self.applying(&vm.run_id) {
            return Err(AgentError::Runtime(format!(
                "run {} is still applying a checkpoint",
                vm.run_id
            )));
        }
        // First, so a VM that cannot be killed or removed is left with nothing to ask for.
        self.release(&vm.run_id);
        self.stop_sandbox(&vm.run_id).await?;
        let paths = self.paths(&vm.vm_id)?;
        terminate(&vm.vm_id).await?;
        release_share(&paths).await?;
        if keep_changes && paths.upper().exists() {
            self.archive(&paths)?;
            audit::changes_archived(&vm.vm_id, &vm.run_id);
        }
        match fs::remove_dir_all(&paths.dir) {
            Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
            _ => {}
        }
        audit::vm_destroyed(&vm.vm_id, &vm.run_id);
        Ok(())
    }
}

async fn take_checkpoint(
    paths: VmPaths,
    workspace: PathBuf,
    run_id: String,
    seq: u64,
) -> Result<Done, AgentError> {
    let dir = paths.checkpoint(seq);
    // A copy a stopped runner left halfway is taken again from the start.
    match fs::remove_dir_all(&dir) {
        Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
        _ => {}
    }
    prepare_private_dir(&paths.checkpoints())?;
    DirBuilder::new().mode(0o700).create(&dir)?;
    checkpoint::snapshot(&paths, &run_id, seq).await?;
    let upper = paths.checkpoint_upper(seq);
    let diff = tokio::task::spawn_blocking(move || overlay::collect(&upper, &workspace))
        .await
        .map_err(|err| checkpoint::failed(COLLECTION_FAILED, err))?
        .map_err(|err| checkpoint::failed(COLLECTION_FAILED, err))?;
    let staged = dir.join("diff.json.tmp");
    write_private(&staged, &serde_json::to_vec(&diff).map_err(runtime_error)?)?;
    fs::rename(&staged, paths.checkpoint_diff(seq))?;
    audit::checkpoint_collected(&run_id, seq, diff.entries.len(), diff.rejected());
    Ok(Done::Taken(diff))
}

async fn apply_checkpoint(
    paths: VmPaths,
    workspace: PathBuf,
    run_id: String,
    seq: u64,
    decision: Decision,
) -> Result<Done, AgentError> {
    let raw = fs::read(paths.checkpoint_diff(seq))
        .map_err(|err| checkpoint::failed(MERGE_FAILED, err))?;
    let diff: Diff =
        serde_json::from_slice(&raw).map_err(|err| checkpoint::failed(MERGE_FAILED, err))?;
    let outcome = tokio::task::spawn_blocking(move || {
        overlay::merge::merge(
            &paths.checkpoint_upper(seq),
            Some(&workspace),
            &diff,
            &decision,
            &paths.checkpoint_merge(seq),
        )
    })
    .await
    .map_err(|err| checkpoint::failed(MERGE_FAILED, err))?
    .map_err(|err| checkpoint::failed(MERGE_FAILED, err))?;
    match &outcome {
        Outcome::Applied(report) => audit::checkpoint_applied(
            &run_id,
            seq,
            report.applied.len(),
            report.backed_up.len(),
            report.exported.len(),
        ),
        Outcome::Conflict { conflicts } => {
            audit::checkpoint_conflict(&run_id, seq, conflicts.len());
        }
    }
    Ok(Done::Applied(outcome))
}

/// Pauses the VM of a suspended Run and resumes it once the Run is not; a VM QEMU stopped on
/// its own, after an I/O error say, is left as it is.
pub async fn hold(paths: &VmPaths, vm: &LocalVm, suspended: bool) -> Result<(), AgentError> {
    let qmp = paths.qmp();
    match (suspended, qemu::status(&qmp).await?.as_str()) {
        (true, RUNNING) => {
            qemu::qmp(&qmp, "stop").await?;
            audit::vm_suspended(&vm.vm_id, &vm.run_id);
        }
        (false, PAUSED) => {
            qemu::qmp(&qmp, "cont").await?;
            audit::vm_resumed(&vm.vm_id, &vm.run_id);
            let now = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map_or(0, |since| since.as_secs());
            if let Err(err) = control::clock(&paths.control(), now).await {
                tracing::warn!(run_id = vm.run_id, error = %err, "the guest was not told the time");
            }
        }
        _ => {}
    }
    Ok(())
}

pub fn is_vm_id(value: &str) -> bool {
    value.strip_prefix("vm_").is_some_and(|hex| {
        hex.len() == 32 && hex.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    })
}

/// Every VM directory, whether its QEMU is still alive or not; dead ones are the reconciler's to clean.
pub fn scan(vm_dir: &Path) -> Result<Vec<LocalVm>, AgentError> {
    let processes = qemu_processes();
    let mut vms = Vec::new();
    for entry in fs::read_dir(vm_dir)? {
        let entry = entry?;
        let name = entry.file_name();
        let Some(vm_id) = name.to_str().filter(|name| is_vm_id(name)) else {
            continue;
        };
        if !entry.file_type()?.is_dir() {
            continue;
        }
        let run_id = read_meta(&entry.path())
            .filter(|meta| meta.vm_id == vm_id)
            .map(|meta| meta.run_id)
            .unwrap_or_default();
        vms.push(LocalVm {
            vm_id: vm_id.to_owned(),
            run_id,
            running: processes.contains_key(vm_id),
        });
    }
    vms.sort_by(|a, b| a.vm_id.cmp(&b.vm_id));
    Ok(vms)
}

/// The pid and argv of every process running as the agent's own user.
pub(crate) fn own_processes() -> Vec<(i32, Vec<Vec<u8>>)> {
    let mut found = Vec::new();
    let Ok(own_uid) = fs::metadata("/proc/self").map(|meta| meta.uid()) else {
        return found;
    };
    let Ok(entries) = fs::read_dir("/proc") else {
        return found;
    };
    for entry in entries.flatten() {
        let Some(pid) = entry
            .file_name()
            .to_str()
            .and_then(|name| name.parse::<i32>().ok())
        else {
            continue;
        };
        if entry.metadata().map(|meta| meta.uid()).ok() != Some(own_uid) {
            continue;
        }
        let Ok(cmdline) = fs::read(entry.path().join("cmdline")) else {
            continue;
        };
        let args = cmdline
            .split(|byte| *byte == 0)
            .map(<[u8]>::to_vec)
            .collect();
        found.push((pid, args));
    }
    found
}

// Matching the -name argument of our own processes survives pid reuse and agent restarts alike.
fn qemu_processes() -> HashMap<String, i32> {
    let mut found = HashMap::new();
    for (pid, args) in own_processes() {
        let vm_id = args
            .windows(2)
            .filter(|pair| pair[0] == b"-name")
            .filter_map(|pair| std::str::from_utf8(&pair[1]).ok())
            .filter_map(|name| name.strip_prefix(PROCESS_PREFIX))
            .find(|vm_id| is_vm_id(vm_id));
        if let Some(vm_id) = vm_id {
            found.insert(vm_id.to_owned(), pid);
        }
    }
    found
}

/// Waits until the server of a share has opened the socket QEMU connects to.
pub(crate) async fn listening(
    what: &str,
    child: &mut Child,
    socket: &Path,
    log: &Path,
) -> Result<(), AgentError> {
    let deadline = Instant::now() + READY_TIMEOUT;
    loop {
        if let Some(status) = child.try_wait()? {
            return Err(AgentError::Runtime(format!(
                "{what} exited with {status}, see {}",
                log.display()
            )));
        }
        if socket.exists() {
            return Ok(());
        }
        if Instant::now() >= deadline {
            return Err(AgentError::Runtime(format!(
                "{what} did not open its socket in time"
            )));
        }
        tokio::time::sleep(POLL_INTERVAL).await;
    }
}

// The servers of both shares. The namespace sandbox of virtiofsd forks, so one share can be more
// than one process with the same argv.
fn share_pids(paths: &VmPaths) -> Vec<i32> {
    let mut workspace = b"--socket-path=".to_vec();
    workspace.extend_from_slice(paths.fs_socket().as_os_str().as_bytes());
    let secrets = paths.secrets_socket().into_os_string().into_encoded_bytes();
    own_processes()
        .into_iter()
        .filter(|(_, args)| args.contains(&workspace) || args.contains(&secrets))
        .map(|(pid, _)| pid)
        .collect()
}

pub(crate) async fn release_share(paths: &VmPaths) -> Result<(), AgentError> {
    for pid in share_pids(paths) {
        match kill(Pid::from_raw(pid), Signal::SIGKILL) {
            Ok(()) | Err(Errno::ESRCH) => {}
            Err(err) => {
                return Err(AgentError::Runtime(format!(
                    "cannot kill the share server {pid}: {err}"
                )))
            }
        }
    }
    let deadline = Instant::now() + KILL_TIMEOUT;
    while !share_pids(paths).is_empty() {
        if Instant::now() >= deadline {
            return Err(AgentError::Runtime(
                "a share server survived SIGKILL".into(),
            ));
        }
        tokio::time::sleep(POLL_INTERVAL).await;
    }
    Ok(())
}

fn find_pid(vm_id: &str) -> Option<i32> {
    qemu_processes().remove(vm_id)
}

async fn wait_gone(vm_id: &str, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while find_pid(vm_id).is_some() {
        if Instant::now() >= deadline {
            return false;
        }
        tokio::time::sleep(POLL_INTERVAL).await;
    }
    true
}

/// Kills a VM the runner will not let run on; the reconciler then finds it lost.
pub async fn kill_vm(vm_id: &str) -> Result<(), AgentError> {
    terminate(vm_id).await
}

async fn terminate(vm_id: &str) -> Result<(), AgentError> {
    let Some(pid) = find_pid(vm_id) else {
        return Ok(());
    };
    match kill(Pid::from_raw(pid), Signal::SIGKILL) {
        Ok(()) | Err(Errno::ESRCH) => {}
        Err(err) => {
            return Err(AgentError::Runtime(format!(
                "cannot kill qemu {pid} of {vm_id}: {err}"
            )))
        }
    }
    if wait_gone(vm_id, KILL_TIMEOUT).await {
        Ok(())
    } else {
        Err(AgentError::Runtime(format!(
            "qemu of {vm_id} survived SIGKILL"
        )))
    }
}

/// The host workspace of a Run that writes, which a checkpoint compares and merges against.
fn writable(run: &DesiredRun) -> Result<PathBuf, AgentError> {
    workspace_of(run)
        .map_err(|err| checkpoint::failed(SNAPSHOT_FAILED, err))?
        .filter(|workspace| workspace.mode == WorkspaceMode::ReadWrite)
        .map(|workspace| workspace.host)
        .ok_or_else(|| checkpoint::failed(SNAPSHOT_FAILED, "the run has no writable workspace"))
}

/// Drops the copies of every checkpoint but the open one; their diffs and merge records stay.
fn prune_checkpoints(paths: &VmPaths, open: Option<u64>) -> Result<(), AgentError> {
    let entries = match fs::read_dir(paths.checkpoints()) {
        Ok(entries) => entries,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(()),
        Err(err) => return Err(err.into()),
    };
    for entry in entries {
        let seq = entry?
            .file_name()
            .to_str()
            .and_then(|name| name.parse::<u64>().ok());
        let Some(seq) = seq.filter(|seq| Some(*seq) != open) else {
            continue;
        };
        match fs::remove_file(paths.checkpoint_upper(seq)) {
            Err(err) if err.kind() != ErrorKind::NotFound => return Err(err.into()),
            _ => {}
        }
    }
    Ok(())
}

fn workspace_of(run: &DesiredRun) -> Result<Option<Workspace>, AgentError> {
    let Some(document) = run.policies.get("mount").and_then(Option::as_ref) else {
        return Ok(None);
    };
    let refuse = |reason: String| AgentError::Runtime(format!("invalid mount policy: {reason}"));
    let doc: MountDoc =
        serde_json::from_value(document.clone()).map_err(|err| refuse(unparsed(&err).into()))?;
    let Some(entry) = doc
        .mounts
        .into_iter()
        .find(|entry| entry.guest_path == doc.workdir)
    else {
        return Ok(None);
    };
    let mode = match entry.mode.as_str() {
        "rw" => WorkspaceMode::ReadWrite,
        "ro" => WorkspaceMode::ReadOnly,
        other => return Err(refuse(format!("unknown workspace mode {other:?}"))),
    };
    let host = PathBuf::from(&entry.host_path);
    // A symlink anywhere on the path would share a directory the policy never named.
    match fs::canonicalize(&host) {
        Ok(canonical) if canonical == host && canonical.is_dir() => Ok(Some(Workspace {
            host: canonical,
            guest: entry.guest_path,
            mode,
        })),
        _ => Err(refuse(format!(
            "workspace {} is not a directory reached without symlinks",
            host.display()
        ))),
    }
}

/// The models of the Run and the API each speaks to the guest, in the order of the policy,
/// with the start model of the Run's agent first: each agent starts on the first it can use.
/// What the guest's naos-a2ad is told when the Run's a2a policy serves its agent to other Runs.
fn serve_of(run: &DesiredRun) -> Option<Value> {
    let serve = run.policies.get("a2a")?.as_ref()?.get("serve")?;
    Some(json!({
        "max_tasks": serve["max_tasks"],
        "task_timeout_seconds": serve["task_timeout_seconds"],
    }))
}

fn models_of(run: &DesiredRun) -> Vec<Value> {
    let policy = run.policies.get("model").and_then(Option::as_ref);
    let providers = policy
        .and_then(|policy| policy.get("providers")?.as_array())
        .into_iter()
        .flatten();
    let mut models = Vec::new();
    for provider in providers {
        // The gateway serves a gemini provider in the OpenAI format and in Google's own API.
        let (api, gemini) = match provider.get("api").and_then(Value::as_str) {
            Some("gemini") => ("openai", true),
            Some(api) => (api, false),
            None => continue,
        };
        let names = provider.get("models").and_then(Value::as_array);
        for name in names.into_iter().flatten().filter_map(Value::as_str) {
            let mut model = json!({"api": api, "name": name});
            if gemini {
                model["gemini"] = json!(true);
            }
            models.push(model);
        }
    }
    if let Some(first) = start_of(run, &models)
        .and_then(|start| models.iter().position(|model| model["name"] == start))
    {
        let model = models.remove(first);
        models.insert(0, model);
    }
    models
}

/// The model the Run's agent starts on: the one the policy names when the agent speaks it,
/// else the first the agent speaks, so it never starts on a model the gateway refuses.
fn start_of(run: &DesiredRun, models: &[Value]) -> Option<String> {
    let named = run
        .policies
        .get("model")
        .and_then(Option::as_ref)
        .and_then(|policy| policy.get("start")?.get(&run.spec.harness)?.as_str());
    let spoken: Vec<&Value> = models
        .iter()
        .filter(|model| speaks(&run.spec.harness, model))
        .collect();
    spoken
        .iter()
        .find(|model| named.is_some_and(|name| model["name"] == name))
        .or(spoken.first())
        .and_then(|model| model["name"].as_str())
        .map(str::to_owned)
}

fn speaks(harness: &str, model: &Value) -> bool {
    let gemini = model.get("gemini") == Some(&json!(true));
    match harness {
        "claude" => model["api"] == "anthropic",
        "codex" => model["api"] == "openai" && !gemini,
        "gemini" => gemini,
        _ => true,
    }
}

/// The secret of the subscription in the Run's model policy; the API takes it on claude alone.
fn subscription_token(run: &DesiredRun) -> Option<&str> {
    let policy = run.policies.get("model").and_then(Option::as_ref)?;
    let providers = policy.get("providers")?.as_array()?;
    providers
        .iter()
        .find(|provider| provider.get("subscription") == Some(&json!(true)))?
        .get("credential")?
        .as_str()
}

/// Where Claude Code finds the token of its subscription: the mount of the provider's credential.
fn subscription_of<'a>(run: &DesiredRun, mounts: &'a BTreeMap<String, String>) -> Option<&'a str> {
    mounts.get(subscription_token(run)?).map(String::as_str)
}

fn mode_name(mode: WorkspaceMode) -> &'static str {
    match mode {
        WorkspaceMode::ReadOnly => "ro",
        WorkspaceMode::ReadWrite => "rw",
    }
}

pub(crate) fn check_vhost_vsock() -> Result<(), AgentError> {
    OpenOptions::new()
        .read(true)
        .write(true)
        .open(VHOST_VSOCK)
        .map(drop)
        .map_err(|err| {
            AgentError::Runtime(format!(
                "a model policy, a sandbox or a served agent needs read and write access to {VHOST_VSOCK} ({err}), \
                 see docs/host/vhost-vsock.md"
            ))
        })
}

pub(crate) fn random_cid() -> Result<u32, AgentError> {
    let raw = u32::from_str_radix(&random_hex(4)?, 16).map_err(runtime_error)?;
    Ok(CID_FIRST + raw % (CID_LAST - CID_FIRST))
}

/// Where the collected changes of `run_id` lie, in its VM directory or under `archive/`, with
/// the workspace they were collected against.
pub fn changes_of(vm_dir: &Path, run_id: &str) -> Option<(VmPaths, Option<PathBuf>)> {
    let live = fs::read_dir(vm_dir).ok()?;
    let archived = fs::read_dir(vm_dir.join(ARCHIVE_DIR)).into_iter().flatten();
    live.chain(archived)
        .flatten()
        .filter(|entry| entry.file_name().to_str().is_some_and(is_vm_id))
        .find_map(|entry| {
            let meta = read_meta(&entry.path())?;
            let paths = VmPaths::new(entry.path());
            (meta.run_id == run_id && paths.diff().is_file()).then_some((paths, meta.workspace))
        })
}

/// Where one checkpoint of `run_id` lies, in its VM directory or under `archive/`, with the
/// workspace it was collected against.
pub fn checkpoint_of(vm_dir: &Path, run_id: &str, seq: u64) -> Option<(VmPaths, Option<PathBuf>)> {
    let live = fs::read_dir(vm_dir).ok()?;
    let archived = fs::read_dir(vm_dir.join(ARCHIVE_DIR)).into_iter().flatten();
    live.chain(archived)
        .flatten()
        .filter(|entry| entry.file_name().to_str().is_some_and(is_vm_id))
        .find_map(|entry| {
            let meta = read_meta(&entry.path())?;
            let paths = VmPaths::new(entry.path());
            (meta.run_id == run_id && paths.checkpoint_diff(seq).is_file())
                .then_some((paths, meta.workspace))
        })
}

fn read_meta(dir: &Path) -> Option<VmMeta> {
    let raw = fs::read(VmPaths::new(dir.to_path_buf()).meta()).ok()?;
    serde_json::from_slice(&raw).ok()
}

pub(crate) fn write_private(path: &Path, body: &[u8]) -> Result<(), AgentError> {
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(PRIVATE_MODE)
        .open(path)?;
    file.write_all(body)?;
    Ok(())
}

// A backing or data file named inside the image header would make QEMU open a host path of its
// choosing.
pub(crate) fn base_size(info: &Value) -> Result<u64, AgentError> {
    if info.get("backing-filename").is_some() || info.get("full-backing-filename").is_some() {
        return Err(AgentError::Image(
            "base image must not reference a backing file".into(),
        ));
    }
    if info.pointer("/format-specific/data/data-file").is_some() {
        return Err(AgentError::Image(
            "base image must not reference a data file".into(),
        ));
    }
    info.get("virtual-size")
        .and_then(Value::as_u64)
        .ok_or_else(|| AgentError::Image("qemu-img did not report the image size".into()))
}

pub(crate) async fn run_qemu_img(binary: &Path, args: &[&OsStr]) -> Result<Vec<u8>, AgentError> {
    let output = Command::new(binary)
        .args(args)
        .stdin(Stdio::null())
        .output()
        .await?;
    if !output.status.success() {
        let command = args
            .first()
            .map_or_else(String::new, |arg| arg.to_string_lossy().into());
        return Err(AgentError::Runtime(format!(
            "qemu-img {command} failed: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        )));
    }
    Ok(output.stdout)
}

pub(crate) async fn virtual_size(qemu_img: &Path, base: &Path) -> Result<u64, AgentError> {
    let stdout = run_qemu_img(
        qemu_img,
        &[
            OsStr::new("info"),
            OsStr::new("-f"),
            OsStr::new("qcow2"),
            OsStr::new("--output=json"),
            base.as_os_str(),
        ],
    )
    .await?;
    let info: Value = serde_json::from_slice(&stdout).map_err(runtime_error)?;
    base_size(&info)
}

/// Starts virtiofsd over the workspace; the host refuses every write, whatever the guest mounts.
pub(crate) async fn share_dir(
    virtiofsd: &Path,
    host: &Path,
    paths: &VmPaths,
) -> Result<(), AgentError> {
    // Checked when the policy was read, before the image download; checked again here.
    if !fs::canonicalize(host).is_ok_and(|canonical| canonical == host && canonical.is_dir()) {
        return Err(AgentError::Runtime(
            "the workspace changed before it was shared".into(),
        ));
    }
    let own = fs::metadata("/proc/self")?;
    let flag = |name: &str, value: &Path| {
        let mut arg = OsString::from(name);
        arg.push(value);
        arg
    };
    let log = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(PRIVATE_MODE)
        .open(paths.virtiofsd_log())?;
    let mut child = Command::new(virtiofsd)
        .arg(flag("--socket-path=", &paths.fs_socket()))
        .arg(flag("--shared-dir=", host))
        .args(["--readonly", "--sandbox=namespace", "--cache=never"])
        .arg(format!("--uid-map=:{GUEST_ID}:{}:1:", own.uid()))
        .arg(format!("--gid-map=:{GUEST_ID}:{}:1:", own.gid()))
        .current_dir(&paths.dir)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::from(log))
        .process_group(0)
        .spawn()?;
    listening(
        "virtiofsd",
        &mut child,
        &paths.fs_socket(),
        &paths.virtiofsd_log(),
    )
    .await
}

/// Starts QEMU and waits until its monitor answers.
pub(crate) async fn boot(
    qemu: &Path,
    args: Vec<OsString>,
    paths: &VmPaths,
) -> Result<(), AgentError> {
    let log = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(PRIVATE_MODE)
        .open(paths.qemu_log())?;
    let mut child = Command::new(qemu)
        .args(args)
        .current_dir(&paths.dir)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::from(log))
        .process_group(0)
        .spawn()?;
    let deadline = Instant::now() + READY_TIMEOUT;
    loop {
        if let Some(status) = child.try_wait()? {
            // The log goes with a build directory, so its end travels in the error.
            let log = std::fs::read_to_string(paths.qemu_log()).unwrap_or_default();
            let start = log.trim_end().rfind('\n').map_or(0, |at| at + 1);
            return Err(AgentError::Runtime(format!(
                "qemu exited with {status}: {}",
                log.trim_end()[start..]
                    .chars()
                    .take(400)
                    .collect::<String>()
            )));
        }
        if qemu::qmp(&paths.qmp(), "query-status").await.is_ok() {
            return Ok(());
        }
        if Instant::now() >= deadline {
            return Err(AgentError::Runtime(
                "qemu did not answer on its monitor in time".into(),
            ));
        }
        tokio::time::sleep(POLL_INTERVAL).await;
    }
}

pub(crate) fn runtime_error(err: impl Display) -> AgentError {
    AgentError::Runtime(err.to_string())
}

#[cfg(test)]
mod tests;
