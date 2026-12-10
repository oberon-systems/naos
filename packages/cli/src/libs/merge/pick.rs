use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write;

use serde_json::{json, Value};

use crate::libs::api::models::{Conflict, Entry};

pub const RESOLUTIONS: [&str; 3] = ["take", "skip", "export"];

pub const HELP: &str = "\
  1 3-5          select or unselect entries by number
  a | n          select all | none
  d N            show the diff of entry N
  r N take|skip|export   resolve the conflict on entry N
  l              list again
  m              merge what is selected
  x              reject the whole diff
  q              leave without deciding
";

#[derive(Debug, Clone, PartialEq)]
pub enum Step {
    Show(String),
    Diff(usize),
    Merge(Value, Vec<String>),
    Reject,
    Quit,
}

/// What the api would refuse, added up front: the created parent of a selected
/// path, and whatever moves a path out from under a selected deleted directory.
pub fn complete(entries: &[Entry], selected: &BTreeSet<String>) -> BTreeSet<String> {
    let live: Vec<&Entry> = entries.iter().filter(|entry| entry.live()).collect();
    let created_dirs: BTreeSet<&str> = live
        .iter()
        .filter(|entry| entry.change == "created" && entry.kind == "dir")
        .map(|entry| entry.path.as_str())
        .collect();
    let removed: Vec<(&str, &str)> = live
        .iter()
        .filter(|entry| matches!(entry.change.as_str(), "deleted" | "renamed"))
        .map(|entry| {
            let host = match (&entry.change[..], &entry.from) {
                ("renamed", Some(from)) => from.as_str(),
                _ => entry.path.as_str(),
            };
            (host, entry.path.as_str())
        })
        .collect();
    let mut chosen = selected.clone();
    loop {
        let mut wanted = Vec::new();
        for entry in live.iter().filter(|entry| chosen.contains(&entry.path)) {
            if let Some((parent, _)) = entry.path.rsplit_once('/') {
                if created_dirs.contains(parent) {
                    wanted.push(parent.to_string());
                }
            }
            if entry.change == "deleted" && entry.kind == "dir" {
                let prefix = format!("{}/", entry.path);
                wanted.extend(
                    removed
                        .iter()
                        .filter(|(host, _)| host.starts_with(&prefix))
                        .map(|(_, owner)| (*owner).to_string()),
                );
            }
        }
        let before = chosen.len();
        chosen.extend(wanted);
        if chosen.len() == before {
            return chosen;
        }
    }
}

pub struct Picker {
    pub entries: Vec<Entry>,
    pub conflicts: Vec<Conflict>,
    pub selected: BTreeSet<String>,
    pub resolutions: BTreeMap<String, String>,
}

impl Picker {
    /// Everything the agent changed starts selected, except what waits for a person.
    pub fn new(entries: Vec<Entry>, conflicts: Vec<Conflict>) -> Self {
        let selected = entries
            .iter()
            .filter(|entry| entry.live() && !entry.sensitive && !entry.skipped_before)
            .map(|entry| entry.path.clone())
            .collect();
        Self {
            entries,
            conflicts,
            selected,
            resolutions: BTreeMap::new(),
        }
    }

    pub fn find(&self, wanted: &str) -> Option<usize> {
        self.entries
            .iter()
            .position(|entry| entry.path == wanted.trim_end_matches('/'))
            .or_else(|| wanted.parse::<usize>().ok())
            .filter(|index| self.entries.get(*index).is_some_and(Entry::live))
    }

    pub fn select_only(&mut self, wanted: &[String]) -> Result<(), String> {
        self.selected.clear();
        for item in wanted {
            let index = self
                .find(item)
                .ok_or_else(|| format!("{item} is not a mergeable entry"))?;
            self.selected.insert(self.entries[index].path.clone());
        }
        Ok(())
    }

    pub fn select_all(&mut self) {
        self.selected = self
            .entries
            .iter()
            .filter(|entry| entry.live())
            .map(|entry| entry.path.clone())
            .collect();
    }

    pub fn resolve(&mut self, wanted: &str, how: &str) -> Result<(), String> {
        let index = self
            .find(wanted)
            .ok_or_else(|| format!("{wanted} is not a mergeable entry"))?;
        let path = self.entries[index].path.clone();
        if !self.conflicts.iter().any(|conflict| conflict.path == path) {
            return Err(format!("{path} has no conflict"));
        }
        if !RESOLUTIONS.contains(&how) {
            return Err(format!("{how} is not one of take, skip, export"));
        }
        self.selected.insert(path.clone());
        self.resolutions.insert(path, how.to_string());
        Ok(())
    }

