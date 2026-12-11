//! A grant the operator allowed, as a network or shell gate holds it next to its own rules.
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Held {
    pub grant: String,
    pub once: bool,
    pub until: Option<u64>,
}

impl Held {
    pub fn of(grant: Option<String>, once: Option<bool>, until: Option<u64>) -> Option<Self> {
        grant.map(|grant| Self {
            grant,
            once: once.unwrap_or(false),
            until,
        })
    }

    /// A once grant serves only the call the broker charged to it; a timed one lapses on its own.
    pub fn admits(&self, charged: Option<&str>) -> bool {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |elapsed| elapsed.as_secs());
        self.until.is_none_or(|until| now < until)
            && (!self.once || charged == Some(self.grant.as_str()))
    }
}

#[cfg(test)]
mod tests;
