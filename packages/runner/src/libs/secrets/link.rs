//! The runner's end of the helper's control socket.
use std::collections::BTreeMap;
use std::io;
use std::path::Path;
use std::time::Duration;

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::sync::watch;

use super::server::{Sent, TAKEN};
use super::OPENED;
use crate::libs::api::RunCredential;

pub type Values = BTreeMap<String, RunCredential>;

const ANSWER: Duration = Duration::from_secs(10);
// The helper reads what the guest wrote, so what it says is bounded.
const MAX_LINE: usize = 256;

/// Hands every change of the values to the helper, and gives `opened` the name of each file it
/// reports. It returns only when the helper is gone or says something else; dropping it closes
/// the connection, and the helper forgets the values.
pub async fn hold(
    control: &Path,
    mut values: watch::Receiver<Values>,
    opened: impl Fn(&str),
) -> io::Result<()> {
    let mut stream = UnixStream::connect(control).await?;
    let mut heard = Heard::default();
    loop {
        let line = message(&values.borrow_and_update())?;
        let handed = async {
            stream.write_all(&line).await?;
            while !heard.next(&mut stream, &opened).await? {}
            io::Result::Ok(())
        };
        tokio::time::timeout(ANSWER, handed)
            .await
            .map_err(|_| io::Error::other("the secret mount did not answer"))??;
        loop {
            tokio::select! {
                changed = values.changed() => {
                    changed.map_err(io::Error::other)?;
                    break;
                }
                taken = heard.next(&mut stream, &opened) => if taken? {
                    return Err(bad());
                },
            }
        }
    }
}

fn bad() -> io::Error {
    io::Error::other("a bad answer from the secret mount")
}

fn message(values: &Values) -> io::Result<Vec<u8>> {
    let sent: BTreeMap<&str, Sent> = values
        .iter()
        .map(|(name, held)| {
            let value = held.value.clone();
            let expires_at = held.expires_at;
            (name.as_str(), Sent { value, expires_at })
        })
        .collect();
    let mut line = serde_json::to_vec(&sent)?;
    line.push(b'\n');
    Ok(line)
}

/// What arrived and is not a whole line yet. It stays here, so `next` can be cancelled.
#[derive(Default)]
struct Heard(Vec<u8>);

impl Heard {
    /// Takes one line: true for the answer to a message, false for a reported file.
    async fn next(&mut self, stream: &mut UnixStream, opened: &impl Fn(&str)) -> io::Result<bool> {
        loop {
            if let Some(end) = self.0.iter().position(|byte| *byte == b'\n') {
                let line: Vec<u8> = self.0.drain(..=end).collect();
                if line == TAKEN {
                    return Ok(true);
                }
                let name = std::str::from_utf8(&line[..end])
                    .ok()
                    .and_then(|line| line.strip_prefix(OPENED))
                    .ok_or_else(bad)?;
                opened(name);
                return Ok(false);
            }
            if self.0.len() > MAX_LINE {
                return Err(bad());
            }
            let mut chunk = [0; MAX_LINE];
            match stream.read(&mut chunk).await? {
                0 => return Err(io::Error::other("the secret mount closed its connection")),
                read => self.0.extend_from_slice(&chunk[..read]),
            }
        }
    }
}
