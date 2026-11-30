//! The mounted secrets of one Run: read-only files whose bytes exist only in this process.
mod fs;
pub mod link;
pub mod server;

use std::collections::BTreeMap;
use std::io::{self, Write};
use std::os::unix::net::UnixStream;
use std::sync::{Mutex, RwLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use nix::libc;

use crate::libs::api::RunCredential;
use crate::libs::error::AgentError;

/// The argument that makes the runner's binary serve the mount of one VM.
pub const COMMAND: &str = "mount-secrets";
/// How a line that reports an opened file starts; the name of the secret follows.
pub const OPENED: &str = "read ";
// The guest can open a file as often as it likes, and each report is an audit event.
const REPORT_EVERY: Duration = Duration::from_secs(60);
const ROOTS: &[&str] = &["/run/secrets/", "/home/naos/"];
const MAX_PATH: usize = 255;

/// Names and paths end up in an argv and in the guest's boot script, so the API is not trusted
/// with them. One path inside another would hide a file or need one to be a directory.
pub fn check(mounts: &BTreeMap<String, String>) -> Result<(), AgentError> {
    let plain = |text: &str| {
        !text.is_empty()
            && !text.starts_with('-')
            && text != "."
            && text != ".."
            && text
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
    };
    for (name, path) in mounts {
        let inside = ROOTS.iter().find_map(|root| path.strip_prefix(root));
        let usable =
            path.len() <= MAX_PATH && inside.is_some_and(|rest| rest.split('/').all(plain));
        if !usable || !plain(name) {
            return Err(AgentError::Runtime(
                "a secret cannot be mounted at the path it names".into(),
            ));
        }
    }
    let mut paths: Vec<String> = mounts.values().map(|path| format!("{path}/")).collect();
    paths.sort();
    if paths.windows(2).any(|pair| pair[1].starts_with(&pair[0])) {
        return Err(AgentError::Runtime(
            "two mounted secrets name the same path or one inside the other".into(),
        ));
    }
    Ok(())
}

/// What the guest's boot script reads: `name=path`, split by spaces, which neither part can hold.
pub fn listed(mounts: &BTreeMap<String, String>) -> String {
    let pairs = mounts.iter().map(|(name, path)| format!("{name}={path}"));
    pairs.collect::<Vec<_>>().join(" ")
}

/// The names are fixed for the life of a VM; the values come and go with the Run's grants.
pub struct Store {
    names: Vec<String>,
    values: RwLock<BTreeMap<String, RunCredential>>,
    runner: Mutex<Option<UnixStream>>,
    reported: Mutex<BTreeMap<String, Instant>>,
}

impl Store {
    pub fn new(names: Vec<String>) -> Self {
        Self {
            names,
            values: RwLock::new(BTreeMap::new()),
            runner: Mutex::new(None),
            reported: Mutex::new(BTreeMap::new()),
        }
    }

    /// Both what answers the runner and what reports to it, so their lines never mix.
    fn tell(&self, line: &[u8]) -> io::Result<()> {
        match self.runner.lock().expect("runner").as_mut() {
            Some(runner) => runner.write_all(line),
            None => Err(io::ErrorKind::NotConnected.into()),
        }
    }

    fn opened(&self, name: &str) {
        let mut reported = self.reported.lock().expect("reported");
        let recent = reported
            .get(name)
            .is_some_and(|at| at.elapsed() < REPORT_EVERY);
        if !recent && self.tell(format!("{OPENED}{name}\n").as_bytes()).is_ok() {
            reported.insert(name.to_owned(), Instant::now());
        }
    }

    /// Takes the place of every value held before, so one that is left out is gone.
    pub fn replace(&self, mut values: BTreeMap<String, RunCredential>) {
        values.retain(|name, _| self.names.contains(name));
        *self.values.write().expect("values") = values;
    }

    pub fn forget(&self) {
        self.replace(BTreeMap::new());
    }

    fn read<T>(&self, name: &str, take: impl FnOnce(&[u8]) -> T) -> io::Result<T> {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(u64::MAX, |since| since.as_secs());
        match self.values.read().expect("values").get(name) {
            Some(held) if now < held.expires_at => Ok(take(held.value.as_bytes())),
            _ => Err(io::Error::from_raw_os_error(libc::EACCES)),
        }
    }
}

#[cfg(test)]
mod tests;
