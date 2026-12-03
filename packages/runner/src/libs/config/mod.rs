#[cfg(test)]
mod tools;

use std::fs::{self, DirBuilder};
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde::Deserialize;
use url::{Host, Url};

use crate::libs::error::AgentError;
use crate::libs::network::Unsecured;

pub const MAX_CAPACITY: u32 = 64;
const DEFAULT_CAPACITY: u32 = 1;
const MAX_ZONE: usize = 64;
const MAX_LABELS: usize = 16;
const MAX_LABEL: usize = 32;
const PREFIX: &str = "NAOS_AGENT_";
const ENV_FILE: &str = "NAOS_AGENT_ENV_FILE";
pub const DEFAULT_QEMU_BINARY: &str = "/usr/bin/qemu-system-x86_64";
pub const DEFAULT_QEMU_IMG: &str = "/usr/bin/qemu-img";
pub const DEFAULT_GIT_BINARY: &str = "/usr/bin/git";
pub const DEFAULT_VIRTIOFSD_BINARY: &str = "/usr/libexec/virtiofsd";
pub const DEFAULT_IMAGE_MAX_BYTES: u64 = 8 * 1024 * 1024 * 1024;

#[derive(Debug, Clone)]
pub struct Config {
    pub api_url: Url,
    pub name: String,
    pub capacity: u32,
    pub zone: Option<String>,
    pub labels: Vec<String>,
    pub state_dir: PathBuf,
    pub enrollment_token_file: PathBuf,
    pub runtime: RuntimeConfig,
}

#[derive(Debug, Clone)]
pub struct RuntimeConfig {
    pub vm_dir: PathBuf,
    pub qemu_binary: PathBuf,
    pub qemu_img: PathBuf,
    pub git_binary: PathBuf,
    pub virtiofsd_binary: PathBuf,
    pub image_max_bytes: u64,
    pub unsecured: Arc<Unsecured>,
}

/// The environment as read, before any of it is checked.
#[derive(Debug, Deserialize)]
pub struct RawConfig {
    pub api_url: String,
    pub name: String,
    pub capacity: Option<u32>,
    pub zone: Option<String>,
    pub labels: Option<String>,
    pub state_dir: PathBuf,
    pub enrollment_token_file: PathBuf,
    pub web_url: Option<String>,
    pub allowed_unsecured_connections: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
pub struct RawRuntimeConfig {
    pub vm_dir: Option<PathBuf>,
    pub qemu_binary: Option<PathBuf>,
    pub qemu_img: Option<PathBuf>,
    pub git_binary: Option<PathBuf>,
    pub virtiofsd_binary: Option<PathBuf>,
    pub image_max_bytes: Option<u64>,
}

#[derive(Debug, Default)]
pub struct UserDirs {
    pub home: Option<PathBuf>,
    pub state_home: Option<PathBuf>,
}

impl UserDirs {
    pub fn from_env() -> Self {
        let var = |key: &str| {
            std::env::var_os(key)
                .filter(|value| !value.is_empty())
                .map(PathBuf::from)
        };
        Self {
            home: var("HOME"),
            state_home: var("XDG_STATE_HOME"),
        }
    }
}

impl Config {
    pub fn parse(
        raw: RawConfig,
        runtime: impl FnOnce() -> Result<RuntimeConfig, AgentError>,
    ) -> Result<Self, AgentError> {
        let api_url = parse_api_url(&raw.api_url)?;
        let web_url = raw
            .web_url
            .as_deref()
            .filter(|url| !url.is_empty())
            .map(parse_web_url)
            .transpose()?;
        let naos: Vec<&Url> = [Some(&api_url), web_url.as_ref()]
            .into_iter()
            .flatten()
            .collect();
        let unsecured = Unsecured::parse(raw.allowed_unsecured_connections.as_deref(), &naos)?;
        let mut runtime = runtime()?;
        runtime.unsecured = Arc::new(unsecured);
        Ok(Self {
            api_url,
            name: parse_name(&raw.name)?,
            capacity: raw.capacity.map_or(Ok(DEFAULT_CAPACITY), check_capacity)?,
            zone: raw
                .zone
                .filter(|zone| !zone.is_empty())
                .map(parse_zone)
                .transpose()?,
            labels: raw.labels.as_deref().map_or(Ok(Vec::new()), parse_labels)?,
            state_dir: raw.state_dir,
            enrollment_token_file: raw.enrollment_token_file,
            runtime,
        })
    }

