use std::io::{self, BufRead, IsTerminal};

use rustix::termios::{self, LocalModes, OptionalActions};
use serde_json::json;

use crate::libs::api::models::{Image, Me, Profile, Run};
use crate::libs::api::{self, now, Api};
use crate::libs::error::{CliError, Result};
use crate::libs::output;
use crate::libs::sign::random_hex;
use crate::libs::store::{Session, Store};

const DONE: [&str; 3] = ["COMPLETED", "FAILED", "CANCELLED"];

fn prompt(question: &str) -> Result<String> {
    output::ask(question);
    let mut line = String::new();
    io::stdin().lock().read_line(&mut line)?;
    Ok(line.trim_end_matches(['\r', '\n']).to_string())
}

/// Read from the terminal with the echo off, so the password never shows.
fn password_from_terminal() -> Result<String> {
    let stdin = io::stdin();
    if !stdin.is_terminal() {
        return Err(CliError::Usage(
            "no terminal to ask the password on: use --password-stdin".into(),
        ));
    }
    let terminal = |err: rustix::io::Errno| CliError::Terminal(err.to_string());
    let saved = termios::tcgetattr(&stdin).map_err(terminal)?;
    let mut quiet = saved.clone();
    quiet.local_modes.remove(LocalModes::ECHO);
    termios::tcsetattr(&stdin, OptionalActions::Now, &quiet).map_err(terminal)?;
    let answer = prompt("password: ");
    let _ = termios::tcsetattr(&stdin, OptionalActions::Now, &saved);
    output::note("");
    answer
}

pub async fn login(
    store: &Store,
    api_raw: Option<String>,
    user: Option<String>,
    password_stdin: bool,
) -> Result<()> {
    let saved = store.load().ok().flatten();
    let raw = api_raw
        .or_else(|| saved.as_ref().map(|session| session.api.clone()))
        .ok_or_else(|| CliError::Usage("name the api with --api or NAOS_API_URL".into()))?;
    let base = api::api_url(&raw)
        .ok_or_else(|| CliError::Usage("--api is an https url, or http to localhost".into()))?;
    let user = match user.or_else(|| saved.map(|session| session.user)) {
        Some(user) => user,
        None => prompt("user: ")?,
    };
    let password = if password_stdin {
        let mut line = String::new();
        io::stdin().lock().read_line(&mut line)?;
        line.trim_end_matches(['\r', '\n']).to_string()
    } else {
        password_from_terminal()?
    };
    let issued = api::login(&base, &user, &password).await?;
    drop(password);
    if issued.must_change {
        return Err(CliError::Usage(format!(
            "{user} must change the password first: do it in the web and log in again"
        )));
    }
    store.save(&Session {
        api: base.as_str().trim_end_matches('/').to_string(),
        user: user.clone(),
        credential: issued.credential,
        key: issued.key,
        expires_at: issued.expires_at,
    })?;
    output::line(format_args!(
        "logged in to {} as {user}",
        base.as_str().trim_end_matches('/')
    ))?;
    Ok(())
}

pub async fn whoami(api: &mut Api) -> Result<()> {
    let me: Me = api.get(&["auth", "me"], &[]).await?;
    let left = (api.session().expires_at - now()).max(0);
    output::line(format_args!(
        "{} ({}) at {}",
        me.name,
        me.id,
        api.session().api
    ))?;
    output::line(format_args!("features: {}", me.features.join(", ")))?;
    output::line(format_args!(
        "credential ends in {}m, renewed while in use",
        left / 60
    ))?;
    Ok(())
}

pub fn table(rows: &[Vec<String>]) -> String {
    let width = rows.iter().map(Vec::len).max().unwrap_or(0);
    let widths: Vec<usize> = (0..width)
        .map(|column| {
            rows.iter()
                .filter_map(|row| row.get(column))
                .map(|cell| cell.chars().count())
                .max()
                .unwrap_or(0)
        })
        .collect();
    let mut out = String::new();
    for row in rows {
        let cells: Vec<String> = row
            .iter()
            .zip(&widths)
            .map(|(cell, width)| format!("{cell:<width$}"))
            .collect();
        out.push_str(cells.join("  ").trim_end());
        out.push('\n');
    }
    out
}

pub async fn profiles(api: &mut Api, query: Option<String>) -> Result<()> {
    let query: Vec<(&str, String)> = query.map(|q| ("q", q)).into_iter().collect();
    let found: Vec<Profile> = api.get(&["profiles"], &query).await?;
    let mut rows = vec![vec![
        "NAME".into(),
        "ID".into(),
        "RUNS".into(),
        "ACTIVE".into(),
    ]];
    for profile in found {
        let active = profile
            .active_run
            .map(|run| format!("{} {}", run.id, run.status))
            .unwrap_or_default();
        rows.push(vec![
            profile.name,
            profile.id,
            profile.runs_total.to_string(),
            active,
        ]);
    }
    output::text(table(&rows))?;
    Ok(())
}

