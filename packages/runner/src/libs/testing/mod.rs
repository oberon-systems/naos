use std::collections::{BTreeMap, HashSet, VecDeque};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::Value;
use sha2::{Digest, Sha256};
use tokio::io::{duplex, AsyncReadExt, AsyncWriteExt, DuplexStream};

use crate::libs::api::{
    Api, Beat, BranchReport, CheckpointFailure, Console, ConsoleReply, DesiredRun, DesiredState,
    DiffReport, EventsReply, HeartbeatReply, ImageRef, IssuedToken, LeaseGrant, LeaseReport,
    MergeReport, Registration, RunSpec, RunStatus, RuntimeSpec, Transition,
};
use crate::libs::audit::Event;
use crate::libs::credentials::Credentials;
use crate::libs::error::AgentError;
use crate::libs::ids::hex;
use crate::libs::image::{BoxFuture, ImageSource};
use crate::libs::overlay::merge::{Decision, Outcome, Report};
use crate::libs::overlay::Diff;
use crate::libs::placement::Placement;
use crate::libs::runtime::{LocalVm, Runtime};
use crate::libs::sandbox::client::Dial;

pub const LEASE_ID: &str = "lease_alpha";

/// An ext4 disk built without root: `mkfs.ext4`, then `debugfs -w` runs `script` from `dir`.
pub fn ext4_image(dir: &Path, name: &str, script: &str) -> PathBuf {
    ext4_image_with(dir, name, &[], script)
}

pub fn ext4_image_with(dir: &Path, name: &str, options: &[&str], script: &str) -> PathBuf {
    let image = dir.join(name);
    std::fs::File::create(&image)
        .and_then(|file| file.set_len(32 * 1024 * 1024))
        .expect("image");
    let mkfs = Command::new(e2fs_tool("mkfs.ext4"))
        .args(["-q", "-F"])
        .args(options)
        .arg(&image)
        .output()
        .expect("mkfs.ext4");
    assert!(
        mkfs.status.success(),
        "{}",
        String::from_utf8_lossy(&mkfs.stderr)
    );
    let commands = dir.join(format!("{name}.debugfs"));
    std::fs::write(&commands, script).expect("script");
    let debugfs = Command::new(e2fs_tool("debugfs"))
        .arg("-w")
        .arg(&image)
        .arg("-f")
        .arg(&commands)
        .current_dir(dir)
        .output()
        .expect("debugfs");
    let errors: Vec<_> = String::from_utf8_lossy(&debugfs.stderr)
        .lines()
        .filter(|line| !line.starts_with("debugfs "))
        .map(str::to_owned)
        .collect();
    assert!(debugfs.status.success() && errors.is_empty(), "{errors:?}");
    image
}

pub fn e2fs_tool(name: &str) -> PathBuf {
    ["/usr/sbin", "/sbin", "/usr/bin", "/bin"]
        .iter()
        .map(|dir| Path::new(dir).join(name))
        .find(|path| path.exists())
        .unwrap_or_else(|| panic!("{name} from e2fsprogs is needed by this test"))
}

pub fn digest_of(bytes: &[u8]) -> String {
    format!("sha256:{}", hex(&Sha256::digest(bytes)))
}

pub fn spec() -> RunSpec {
    RunSpec {
        harness: "goose".into(),
        image: ImageRef {
            id: "image_alpha".into(),
            digest: format!("sha256:{}", "a".repeat(64)),
        },
        runtime: RuntimeSpec {
            cpu: 1,
            memory_mib: 512,
            disk_gib: 1,
        },
    }
}

pub fn desired_run(id: &str, status: RunStatus) -> DesiredRun {
    DesiredRun {
        id: id.into(),
        status,
        spec: spec(),
        image_url: "https://images.example.com/naos-agents-1.0.0.qcow2".into(),
        console: Console::TtyS0,
        policies: BTreeMap::new(),
        credentials: BTreeMap::new(),
        secrets: BTreeMap::new(),
        mounts: BTreeMap::new(),
        merge: None,
        checkpoint: None,
        grants: Vec::new(),
        suspended: false,
        sandbox: None,
        browser: None,
        a2a_tasks: Vec::new(),
    }
}

pub fn desired(runs: Vec<DesiredRun>) -> DesiredState {
    DesiredState {
        lease_id: LEASE_ID.into(),
        runs,
        images: None,
        branches: None,
    }
}

