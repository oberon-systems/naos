use std::collections::HashSet;
use std::fs::{self, File, OpenOptions};
use std::future::Future;
use std::io::{self, Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

use std::net::SocketAddr;

use reqwest::dns::{Addrs, Name, Resolve, Resolving};
use reqwest::{redirect, Client, Url};
use sha2::{Digest, Sha256};

use crate::libs::api::{is_digest, DIGEST_PREFIX};
use crate::libs::audit;
use crate::libs::error::AgentError;
use crate::libs::ids::{hex, random_hex};
use crate::libs::network::forbidden;

const CACHED_MODE: u32 = 0o444;
const PARTIAL_MODE: u32 = 0o600;
const HASH_BUFFER: usize = 1024 * 1024;
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const READ_TIMEOUT: Duration = Duration::from_secs(60);
const MAX_REDIRECTS: usize = 5;

pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

pub trait ImageSource: Send + Sync {
    /// Streams the image at `url` into `sink` and fails once more than `limit` bytes arrive.
    fn fetch<'a>(
        &'a self,
        url: &'a str,
        sink: &'a mut (dyn Write + Send),
        limit: u64,
    ) -> BoxFuture<'a, Result<u64, AgentError>>;
}

/// Downloads from wherever the API points; the digest, not the host, is what gets trusted.
/// The runner host is no proxy though: the download reaches public https addresses only.
pub struct HttpImages {
    client: Client,
    public_only: bool,
}

/// Resolves a name only to the addresses the network gate would let a guest reach.
struct PublicOnly;

impl Resolve for PublicOnly {
    fn resolve(&self, name: Name) -> Resolving {
        let host = name.as_str().to_owned();
        Box::pin(async move {
            let found: Vec<SocketAddr> = tokio::net::lookup_host((host.as_str(), 0))
                .await?
                .filter(|addr| !forbidden(addr.ip()))
                .collect();
            if found.is_empty() {
                return Err("the image host resolves to no public address".into());
            }
            Ok(Box::new(found.into_iter()) as Addrs)
        })
    }
}

/// A locally built image is still downloaded over https and verified; only this one name moves.
#[cfg(feature = "smoke-stubs")]
fn smoke_images(builder: reqwest::ClientBuilder) -> Result<reqwest::ClientBuilder, AgentError> {
    let Some(path) = std::env::var_os("NAOS_AGENT_SMOKE_CA_FILE") else {
        return Ok(builder);
    };
    let roots = reqwest::Certificate::from_pem_bundle(&fs::read(path)?)
        .map_err(|err| AgentError::Image(format!("smoke ca: {err}")))?;
    Ok(builder
        .resolve("images.example.com", SocketAddr::from(([127, 0, 0, 1], 0)))
        .tls_certs_merge(roots))
}

/// An https URL whose host is a name or a public address; a name is checked when it resolves.
pub(crate) fn reachable(url: &Url) -> bool {
    url.scheme() == "https"
        && match url.host() {
            Some(url::Host::Domain(_)) => true,
            Some(url::Host::Ipv4(ip)) => !forbidden(ip.into()),
            Some(url::Host::Ipv6(ip)) => !forbidden(ip.into()),
            None => false,
        }
}

impl HttpImages {
    pub fn new() -> Result<Self, AgentError> {
        let policy = redirect::Policy::custom(|attempt| {
            if attempt.previous().len() >= MAX_REDIRECTS {
                attempt.error("too many redirects")
            } else if reachable(attempt.url()) {
                attempt.follow()
            } else {
                attempt.stop()
            }
        });
        Self::build(policy, true)
    }

    /// For tests against a local server: plain http and loopback, as the old client took them.
    #[cfg(test)]
    pub fn trusting_loopback() -> Result<Self, AgentError> {
        Self::build(redirect::Policy::limited(MAX_REDIRECTS), false)
    }

