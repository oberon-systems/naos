//! The helper process that serves one VM. It outlives a restart of the runner, but not its values:
//! they go with the runner's connection, so a read then fails instead of hanging.
use std::collections::BTreeMap;
use std::io::{self, BufRead, BufReader, Read};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::sync::{Arc, Mutex};

use fuse_backend_rs::api::server::Server;
use fuse_backend_rs::transport::{Reader, VirtioFsWriter, Writer};
use nix::sys::prctl;
use serde::{Deserialize, Serialize};
use vhost::vhost_user::message::{VhostUserProtocolFeatures, VhostUserVirtioFeatures};
use vhost_user_backend::{VhostUserBackendMut, VhostUserDaemon, VringRwLock, VringT};
use virtio_bindings::bindings::virtio_config::VIRTIO_F_VERSION_1;
use virtio_queue::QueueOwnedT;
use vm_memory::{GuestAddressSpace, GuestMemoryAtomic, GuestMemoryLoadGuard, GuestMemoryMmap};
use vmm_sys_util::epoll::EventSet;

use super::fs::SecretFs;
use super::Store;
use crate::libs::api::RunCredential;
use crate::libs::error::AgentError;

type Memory = GuestMemoryAtomic<GuestMemoryMmap>;
type Loaded = GuestMemoryLoadGuard<GuestMemoryMmap>;

// The high priority queue and one request queue.
const QUEUES: usize = 2;
const QUEUE_SIZE: usize = 1024;
const MAX_LINE: u64 = 4 * 1024 * 1024;
pub const TAKEN: &[u8] = b"ok\n";

/// What the runner sends for one secret; only this private socket ever carries it.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Sent {
    pub value: String,
    pub expires_at: u64,
}

struct Backend {
    server: Server<SecretFs>,
    memory: Option<Memory>,
}

impl Backend {
    fn answer(&self, vring: &VringRwLock) -> io::Result<()> {
        let Some(memory) = &self.memory else {
            return Ok(());
        };
        let loaded: Loaded = memory.memory();
        let chains: Vec<_> = vring
            .get_mut()
            .get_queue_mut()
            .iter(loaded.clone())
            .map_err(io::Error::other)?
            .collect();
        for chain in chains {
            let head = chain.head_index();
            let bad = |err| io::Error::other(format!("a bad request: {err:?}"));
            let reader =
                Reader::from_descriptor_chain::<Loaded>(&loaded, chain.clone()).map_err(bad)?;
            let writer = VirtioFsWriter::new::<Loaded>(&loaded, chain).map_err(bad)?;
            let used = self
                .server
                .handle_message(reader, Writer::VirtioFs(writer), None, None)
                .unwrap_or(0);
            let used = u32::try_from(used).map_err(io::Error::other)?;
            vring.add_used(head, used).map_err(io::Error::other)?;
            vring.signal_used_queue()?;
        }
        Ok(())
    }
}

impl VhostUserBackendMut for Backend {
    type Bitmap = ();
    type Vring = VringRwLock;

    fn num_queues(&self) -> usize {
        QUEUES
    }

    fn max_queue_size(&self) -> usize {
        QUEUE_SIZE
    }

    fn features(&self) -> u64 {
        1 << VIRTIO_F_VERSION_1 | VhostUserVirtioFeatures::PROTOCOL_FEATURES.bits()
    }

    fn protocol_features(&self) -> VhostUserProtocolFeatures {
        VhostUserProtocolFeatures::MQ
    }

    fn set_event_idx(&mut self, _: bool) {}

    fn update_memory(&mut self, memory: Memory) -> io::Result<()> {
        self.memory = Some(memory);
        Ok(())
    }

    fn handle_event(
        &mut self,
        event: u16,
        _: EventSet,
        vrings: &[VringRwLock],
        _: usize,
    ) -> io::Result<()> {
        let Some(vring) = vrings.get(usize::from(event)) else {
            return Ok(());
        };
        if let Err(err) = self.answer(vring) {
            stop(&format!("cannot serve the guest: {err}"));
        }
        Ok(())
    }
}

/// An error would end one thread and leave the guest's reads hanging behind a live process. The
/// end of the process closes the runner's connection, and the runner then kills the VM.
fn stop(reason: &str) -> ! {
    eprintln!("{reason}");
    std::process::exit(1)
}

/// Serves one connection of the runner; however it ends, the values end with it.
pub fn follow(store: &Store, stream: &UnixStream) -> io::Result<()> {
    *store.runner.lock().expect("runner") = Some(stream.try_clone()?);
    store.reported.lock().expect("reported").clear();
    let taken = take(store, stream);
    store.forget();
    // The copy above would keep the connection open.
    *store.runner.lock().expect("runner") = None;
    taken
}

fn take(store: &Store, stream: &UnixStream) -> io::Result<()> {
    let mut lines = BufReader::new(stream);
    loop {
        let mut line = Vec::new();
        (&mut lines).take(MAX_LINE).read_until(b'\n', &mut line)?;
        if line.is_empty() {
            return Ok(());
        }
        // A cut line is not a whole message, so it is not taken. The error would quote the value.
        let sent: BTreeMap<String, Sent> = serde_json::from_slice(&line)
            .ok()
            .filter(|_| line.ends_with(b"\n"))
            .ok_or_else(|| io::Error::other("a bad message from the runner"))?;
        let values = sent
            .into_iter()
            .map(|(name, Sent { value, expires_at })| (name, RunCredential { value, expires_at }));
        store.replace(values.collect());
        store.tell(TAKEN)?;
    }
}

/// Runs until QEMU disconnects. The control socket is there before the one QEMU waits for.
pub fn serve(socket: &Path, control: &Path, names: Vec<String>) -> Result<(), AgentError> {
    let failed = |what: &str| AgentError::Runtime(format!("the secret mount {what}"));
    // Neither a core dump nor another process of this user may read the values.
    prctl::set_dumpable(false).map_err(|_| failed("cannot protect its memory"))?;
    std::panic::set_hook(Box::new(|info| {
        let place = info.location().map_or(0, std::panic::Location::line);
        stop(&format!("the secret mount panicked at line {place}"));
    }));

    let store = Arc::new(Store::new(names));
    let listener = UnixListener::bind(control)?;
    let held = Arc::clone(&store);
    std::thread::spawn(move || loop {
        match listener.accept() {
            Ok((stream, _)) => {
                if let Err(err) = follow(&held, &stream) {
                    eprintln!("the runner's connection ended: {err}");
                }
            }
            Err(err) => stop(&format!("cannot accept the runner: {err}")),
        }
    });

    let backend = Backend {
        server: Server::new(SecretFs(store)),
        memory: None,
    };
    let mut daemon = VhostUserDaemon::new(
        "naos-secrets".into(),
        Arc::new(Mutex::new(backend)),
        GuestMemoryAtomic::new(GuestMemoryMmap::new()),
    )
    .map_err(|_| failed("cannot start"))?;
    // Dropping the daemon would wait for a worker thread that never ends, with the values in memory.
    match daemon.serve(socket) {
        Ok(()) => std::process::exit(0),
        Err(_) => stop("the secret mount lost its VM"),
    }
}