    /// The body the api takes, and the paths added because a selected one needs them.
    pub fn decision(&self) -> Result<(Value, Vec<String>), String> {
        let open: Vec<&str> = self
            .conflicts
            .iter()
            .filter(|conflict| {
                self.selected.contains(&conflict.path)
                    && !self.resolutions.contains_key(&conflict.path)
            })
            .map(|conflict| conflict.path.as_str())
            .collect();
        if !open.is_empty() {
            return Err(format!(
                "resolve or unselect the conflicts first: {}",
                open.join(", ")
            ));
        }
        let chosen = complete(&self.entries, &self.selected);
        let added = chosen.difference(&self.selected).cloned().collect();
        let resolutions: BTreeMap<&String, &String> = self
            .resolutions
            .iter()
            .filter(|(path, _)| chosen.contains(*path))
            .collect();
        let body = json!({"paths": chosen, "resolutions": resolutions});
        Ok((body, added))
    }

    pub fn table(&self) -> String {
        let mut out = String::new();
        for (index, entry) in self.entries.iter().enumerate() {
            if !entry.live() {
                let reason = entry.reason.as_deref().unwrap_or("refused by the runner");
                let _ = writeln!(
                    out,
                    "         -  {:<9} {}  ({reason})",
                    "rejected", entry.path
                );
                continue;
            }
            let mark = if self.selected.contains(&entry.path) {
                "x"
            } else {
                " "
            };
            let mut notes = Vec::new();
            if let Some(from) = &entry.from {
                notes.push(format!("from {from}"));
            }
            if entry.sensitive {
                notes.push("sensitive".into());
            }
            if entry.skipped_before {
                notes.push("left out before".into());
            }
            if let Some(how) = self.resolutions.get(&entry.path) {
                notes.push(format!("conflict: {how}"));
            } else if self
                .conflicts
                .iter()
                .any(|conflict| conflict.path == entry.path)
            {
                notes.push("conflict".into());
            }
            let notes = if notes.is_empty() {
                String::new()
            } else {
                format!("  ({})", notes.join(", "))
            };
            let slash = if entry.kind == "dir" { "/" } else { "" };
            let _ = writeln!(
                out,
                "  [{mark}] {index:>4}  {:<9} {}{slash}{notes}",
                entry.change, entry.path
            );
        }
        for conflict in &self.conflicts {
            let _ = writeln!(out, "  conflict on {}: {}", conflict.path, conflict.reason);
        }
        out
    }

    fn toggle(&mut self, words: &[&str]) -> Result<(), String> {
        let mut indexes = Vec::new();
        for word in words {
            let (first, last) = word.split_once('-').unwrap_or((word, word));
            let (first, last) = first
                .parse::<usize>()
                .ok()
                .zip(last.parse::<usize>().ok())
                .ok_or_else(|| format!("{word} is not a number or a range"))?;
            indexes.extend(first..=last);
        }
        for index in indexes {
            let entry = self
                .entries
                .get(index)
                .filter(|entry| entry.live())
                .ok_or_else(|| format!("{index} is not a mergeable entry"))?;
            let path = entry.path.clone();
            if !self.selected.remove(&path) {
                self.selected.insert(path);
            }
        }
        Ok(())
    }

    pub fn step(&mut self, line: &str) -> Step {
        let words: Vec<&str> = line.split_whitespace().collect();
        let outcome = match words.as_slice() {
            [] | ["l"] => Ok(Step::Show(self.table())),
            ["?" | "h" | "help"] => Ok(Step::Show(HELP.to_string())),
            ["a"] => {
                self.select_all();
                Ok(Step::Show(self.table()))
            }
            ["n"] => {
                self.selected.clear();
                Ok(Step::Show(self.table()))
            }
            ["d", number] => match number.parse::<usize>() {
                Ok(index) if self.entries.get(index).is_some_and(Entry::readable) => {
                    Ok(Step::Diff(index))
                }
                _ => Err(format!("entry {number} has no content to show")),
            },
            ["r", number, how] => self.resolve(number, how).map(|()| Step::Show(self.table())),
            ["m"] => self
                .decision()
                .map(|(body, added)| Step::Merge(body, added)),
            ["x"] => Ok(Step::Reject),
            ["q"] => Ok(Step::Quit),
            numbers => self.toggle(numbers).map(|()| Step::Show(self.table())),
        };
        outcome.unwrap_or_else(|reason| Step::Show(format!("{reason}\n")))
    }
}