    fn build(policy: redirect::Policy, public_only: bool) -> Result<Self, AgentError> {
        let builder = Client::builder();
        let builder = if public_only {
            builder.dns_resolver(Arc::new(PublicOnly))
        } else {
            builder
        };
        let builder = builder
            .redirect(policy)
            .connect_timeout(CONNECT_TIMEOUT)
            .read_timeout(READ_TIMEOUT)
            .user_agent(concat!("naos-runner/", env!("CARGO_PKG_VERSION")));
        #[cfg(feature = "smoke-stubs")]
        let builder = smoke_images(builder)?;
        let client = builder
            .build()
            .map_err(|err| AgentError::Transport(err.to_string()))?;
        Ok(Self {
            client,
            public_only,
        })
    }

    async fn download(
        &self,
        url: &str,
        sink: &mut (dyn Write + Send),
        limit: u64,
    ) -> Result<u64, AgentError> {
        let transport = |err: reqwest::Error| AgentError::Transport(err.without_url().to_string());
        let too_large = || AgentError::Image(format!("image exceeds {limit} bytes"));
        if self.public_only && !Url::parse(url).is_ok_and(|url| reachable(&url)) {
            return Err(AgentError::Image(
                "the image url is not a public https address".into(),
            ));
        }
        let mut response = self.client.get(url).send().await.map_err(transport)?;
        // Only the log names the status, so a failed Run tells nothing about what answered.
        if !response.status().is_success() {
            tracing::warn!(status = %response.status(), "the image source refused the download");
            return Err(AgentError::Image(
                "the image source refused the download".into(),
            ));
        }
        if response
            .content_length()
            .is_some_and(|length| length > limit)
        {
            return Err(too_large());
        }
        let mut written: u64 = 0;
        while let Some(chunk) = response.chunk().await.map_err(transport)? {
            written += chunk.len() as u64;
            if written > limit {
                return Err(too_large());
            }
            sink.write_all(&chunk)?;
        }
        Ok(written)
    }
}

impl ImageSource for HttpImages {
    fn fetch<'a>(
        &'a self,
        url: &'a str,
        sink: &'a mut (dyn Write + Send),
        limit: u64,
    ) -> BoxFuture<'a, Result<u64, AgentError>> {
        Box::pin(self.download(url, sink, limit))
    }
}

#[derive(Debug, Clone)]
pub struct ImageCache {
    dir: PathBuf,
    max_bytes: u64,
    // The digests this process downloaded from a url the API handed over; no other file is used.
    fetched: Arc<Mutex<HashSet<String>>>,
}

struct HashingWriter {
    file: File,
    hasher: Sha256,
}

impl Write for HashingWriter {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let written = self.file.write(buf)?;
        self.hasher.update(&buf[..written]);
        Ok(written)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.file.flush()
    }
}

impl ImageCache {
    pub fn new(dir: PathBuf, max_bytes: u64) -> Self {
        Self {
            dir,
            max_bytes,
            fetched: Arc::default(),
        }
    }

    /// Keeps the images a former process downloaded whose content still matches their name, and
    /// drops everything else: an unfinished download, a file of another name or mode.
    pub fn adopt(&self) -> Result<(), AgentError> {
        let mut known = self.known();
        known.clear();
        for entry in fs::read_dir(&self.dir)? {
            let path = entry?.path();
            let meta = fs::symlink_metadata(&path)?;
            match cached_digest(&path) {
                Some(digest)
                    if meta.is_file()
                        && meta.mode() & 0o777 == CACHED_MODE
                        && digest_of_file(&path)? == digest =>
                {
                    known.insert(digest);
                }
                _ if meta.is_dir() => fs::remove_dir_all(&path)?,
                _ => {
                    if let Some(digest) = cached_digest(&path) {
                        audit::image_rejected(&digest, "does not match its digest and was removed");
                    }
                    fs::remove_file(&path)?;
                }
            }
        }
        Ok(())
    }

    /// Drops every cached image the API no longer lists; a running VM keeps its open descriptor.
    pub fn keep_only(&self, listed: &HashSet<String>) -> Result<(), AgentError> {
        for entry in fs::read_dir(&self.dir)? {
            let path = entry?.path();
            if let Some(digest) = cached_digest(&path).filter(|digest| !listed.contains(digest)) {
                fs::remove_file(&path)?;
                self.known().remove(&digest);
            }
        }
        Ok(())
    }

