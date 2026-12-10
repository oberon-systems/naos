use thiserror::Error;

#[derive(Debug, Error)]
pub enum CliError {
    #[error("{0}")]
    Usage(String),
    #[error("not logged in: run naos-cli login")]
    LoggedOut,
    #[error("the session has ended: run naos-cli login")]
    Ended,
    #[error("the api answered {status}: {reason}")]
    Api { status: u16, reason: String },
    #[error("transport: {0}")]
    Transport(String),
    #[error("{0}")]
    State(String),
    #[error("terminal: {0}")]
    Terminal(String),
    #[error(transparent)]
    Io(#[from] std::io::Error),
}

pub type Result<T> = std::result::Result<T, CliError>;