    // The runtime prepares the vm directory; the state one is nobody else's.
    pub fn prepare(&self) -> Result<(), AgentError> {
        prepare_private_dir(&self.state_dir)
    }
}

impl RuntimeConfig {
    pub fn resolve(raw: RawRuntimeConfig, dirs: &UserDirs) -> Result<Self, AgentError> {
        let vm_dir = match raw.vm_dir {
            Some(dir) => dir,
            None => default_dir(
                dirs.state_home.as_deref(),
                dirs.home.as_deref(),
                ".local/state",
            )?
            .join("naos/runs"),
        };
        let image_max_bytes = raw.image_max_bytes.unwrap_or(DEFAULT_IMAGE_MAX_BYTES);
        if image_max_bytes == 0 {
            return Err(AgentError::Config(
                "NAOS_AGENT_IMAGE_MAX_BYTES must be positive".into(),
            ));
        }
        Ok(Self {
            vm_dir: checked_path("NAOS_AGENT_VM_DIR", vm_dir)?,
            qemu_binary: checked_path(
                "NAOS_AGENT_QEMU_BINARY",
                raw.qemu_binary
                    .unwrap_or_else(|| DEFAULT_QEMU_BINARY.into()),
            )?,
            qemu_img: checked_path(
                "NAOS_AGENT_QEMU_IMG",
                raw.qemu_img.unwrap_or_else(|| DEFAULT_QEMU_IMG.into()),
            )?,
            git_binary: checked_path(
                "NAOS_AGENT_GIT_BINARY",
                raw.git_binary.unwrap_or_else(|| DEFAULT_GIT_BINARY.into()),
            )?,
            virtiofsd_binary: checked_path(
                "NAOS_AGENT_VIRTIOFSD_BINARY",
                raw.virtiofsd_binary
                    .unwrap_or_else(|| DEFAULT_VIRTIOFSD_BINARY.into()),
            )?,
            image_max_bytes,
            unsecured: Arc::default(),
        })
    }
}

pub fn load() -> Result<Config, AgentError> {
    load_env_file()?;
    let raw: RawConfig = envy::prefixed(PREFIX).from_env().map_err(describe)?;
    Config::parse(raw, runtime_from_env)
}

// A .env file is read only when NAOS_AGENT_ENV_FILE names it: one picked up from the working
// directory could redirect the API URL the agent trusts.
fn load_env_file() -> Result<(), AgentError> {
    if let Ok(path) = std::env::var(ENV_FILE) {
        dotenvy::from_path(&path)
            .map_err(|err| AgentError::Config(format!("{ENV_FILE} {path}: {err}")))?;
    }
    Ok(())
}

fn runtime_from_env() -> Result<RuntimeConfig, AgentError> {
    let raw: RawRuntimeConfig = envy::prefixed(PREFIX).from_env().map_err(describe)?;
    RuntimeConfig::resolve(raw, &UserDirs::from_env())
}

fn describe(err: envy::Error) -> AgentError {
    let envy::Error::MissingValue(field) = err else {
        return AgentError::Config(err.to_string());
    };
    AgentError::Config(format!("{PREFIX}{} is not set", field.to_uppercase()))
}

fn default_dir(
    xdg: Option<&Path>,
    home: Option<&Path>,
    fallback: &str,
) -> Result<PathBuf, AgentError> {
    xdg.map(Path::to_path_buf)
        .or_else(|| home.map(|home| home.join(fallback)))
        .ok_or_else(|| {
            AgentError::Config("HOME is not set, so the default VM directory is unknown".into())
        })
}

// QEMU options are comma separated, so a comma inside a path would smuggle in an option of its own.
fn checked_path(key: &str, path: PathBuf) -> Result<PathBuf, AgentError> {
    let clean = path.is_absolute()
        && path
            .to_str()
            .is_some_and(|text| !text.contains(',') && !text.chars().any(char::is_control));
    if clean {
        Ok(path)
    } else {
        Err(AgentError::Config(format!(
            "{key} {} must be an absolute path without commas or control characters",
            path.display()
        )))
    }
}

pub fn prepare_private_dir(path: &Path) -> Result<(), AgentError> {
    DirBuilder::new().recursive(true).mode(0o700).create(path)?;
    let meta = fs::symlink_metadata(path)?;
    let mode = meta.permissions().mode();
    if !meta.file_type().is_dir() || mode & 0o022 != 0 {
        return Err(AgentError::Config(format!(
            "{} must be a directory, not a symlink, and not writable by group or others",
            path.display()
        )));
    }
    // An existing directory keeps its mode through create, so one others can read is closed here.
    if mode & 0o077 != 0 {
        fs::set_permissions(path, fs::Permissions::from_mode(0o700))?;
    }
    Ok(())
}

pub fn parse_api_url(raw: &str) -> Result<Url, AgentError> {
    let reject = |why: &str| AgentError::Config(format!("NAOS_AGENT_API_URL {why}"));
    let mut url = Url::parse(raw).map_err(|_| reject("is not a valid URL"))?;
    if !url.username().is_empty() || url.password().is_some() {
        return Err(reject("must not carry credentials"));
    }
    if url.query().is_some() || url.fragment().is_some() {
        return Err(reject("must not carry a query or fragment"));
    }
    let loopback = match url.host() {
        Some(Host::Ipv4(ip)) => ip.is_loopback(),
        Some(Host::Ipv6(ip)) => ip.is_loopback(),
        // A name, localhost too, is whatever the resolver says at connect time.
        Some(Host::Domain(_)) => false,
        None => return Err(reject("has no host")),
    };
    match url.scheme() {
        "https" => {}
        "http" if loopback => {}
        _ => return Err(reject("must use https unless it points to loopback")),
    }
    if !url.path().ends_with('/') {
        let path = format!("{}/", url.path());
        url.set_path(&path);
    }
    Ok(url)
}

/// Only its host and port count: a plain http MCP server there is refused like the API.
pub fn parse_web_url(raw: &str) -> Result<Url, AgentError> {
    Url::parse(raw)
        .ok()
        .filter(|url| matches!(url.scheme(), "http" | "https") && url.host().is_some())
        .ok_or_else(|| AgentError::Config(format!("NAOS_AGENT_WEB_URL {raw:?} is not an http URL")))
}

pub fn parse_name(raw: &str) -> Result<String, AgentError> {
    let mut chars = raw.chars();
    let valid_first = chars.next().is_some_and(|c| c.is_ascii_alphanumeric());
    let valid_rest = chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'));
    if valid_first && valid_rest && raw.len() <= 64 {
        Ok(raw.to_owned())
    } else {
        Err(AgentError::Config(format!(
            "NAOS_AGENT_NAME {raw:?} is not a valid runner name"
        )))
    }
}

pub fn parse_zone(raw: String) -> Result<String, AgentError> {
    if raw.len() <= MAX_ZONE && !raw.trim().is_empty() && !raw.chars().any(char::is_control) {
        Ok(raw)
    } else {
        Err(AgentError::Config(format!(
            "NAOS_AGENT_ZONE must be 1..={MAX_ZONE} bytes without control characters"
        )))
    }
}

pub fn parse_labels(raw: &str) -> Result<Vec<String>, AgentError> {
    let labels: Vec<String> = raw
        .split(',')
        .map(str::trim)
        .filter(|label| !label.is_empty())
        .map(str::to_owned)
        .collect();
    let valid = |label: &String| {
        let mut chars = label.chars();
        chars.next().is_some_and(|c| c.is_ascii_alphanumeric())
            && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
            && label.len() <= MAX_LABEL
    };
    if labels.len() <= MAX_LABELS && labels.iter().all(valid) {
        Ok(labels)
    } else {
        Err(AgentError::Config(format!(
            "NAOS_AGENT_LABELS must list at most {MAX_LABELS} labels of [A-Za-z0-9._-], \
             up to {MAX_LABEL} bytes each"
        )))
    }
}

fn check_capacity(capacity: u32) -> Result<u32, AgentError> {
    if capacity <= MAX_CAPACITY {
        Ok(capacity)
    } else {
        Err(AgentError::Config(format!(
            "NAOS_AGENT_CAPACITY must be an integer in 0..={MAX_CAPACITY}"
        )))
    }
}

#[cfg(test)]
mod tests;