pub fn vm(run_id: &str) -> LocalVm {
    LocalVm {
        vm_id: format!("vm_{run_id}"),
        run_id: run_id.into(),
        running: true,
    }
}

pub fn dead_vm(run_id: &str) -> LocalVm {
    LocalVm {
        running: false,
        ..vm(run_id)
    }
}

#[derive(Default)]
pub struct FakeApi {
    lease_ttl: Mutex<Option<u64>>,
    conflicts: Mutex<HashSet<(String, RunStatus)>>,
    transitions: Mutex<Vec<(String, RunStatus, RunStatus)>>,
    diffs: Mutex<Vec<(String, usize)>>,
    merges: Mutex<Vec<(String, Outcome)>>,
    capacities: Mutex<Vec<u32>>,
    placements: Mutex<Vec<Placement>>,
    desired: Mutex<Option<DesiredState>>,
    rotated_token: Mutex<Option<String>>,
    reject_heartbeats: AtomicUsize,
    accept_heartbeats: Mutex<Option<usize>>,
    lose_heartbeats: Mutex<Option<(usize, Duration)>>,
    events: Mutex<Vec<Event>>,
    events_down: AtomicBool,
    consoles: Mutex<BTreeMap<String, Vec<u8>>>,
    console_limit: Mutex<Option<usize>>,
    console_size: Mutex<Option<(u16, u16)>>,
    checkpoints: Mutex<Vec<(String, u64, String)>>,
    branches: Mutex<Vec<(String, BranchReport)>>,
    branches_down: AtomicBool,
    pub registrations: AtomicUsize,
}

impl FakeApi {
    pub fn branch_reports(&self) -> Vec<(String, BranchReport)> {
        lock(&self.branches).clone()
    }

    pub fn branches_down(&self, down: bool) {
        self.branches_down.store(down, Ordering::SeqCst);
    }

    pub fn credentials(&self) -> Credentials {
        Credentials {
            runner_id: "rnr_alpha".into(),
            token: "token-alpha".into(),
        }
    }

    pub fn grant_lease_ttl(&self, seconds: u64) {
        *lock(&self.lease_ttl) = Some(seconds);
    }

    fn lease(&self) -> LeaseGrant {
        LeaseGrant {
            ttl_seconds: lock(&self.lease_ttl).unwrap_or(60),
        }
    }

    pub fn conflict_on(&self, run_id: &str, target: RunStatus) {
        lock(&self.conflicts).insert((run_id.into(), target));
    }

    pub fn serve(&self, state: DesiredState) {
        *lock(&self.desired) = Some(state);
    }

    pub fn rotate_to(&self, token: &str) {
        *lock(&self.rotated_token) = Some(token.into());
    }

    pub fn reject_heartbeats_after(&self, accepted: usize) {
        *lock(&self.accept_heartbeats) = Some(accepted);
    }

    /// After `accepted` heartbeats, each one hangs for `delay` and then fails on transport.
    pub fn lose_heartbeats_after(&self, accepted: usize, delay: Duration) {
        *lock(&self.lose_heartbeats) = Some((accepted, delay));
    }

    pub fn reject_next_heartbeats(&self, count: usize) {
        self.reject_heartbeats.store(count, Ordering::SeqCst);
    }

    pub fn transitions(&self) -> Vec<(String, RunStatus, RunStatus)> {
        lock(&self.transitions).clone()
    }

    pub fn diffs(&self) -> Vec<(String, usize)> {
        lock(&self.diffs).clone()
    }

    pub fn merges(&self) -> Vec<(String, Outcome)> {
        lock(&self.merges).clone()
    }

    /// Every checkpoint report in order: the run, the checkpoint and what was said.
    pub fn checkpoints(&self) -> Vec<(String, u64, String)> {
        lock(&self.checkpoints).clone()
    }

    fn checkpoint_said(&self, run_id: &str, seq: u64, said: String) {
        lock(&self.checkpoints).push((run_id.into(), seq, said));
    }

    pub fn console(&self, run_id: &str) -> Vec<u8> {
        lock(&self.consoles)
            .get(run_id)
            .cloned()
            .unwrap_or_default()
    }

    pub fn hold_console(&self, run_id: &str, data: &[u8]) {
        lock(&self.consoles).insert(run_id.into(), data.to_vec());
    }

    pub fn limit_console(&self, bytes: usize) {
        *lock(&self.console_limit) = Some(bytes);
    }