    fn known(&self) -> MutexGuard<'_, HashSet<String>> {
        self.fetched.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn path(&self, digest: &str) -> Result<PathBuf, AgentError> {
        let hex = digest
            .strip_prefix(DIGEST_PREFIX)
            .filter(|_| is_digest(digest))
            .ok_or_else(|| AgentError::Image(format!("{digest:?} is not a sha256 digest")))?;
        Ok(self.dir.join(format!("sha256-{hex}.qcow2")))
    }

    /// Downloads the image unless it is cached; a file found under its name and not known is dropped.
    pub async fn fetch(
        &self,
        source: &dyn ImageSource,
        url: &str,
        digest: &str,
    ) -> Result<(), AgentError> {
        let target = self.path(digest)?;
        let found = fs::symlink_metadata(&target).is_ok();
        if found && self.known().contains(digest) {
            return Ok(());
        }
        if found {
            fs::remove_file(&target)?;
        }
        let partial = self.dir.join(format!(".fetch-{}.part", random_hex(8)?));
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(PARTIAL_MODE)
            .open(&partial)?;
        let mut writer = HashingWriter {
            file,
            hasher: Sha256::new(),
        };
        let outcome = source
            .fetch(url, &mut writer, self.max_bytes)
            .await
            .and_then(|_| finish(writer, &partial, &target, digest));
        match outcome {
            Ok(()) => {
                self.known().insert(digest.to_owned());
            }
            Err(_) => {
                let _ = fs::remove_file(&partial);
            }
        }
        outcome
    }

    /// Opens an image this process downloaded and hashed; a start does not hash it again.
    pub fn open_cached(&self, digest: &str) -> Result<File, AgentError> {
        let path = self.path(digest)?;
        let reject = |why: &str| {
            audit::image_rejected(digest, why);
            AgentError::Image(format!("{} {why}", path.display()))
        };
        let link = fs::symlink_metadata(&path)?;
        if !link.file_type().is_file() {
            return Err(reject("must be a regular file"));
        }
        let file = File::open(&path)?;
        let meta = file.metadata()?;
        if (meta.dev(), meta.ino()) != (link.dev(), link.ino()) {
            return Err(reject("changed while it was being opened"));
        }
        if meta.mode() & 0o022 != 0 {
            return Err(reject("must not be writable by group or others"));
        }
        Ok(file)
    }
}

fn cached_digest(path: &Path) -> Option<String> {
    let name = path.file_name()?.to_str()?;
    let digest = format!(
        "{DIGEST_PREFIX}{}",
        name.strip_prefix("sha256-")?.strip_suffix(".qcow2")?
    );
    is_digest(&digest).then_some(digest)
}

fn digest_of_file(path: &Path) -> Result<String, AgentError> {
    let mut file = File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buffer = vec![0u8; HASH_BUFFER];
    loop {
        let read = file.read(&mut buffer)?;
        if read == 0 {
            return Ok(format!("{DIGEST_PREFIX}{}", hex(&hasher.finalize())));
        }
        hasher.update(&buffer[..read]);
    }
}

fn finish(
    writer: HashingWriter,
    partial: &Path,
    target: &Path,
    digest: &str,
) -> Result<(), AgentError> {
    let HashingWriter { file, hasher } = writer;
    file.sync_all()?;
    if format!("{DIGEST_PREFIX}{}", hex(&hasher.finalize())) != digest {
        audit::image_rejected(digest, "downloaded content does not match the digest");
        return Err(AgentError::Image(format!(
            "downloaded image does not match {digest}"
        )));
    }
    fs::set_permissions(partial, fs::Permissions::from_mode(CACHED_MODE))?;
    fs::rename(partial, target)?;
    audit::image_cached(digest);
    Ok(())
}

#[cfg(test)]
mod tests;
