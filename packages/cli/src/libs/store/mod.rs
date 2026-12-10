use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{ErrorKind, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::libs::error::{CliError, Result};

const FILE: &str = "session.json";

/// What a login leaves behind: never the password, only the credential and its key.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Session {
    pub api: String,
    pub user: String,
    pub credential: String,
    pub key: String,
    pub expires_at: i64,
}

#[derive(Debug, Clone)]
pub struct Store {
    dir: PathBuf,
}

impl Store {
    pub fn at(dir: impl Into<PathBuf>) -> Self {
        Self { dir: dir.into() }
    }

    /// `$XDG_STATE_HOME/naos-cli`, or `~/.local/state/naos-cli` when it is unset or relative.
    pub fn from_env() -> Result<Self> {
        let absolute = |name: &str| {
            std::env::var_os(name)
                .map(PathBuf::from)
                .filter(|path| path.is_absolute())
        };
        let base = match absolute("XDG_STATE_HOME") {
            Some(state) => state,
            None => absolute("HOME")
                .map(|home| home.join(".local/state"))
                .ok_or_else(|| CliError::State("neither XDG_STATE_HOME nor HOME is set".into()))?,
        };
        Ok(Self::at(base.join("naos-cli")))
    }

    pub fn path(&self) -> PathBuf {
        self.dir.join(FILE)
    }

    pub fn load(&self) -> Result<Option<Session>> {
        let path = self.path();
        let meta = match fs::metadata(&path) {
            Ok(meta) => meta,
            Err(err) if err.kind() == ErrorKind::NotFound => return Ok(None),
            Err(err) => return Err(err.into()),
        };
        if meta.permissions().mode() & 0o077 != 0 {
            return Err(CliError::State(format!(
                "{} is open to other users: remove it and log in again",
                path.display()
            )));
        }
        let raw = fs::read(&path)?;
        serde_json::from_slice(&raw)
            .map(Some)
            .map_err(|_| CliError::State(format!("{} is not a session", path.display())))
    }

    pub fn save(&self, session: &Session) -> Result<()> {
        DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&self.dir)?;
        let staged = self.dir.join(format!("{FILE}.new"));
        remove(&staged)?;
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&staged)?;
        let raw = serde_json::to_vec(session).map_err(|err| CliError::State(err.to_string()))?;
        file.write_all(&raw)?;
        file.sync_all()?;
        fs::rename(&staged, self.path())?;
        Ok(())
    }

    pub fn remove(&self) -> Result<()> {
        remove(&self.path())
    }
}

fn remove(path: &Path) -> Result<()> {
    match fs::remove_file(path) {
        Err(err) if err.kind() != ErrorKind::NotFound => Err(err.into()),
        _ => Ok(()),
    }
}

#[cfg(test)]
mod tests;