pub async fn find_profile(api: &mut Api, wanted: &str) -> Result<Profile> {
    let found: Vec<Profile> = api.get(&["profiles"], &[("q", wanted.to_string())]).await?;
    found
        .into_iter()
        .find(|profile| profile.name == wanted || profile.id == wanted)
        .ok_or_else(|| CliError::Usage(format!("no profile is named {wanted}")))
}

/// The image asked for by id, name, version or name:version, or else the newest one.
pub fn pick_image(images: Vec<Image>, wanted: Option<&str>) -> Result<Image> {
    let matches = |image: &Image, wanted: &str| {
        let name = image.name.as_deref().unwrap_or_default();
        image.id == wanted
            || image.version == wanted
            || name == wanted
            || format!("{name}:{}", image.version) == wanted
    };
    let mut fitting: Vec<Image> = images
        .into_iter()
        .filter(|image| image.boots_agents() && wanted.is_none_or(|wanted| matches(image, wanted)))
        .collect();
    fitting.sort_by_key(|image| image.created_at);
    fitting.pop().ok_or_else(|| match wanted {
        Some(wanted) => CliError::Usage(format!("no image is {wanted}")),
        None => CliError::Usage("the api holds no image".into()),
    })
}

/// Polls until the Run is STARTED; a Run that ends before that is an error.
pub async fn wait_started(api: &mut Api, run_id: &str) -> Result<Run> {
    let mut said = String::new();
    loop {
        let run: Run = api.get(&["runs", run_id], &[]).await?;
        if run.status == "STARTED" {
            return Ok(run);
        }
        if DONE.contains(&run.status.as_str()) || run.status == "WAITING_MERGE" {
            let reason = run.status_reason.as_deref().unwrap_or("no reason given");
            return Err(CliError::State(format!(
                "{run_id} is {}: {reason}",
                run.status
            )));
        }
        if said != run.status {
            output::note(format_args!("{run_id} is {}", run.status));
            said.clone_from(&run.status);
        }
        tokio::time::sleep(api.poll).await;
    }
}

pub async fn start(
    api: &mut Api,
    profile: &str,
    image: Option<&str>,
    runner: Option<String>,
) -> Result<Run> {
    let profile = find_profile(api, profile).await?;
    let images: Vec<Image> = api.get(&["images"], &[]).await?;
    let image = pick_image(images, image)?;
    let body = json!({
        "image": {"id": image.id, "digest": image.digest},
        "runner": runner,
    });
    let key = random_hex(16)?;
    let run: Run = api
        .post(
            &["profiles", &profile.id, "runs"],
            &body,
            &[("Idempotency-Key", key)],
        )
        .await?;
    output::note(format_args!(
        "{} started from {} on image {} {}",
        run.id,
        profile.name,
        image.name.as_deref().unwrap_or(&image.id),
        image.version
    ));
    wait_started(api, &run.id).await
}

pub async fn runs(
    api: &mut Api,
    state: Option<String>,
    status: Option<String>,
    limit: u32,
) -> Result<()> {
    let mut query = vec![("limit", limit.to_string())];
    query.extend(state.map(|state| ("state", state)));
    query.extend(status.map(|status| ("status", status)));
    let found: Vec<Run> = api.get(&["runs"], &query).await?;
    let mut rows = vec![vec![
        "ID".into(),
        "SEQ".into(),
        "STATUS".into(),
        "RUNNER".into(),
        "CHANGES".into(),
        "AGE".into(),
    ]];
    let clock = now();
    for run in found {
        let status = run.shown_status().to_owned();
        let changes = run
            .merge
            .map(|merge| format!("{} ({} conflicts)", merge.changed, merge.conflicts))
            .unwrap_or_default();
        rows.push(vec![
            run.id,
            run.seq.to_string(),
            status,
            run.runner.map(|runner| runner.name).unwrap_or_default(),
            changes,
            age(clock - run.created_at),
        ]);
    }
    output::text(table(&rows))?;
    Ok(())
}

pub fn age(seconds: i64) -> String {
    match seconds.max(0) {
        s if s < 120 => format!("{s}s"),
        s if s < 7200 => format!("{}m", s / 60),
        s if s < 172_800 => format!("{}h", s / 3600),
        s => format!("{}d", s / 86400),
    }
}

pub async fn stop(api: &mut Api, run_id: &str) -> Result<()> {
    let run: Run = api.post(&["runs", run_id, "stop"], &json!({}), &[]).await?;
    output::line(format_args!("{} is {}", run.id, run.status))?;
    Ok(())
}

/// Suspends or resumes a Run, `action` naming which, and says where it stands.
pub async fn hold(api: &mut Api, run_id: &str, action: &str) -> Result<String> {
    let run: Run = api.post(&["runs", run_id, action], &json!({}), &[]).await?;
    Ok(format!("{} is {}", run.id, run.shown_status()))
}

#[cfg(test)]
mod tests;