    pub fn want_console_size(&self, cols: u16, rows: u16) {
        *lock(&self.console_size) = Some((cols, rows));
    }

    pub fn capacities(&self) -> Vec<u32> {
        lock(&self.capacities).clone()
    }

    pub fn placements(&self) -> Vec<Placement> {
        lock(&self.placements).clone()
    }

    pub fn events(&self) -> Vec<Event> {
        lock(&self.events).clone()
    }

    pub fn fail_events(&self, down: bool) {
        self.events_down.store(down, Ordering::SeqCst);
    }
}

impl Api for FakeApi {
    async fn register(&self, _: &str, _: &Placement, _: &str) -> Result<Registration, AgentError> {
        let count = self.registrations.fetch_add(1, Ordering::SeqCst) + 1;
        Ok(Registration {
            runner_id: "rnr_alpha".into(),
            token: IssuedToken {
                value: format!("token-{count}"),
            },
            lease: self.lease(),
        })
    }

    async fn heartbeat(
        &self,
        _: &Credentials,
        beat: &Beat<'_>,
    ) -> Result<HeartbeatReply, AgentError> {
        lock(&self.capacities).push(beat.capacity);
        lock(&self.placements).push(beat.placement.clone());
        if lock(&self.accept_heartbeats).is_some_and(|n| lock(&self.capacities).len() > n) {
            return Err(AgentError::Unauthorized);
        }
        let lost = *lock(&self.lose_heartbeats);
        if let Some((accepted, delay)) = lost {
            if lock(&self.capacities).len() > accepted {
                tokio::time::sleep(delay).await;
                return Err(AgentError::Transport("api unavailable".into()));
            }
        }
        let rejects = &self.reject_heartbeats;
        let mut left = rejects.load(Ordering::SeqCst);
        let rejected = loop {
            if left == 0 {
                break false;
            }
            match rejects.compare_exchange(left, left - 1, Ordering::SeqCst, Ordering::SeqCst) {
                Ok(_) => break true,
                Err(seen) => left = seen,
            }
        };
        if rejected {
            return Err(AgentError::Unauthorized);
        }
        Ok(HeartbeatReply {
            lease: self.lease(),
            token: lock(&self.rotated_token)
                .take()
                .map(|value| IssuedToken { value }),
            direct_console: None,
        })
    }

    async fn desired(&self, _: &Credentials) -> Result<DesiredState, AgentError> {
        lock(&self.desired)
            .clone()
            .ok_or_else(|| AgentError::Transport("api unavailable".into()))
    }

    async fn transition(
        &self,
        _: &Credentials,
        run_id: &str,
        transition: &Transition<'_>,
    ) -> Result<(), AgentError> {
        if lock(&self.conflicts).contains(&(run_id.to_owned(), transition.target)) {
            return Err(AgentError::Conflict("taken".into()));
        }
        lock(&self.transitions).push((run_id.into(), transition.expected, transition.target));
        Ok(())
    }

    async fn report_diff(
        &self,
        _: &Credentials,
        run_id: &str,
        report: &DiffReport<'_>,
    ) -> Result<(), AgentError> {
        lock(&self.diffs).push((run_id.into(), report.entries.len()));
        Ok(())
    }

    async fn report_merge(
        &self,
        _: &Credentials,
        run_id: &str,
        report: &MergeReport<'_>,
    ) -> Result<(), AgentError> {
        lock(&self.merges).push((run_id.into(), report.outcome.clone()));
        Ok(())
    }

    async fn report_events(
        &self,
        _: &Credentials,
        events: &[Event],
    ) -> Result<EventsReply, AgentError> {
        if self.events_down.load(Ordering::SeqCst) {
            return Err(AgentError::Transport("api unavailable".into()));
        }
        lock(&self.events).extend_from_slice(events);
        Ok(EventsReply {
            refused: Vec::new(),
        })
    }

    async fn checkpoint_collecting(
        &self,
        _: &Credentials,
        run_id: &str,
        seq: u64,
        _: &LeaseReport<'_>,
    ) -> Result<(), AgentError> {
        self.checkpoint_said(run_id, seq, "collecting".into());
        Ok(())
    }

    async fn report_checkpoint_diff(
        &self,
        _: &Credentials,
        run_id: &str,
        seq: u64,
        report: &DiffReport<'_>,
    ) -> Result<(), AgentError> {
        self.checkpoint_said(run_id, seq, format!("diff {}", report.entries.len()));
        Ok(())
    }

