//! Where the browsers of every Run are kept: the image download and the VM, started apart from
//! the call that asked for it.
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use serde_json::Value;
use tokio::task::JoinHandle;

use super::client::{McpClient, VsockPort};
use super::vm::{self, BrowserVm};
use super::{release, Snapshot, BROWSER_DIR};
use crate::libs::audit;
use crate::libs::error::AgentError;
use crate::libs::image::{ImageCache, ImageSource};
use crate::libs::network::NetworkGate;
use crate::libs::runtime::runtime_error;
use crate::libs::sandbox::egress::Bounds;
use crate::libs::sandbox::Host;

/// Where the browser of a Run stands when its agent reaches for it.
pub enum BrowserState {
    Ready(Arc<McpClient<VsockPort>>),
    Starting,
    Failed(String),
}

type Job = JoinHandle<Result<(), AgentError>>;

pub struct BrowserHost {
    host: Host,
    root: PathBuf,
    images: ImageCache,
    source: Arc<dyn ImageSource>,
    running: tokio::sync::Mutex<HashMap<String, BrowserVm>>,
    jobs: Mutex<HashMap<String, Job>>,
    failed: Mutex<HashMap<String, String>>,
}

impl BrowserHost {
    pub fn new(
        host: Host,
        vm_dir: &std::path::Path,
        images: ImageCache,
        source: Arc<dyn ImageSource>,
    ) -> Arc<Self> {
        Arc::new(Self {
            host,
            root: vm_dir.join(BROWSER_DIR),
            images,
            source,
            running: tokio::sync::Mutex::new(HashMap::new()),
            jobs: Mutex::new(HashMap::new()),
            failed: Mutex::new(HashMap::new()),
        })
    }

    /// The browser of the Run once it runs; the first call starts it.
    pub async fn state(
        self: &Arc<Self>,
        run_id: &str,
        snapshot: &Snapshot,
    ) -> Result<BrowserState, AgentError> {
        let lost = {
            let mut running = self.running.lock().await;
            match running.get(run_id) {
                Some(vm) if vm.alive() => return Ok(BrowserState::Ready(Arc::clone(&vm.client))),
                _ => running.remove(run_id),
            }
        };
        if let Some(lost) = lost {
            audit::browser_failed(run_id, "the browser VM is gone");
            lost.stop().await?;
            self.fail(run_id, "the browser VM is gone");
        }
        if let Some(reason) = self.failed.lock().expect("failed").get(run_id) {
            return Ok(BrowserState::Failed(reason.clone()));
        }
        let finished = {
            let mut jobs = self.jobs.lock().expect("jobs");
            match jobs.get(run_id) {
                Some(job) if !job.is_finished() => return Ok(BrowserState::Starting),
                _ => jobs.remove(run_id),
            }
        };
        if let Some(job) = finished {
            if let Err(err) = job.await.map_err(runtime_error).and_then(|done| done) {
                audit::browser_failed(run_id, &err.to_string());
                self.fail(run_id, &err.to_string());
                return Ok(BrowserState::Failed(err.to_string()));
            }
            if let Some(vm) = self.running.lock().await.get(run_id) {
                return Ok(BrowserState::Ready(Arc::clone(&vm.client)));
            }
        }
        let job = tokio::spawn(Arc::clone(self).start(run_id.to_owned(), snapshot.clone()));
        self.jobs
            .lock()
            .expect("jobs")
            .insert(run_id.to_owned(), job);
        Ok(BrowserState::Starting)
    }

    /// Stops the Run's browser and forgets whoever held it.
    pub async fn stop(&self, run_id: &str) -> Result<(), AgentError> {
        if let Some(job) = self.jobs.lock().expect("jobs").remove(run_id) {
            job.abort();
        }
        self.failed.lock().expect("failed").remove(run_id);
        release(run_id);
        let vm = self.running.lock().await.remove(run_id);
        if let Some(vm) = vm {
            vm.stop().await?;
            audit::browser_stopped(run_id);
        }
        // A start cut short may have left its VM behind.
        vm::remove_run(&self.root, run_id).await
    }

    /// Removes every browser a stopped runner left behind: their proxies died with it.
    pub async fn sweep(&self) -> Result<(), AgentError> {
        vm::sweep(&self.root).await
    }

    fn fail(&self, run_id: &str, reason: &str) {
        self.failed
            .lock()
            .expect("failed")
            .insert(run_id.to_owned(), reason.to_owned());
    }

    async fn start(self: Arc<Self>, run_id: String, snapshot: Snapshot) -> Result<(), AgentError> {
        let image = &snapshot.image;
        self.images
            .fetch(self.source.as_ref(), &image.url, &image.digest)
            .await?;
        let cache = self.images.clone();
        let digest = image.digest.clone();
        let base = tokio::task::spawn_blocking(move || cache.open_cached(&digest))
            .await
            .map_err(runtime_error)??;
        let gate = gate(&run_id, snapshot.network.as_ref())?;
        let vm = vm::start(&self.host, &self.root, &run_id, &snapshot, base, gate).await?;
        audit::browser_started(&run_id);
        self.running.lock().await.insert(run_id, vm);
        Ok(())
    }
}

#[cfg(not(feature = "smoke-stubs"))]
fn gate(run_id: &str, network: Option<&Value>) -> Result<(NetworkGate, Bounds), AgentError> {
    Ok((
        NetworkGate::from_snapshot(run_id, network)?,
        Bounds::default(),
    ))
}

/// Smoke only: every name is answered with loopback and plain http reaches the port of the
/// stub page, so a browser in the smoke opens a local page through its gate.
#[cfg(feature = "smoke-stubs")]
fn gate(run_id: &str, network: Option<&Value>) -> Result<(NetworkGate, Bounds), AgentError> {
    let Some(port) = std::env::var("NAOS_AGENT_SMOKE_BROWSER_PORT")
        .ok()
        .and_then(|port| port.parse().ok())
    else {
        return Ok((
            NetworkGate::from_snapshot(run_id, network)?,
            Bounds::default(),
        ));
    };
    let none = serde_json::json!({"allow": []});
    let gate = NetworkGate::stub(
        run_id,
        network.unwrap_or(&none),
        vec![std::net::IpAddr::from([127, 0, 0, 1])],
        Vec::new(),
    )?;
    Ok((
        gate,
        Bounds {
            http_port: port,
            ..Bounds::default()
        },
    ))
}
