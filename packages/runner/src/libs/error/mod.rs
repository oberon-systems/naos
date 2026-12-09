use thiserror::Error;

#[derive(Debug, Error)]
pub enum AgentError {
    #[error("configuration: {0}")]
    Config(String),
    #[error("credentials: {0}")]
    Credentials(String),
    #[error("api rejected the runner credentials")]
    Unauthorized,
    #[error("api reported a conflict: {0}")]
    Conflict(String),
    #[error("api returned {status}: {detail}")]
    Api { status: u16, detail: String },
    #[error("api transport: {0}")]
    Transport(String),
    #[error("runtime: {0}")]
    Runtime(String),
    #[error("image: {0}")]
    Image(String),
    /// A checkpoint that did not get its diff or its merge; `reason` is what the API is told.
    #[error("checkpoint: {reason}: {detail}")]
    Checkpoint {
        reason: &'static str,
        detail: String,
    },
    #[error("io: {0}")]
    Io(#[from] std::io::Error),
}

/// A policy document that does not parse fails the Run with this, never the parser's text.
pub fn unparsed(err: &serde_json::Error) -> &'static str {
    tracing::warn!(error = %err, "a policy document does not parse");
    "the document does not parse"
}
