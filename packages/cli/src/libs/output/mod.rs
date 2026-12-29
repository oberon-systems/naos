use std::fmt::Display;
use std::io::{self, ErrorKind, Write};

/// A reader that left early, as `head` does, ends the output and not the command.
fn put(out: &mut impl Write, text: &str) -> io::Result<()> {
    match out.write_all(text.as_bytes()).and_then(|()| out.flush()) {
        Err(err) if err.kind() == ErrorKind::BrokenPipe => Ok(()),
        done => done,
    }
}

pub fn text(text: impl Display) -> io::Result<()> {
    put(&mut io::stdout().lock(), &text.to_string())
}

pub fn line(text: impl Display) -> io::Result<()> {
    put(&mut io::stdout().lock(), &format!("{text}\n"))
}

/// Asks on stderr, the cursor left after the question.
pub fn ask(question: impl Display) {
    let _ = put(&mut io::stderr().lock(), &question.to_string());
}

/// Says a line on stderr; there is nowhere left to report that it failed.
pub fn note(text: impl Display) {
    let _ = put(&mut io::stderr().lock(), &format!("{text}\n"));
}

#[cfg(test)]
mod tests;