    async fn report_checkpoint_merge(
        &self,
        _: &Credentials,
        run_id: &str,
        seq: u64,
        report: &MergeReport<'_>,
    ) -> Result<(), AgentError> {
        let outcome = match report.outcome {
            Outcome::Applied(_) => "merge applied",
            Outcome::Conflict { .. } => "merge conflict",
        };
        self.checkpoint_said(run_id, seq, outcome.into());
        Ok(())
    }

    async fn fail_checkpoint(
        &self,
        _: &Credentials,
        run_id: &str,
        seq: u64,
        report: &CheckpointFailure<'_>,
    ) -> Result<(), AgentError> {
        self.checkpoint_said(run_id, seq, format!("fail {}", report.reason));
        Ok(())
    }

    async fn report_branch(
        &self,
        _: &Credentials,
        key: &str,
        report: &BranchReport,
    ) -> Result<(), AgentError> {
        if self.branches_down.load(Ordering::SeqCst) {
            return Err(AgentError::Transport("branches are down".into()));
        }
        lock(&self.branches).push((key.into(), report.clone()));
        Ok(())
    }

    async fn report_console(
        &self,
        _: &Credentials,
        run_id: &str,
        offset: u64,
        data: &[u8],
    ) -> Result<ConsoleReply, AgentError> {
        let limit = lock(&self.console_limit).unwrap_or(usize::MAX);
        let mut consoles = lock(&self.consoles);
        let held = consoles.entry(run_id.into()).or_default();
        let skip = usize::try_from(offset)
            .ok()
            .and_then(|offset| held.len().checked_sub(offset));
        if let Some(fresh) = skip.and_then(|skip| data.get(skip..)) {
            if !fresh.is_empty() && held.len() >= limit {
                return Err(AgentError::Api {
                    status: 413,
                    detail: "console log is full".into(),
                });
            }
            let room = limit - held.len();
            held.extend_from_slice(&fresh[..fresh.len().min(room)]);
        }
        let wanted = *lock(&self.console_size);
        Ok(ConsoleReply {
            offset: held.len() as u64,
            cols: wanted.map(|(cols, _)| cols),
            rows: wanted.map(|(_, rows)| rows),
        })
    }
}

pub struct FakeSource {
    bytes: Vec<u8>,
    calls: AtomicUsize,
}

impl FakeSource {
    pub fn new(bytes: impl Into<Vec<u8>>) -> Self {
        Self {
            bytes: bytes.into(),
            calls: AtomicUsize::new(0),
        }
    }

    pub fn calls(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

impl ImageSource for FakeSource {
    fn fetch<'a>(
        &'a self,
        _: &'a str,
        sink: &'a mut (dyn Write + Send),
        limit: u64,
    ) -> BoxFuture<'a, Result<u64, AgentError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            if self.bytes.len() as u64 > limit {
                return Err(AgentError::Image("image exceeds the limit".into()));
            }
            sink.write_all(&self.bytes)?;
            Ok(self.bytes.len() as u64)
        })
    }
}

#[derive(Default)]
pub struct FakeRuntime {
    vms: Mutex<Vec<LocalVm>>,
    stopped: Mutex<Vec<LocalVm>>,
    unavailable: AtomicBool,
    fail_ensure: AtomicBool,
    ensured: Mutex<Vec<DesiredRun>>,
    fail_sync: AtomicBool,
    fail_collect: AtomicBool,
    synced: Mutex<Vec<LocalVm>>,
    collected: Mutex<Vec<LocalVm>>,
    merged: Mutex<Vec<(LocalVm, Decision)>>,
    merge_outcome: Mutex<Option<Outcome>>,
    ensure_delay: Mutex<Duration>,
    revoked: AtomicUsize,
    checkpoint_error: Mutex<Option<&'static str>>,
    checkpointed: Mutex<Vec<(LocalVm, u64)>>,
    checkpoint_merged: Mutex<Vec<(LocalVm, u64, Decision)>>,
    checkpoint_busy: AtomicBool,
    kept_branches: Mutex<Vec<HashSet<String>>>,
    pending_branches: Mutex<Vec<(String, BranchReport)>>,
}

impl FakeRuntime {
    pub fn kept_branches(&self) -> Vec<HashSet<String>> {
        lock(&self.kept_branches).clone()
    }

    pub fn queue_branch(&self, key: &str, report: BranchReport) {
        lock(&self.pending_branches).push((key.into(), report));
    }

    pub fn pending_branches(&self) -> Vec<(String, BranchReport)> {
        lock(&self.pending_branches).clone()
    }

    pub fn with_vms(vms: Vec<LocalVm>) -> Self {
        let runtime = Self::default();
        *lock(&runtime.vms) = vms;
        runtime
    }

    pub fn vms(&self) -> Vec<LocalVm> {
        lock(&self.vms).clone()
    }

    pub fn stopped(&self) -> Vec<LocalVm> {
        lock(&self.stopped).clone()
    }

    pub fn make_unavailable(&self) {
        self.unavailable.store(true, Ordering::SeqCst);
    }

    pub fn ensured(&self) -> Vec<DesiredRun> {
        lock(&self.ensured).clone()
    }

    pub fn fail_ensure(&self) {
        self.fail_ensure.store(true, Ordering::SeqCst);
    }

    pub fn fail_sync(&self) {
        self.fail_sync.store(true, Ordering::SeqCst);
    }

    pub fn synced(&self) -> Vec<LocalVm> {
        lock(&self.synced).clone()
    }

    pub fn fail_collect(&self) {
        self.fail_collect.store(true, Ordering::SeqCst);
    }

    pub fn collected(&self) -> Vec<LocalVm> {
        lock(&self.collected).clone()
    }

    pub fn merged(&self) -> Vec<(LocalVm, Decision)> {
        lock(&self.merged).clone()
    }

    pub fn merge_with(&self, outcome: Outcome) {
        *lock(&self.merge_outcome) = Some(outcome);
    }

    pub fn delay_ensure(&self, delay: Duration) {
        *lock(&self.ensure_delay) = delay;
    }

    pub fn revoked(&self) -> usize {
        self.revoked.load(Ordering::SeqCst)
    }

    /// Every checkpoint taken or applied from now on fails with this reason.
    pub fn fail_checkpoints(&self, reason: &'static str) {
        *lock(&self.checkpoint_error) = Some(reason);
    }

    /// Every checkpoint is still being copied or applied when the pass asks.
    pub fn hold_checkpoints(&self, busy: bool) {
        self.checkpoint_busy.store(busy, Ordering::SeqCst);
    }

    pub fn checkpointed(&self) -> Vec<(LocalVm, u64)> {
        lock(&self.checkpointed).clone()
    }

    pub fn checkpoint_merged(&self) -> Vec<(LocalVm, u64, Decision)> {
        lock(&self.checkpoint_merged).clone()
    }

    fn checkpoint_failure(&self) -> Result<(), AgentError> {
        match *lock(&self.checkpoint_error) {
            Some(reason) => Err(AgentError::Checkpoint {
                reason,
                detail: "fake".into(),
            }),
            None => Ok(()),
        }
    }
}

impl Runtime for FakeRuntime {
    fn keep_images(&self, _listed: &HashSet<String>) -> Result<(), AgentError> {
        Ok(())
    }

    async fn keep_branches(&self, listed: &HashSet<String>) -> Result<(), AgentError> {
        lock(&self.kept_branches).push(listed.clone());
        Ok(())
    }

    fn branch_reports(&self) -> Vec<(String, BranchReport)> {
        std::mem::take(&mut *lock(&self.pending_branches))
    }

    fn branch_unreported(&self, key: String, report: BranchReport) {
        lock(&self.pending_branches).push((key, report));
    }

    async fn list(&self) -> Result<Vec<LocalVm>, AgentError> {
        if self.unavailable.load(Ordering::SeqCst) {
            return Err(AgentError::Runtime("fake runtime is unavailable".into()));
        }
        Ok(self.vms())
    }

    async fn ensure(&self, run: &DesiredRun, _: &dyn ImageSource) -> Result<LocalVm, AgentError> {
        let delay = *lock(&self.ensure_delay);
        tokio::time::sleep(delay).await;
        if self.fail_ensure.load(Ordering::SeqCst) {
            return Err(AgentError::Runtime("boot failed".into()));
        }
        lock(&self.ensured).push(run.clone());
        let mut vms = lock(&self.vms);
        if let Some(existing) = vms.iter().find(|vm| vm.run_id == run.id) {
            return Ok(existing.clone());
        }
        let created = vm(&run.id);
        vms.push(created.clone());
        Ok(created)
    }

    async fn sync(&self, _: &DesiredRun, vm: &LocalVm) -> Result<(), AgentError> {
        if self.fail_sync.load(Ordering::SeqCst) {
            return Err(AgentError::Runtime("sync failed".into()));
        }
        lock(&self.synced).push(vm.clone());
        Ok(())
    }

    async fn stop(&self, vm: &LocalVm) -> Result<(), AgentError> {
        lock(&self.stopped).push(vm.clone());
        Ok(())
    }

    async fn collect(&self, _: &DesiredRun, vm: &LocalVm) -> Result<Diff, AgentError> {
        if self.fail_collect.load(Ordering::SeqCst) {
            return Err(AgentError::Runtime("collection failed".into()));
        }
        lock(&self.collected).push(vm.clone());
        Ok(Diff::default())
    }

    async fn merge(
        &self,
        _: &DesiredRun,
        vm: &LocalVm,
        decision: &Decision,
    ) -> Result<Outcome, AgentError> {
        lock(&self.merged).push((vm.clone(), decision.clone()));
        Ok(lock(&self.merge_outcome)
            .clone()
            .unwrap_or_else(|| Outcome::Applied(Report::default())))
    }

    async fn checkpoint(
        &self,
        _: &DesiredRun,
        vm: &LocalVm,
        seq: u64,
    ) -> Result<Option<Diff>, AgentError> {
        self.checkpoint_failure()?;
        lock(&self.checkpointed).push((vm.clone(), seq));
        if self.checkpoint_busy.load(Ordering::SeqCst) {
            return Ok(None);
        }
        Ok(Some(Diff::default()))
    }

    async fn merge_checkpoint(
        &self,
        _: &DesiredRun,
        vm: &LocalVm,
        seq: u64,
        decision: &Decision,
    ) -> Result<Option<Outcome>, AgentError> {
        self.checkpoint_failure()?;
        lock(&self.checkpoint_merged).push((vm.clone(), seq, decision.clone()));
        if self.checkpoint_busy.load(Ordering::SeqCst) {
            return Ok(None);
        }
        Ok(Some(
            lock(&self.merge_outcome)
                .clone()
                .unwrap_or_else(|| Outcome::Applied(Report::default())),
        ))
    }

    async fn destroy(&self, vm: &LocalVm) -> Result<(), AgentError> {
        lock(&self.vms).retain(|existing| existing != vm);
        Ok(())
    }

    fn revoke(&self) {
        self.revoked.fetch_add(1, Ordering::SeqCst);
    }
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
}

/// A sandbox agent answering each connection with the next scripted reply.
#[derive(Default, Clone)]
pub struct ScriptedAgent {
    answers: Arc<Mutex<VecDeque<(u16, Value)>>>,
    requests: Arc<Mutex<Vec<String>>>,
}

impl ScriptedAgent {
    pub fn answer(&self, status: u16, body: Value) {
        self.answers
            .lock()
            .expect("answers")
            .push_back((status, body));
    }

    pub fn requests(&self) -> Vec<String> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Dial for ScriptedAgent {
    type Stream = DuplexStream;

    async fn dial(&self) -> io::Result<DuplexStream> {
        let (near, mut far) = duplex(1 << 20);
        let answer = self.answers.lock().expect("answers").pop_front();
        let requests = Arc::clone(&self.requests);
        tokio::spawn(async move {
            let request = read_request(&mut far).await;
            requests.lock().expect("requests").push(request);
            let Some((status, body)) = answer else {
                return;
            };
            let body = body.to_string();
            let reply = format!(
                "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n\
                 Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            let _ = far.write_all(reply.as_bytes()).await;
            let _ = far.shutdown().await;
        });
        Ok(near)
    }
}

async fn read_request(stream: &mut DuplexStream) -> String {
    let mut raw = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        let text = String::from_utf8_lossy(&raw).into_owned();
        if let Some((head, body)) = text.split_once("\r\n\r\n") {
            let length = head
                .lines()
                .find_map(|line| line.strip_prefix("Content-Length: "))
                .map_or(0, |length| length.parse::<usize>().expect("length"));
            if body.len() >= length {
                return text;
            }
        }
        let read = stream.read(&mut chunk).await.expect("read");
        if read == 0 {
            return text;
        }
        raw.extend_from_slice(&chunk[..read]);
    }
}
