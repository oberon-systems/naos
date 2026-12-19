mod libs;

use std::process::ExitCode;
use std::sync::Arc;

use tokio::signal::unix::{signal, SignalKind};
use tokio::sync::Notify;
use tracing_subscriber::EnvFilter;

use libs::a2a::runs::ApiTasks;
use libs::agent::Agent;
use libs::api::HttpApi;
use libs::audit::{self, Spool};
use libs::config::{self, Config};
use libs::console;
use libs::console::ship::{Shipper, SHIP_INTERVAL};
use libs::content;
use libs::credentials::CredentialStore;
use libs::error::AgentError;
use libs::image::HttpImages;
use libs::runtime::QemuRuntime;
use libs::secrets;
use libs::wake;

const USAGE: &str = "usage: naos-runner [console <run_id>]";

fn main() -> ExitCode {
    tracing_subscriber::fmt()
        .json()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .with_writer(std::io::stderr)
        .init();

    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            tracing::error!(error = %err, "naos-runner stopped");
            ExitCode::FAILURE
        }
    }
}

fn run() -> Result<(), AgentError> {
    let mut args = std::env::args().skip(1);
    match args.next().as_deref() {
        None => {
            let config = config::load()?;
            tokio::runtime::Builder::new_multi_thread()
                .enable_all()
                .build()?
                .block_on(serve(config))
        }
        Some("console") => match (args.next(), args.next()) {
            // Without the full config there is no spool, and an attach nobody audits is refused.
            (Some(run_id), None) => {
                let config = config::load()?;
                config.prepare()?;
                let spool = Spool::new(&config.state_dir);
                audit::install(spool.clone());
                console::attach(&config.runtime.vm_dir, &run_id, &spool)
            }
            _ => Err(AgentError::Config(USAGE.into())),
        },
        // The runner starts this itself, one per VM with mounted secrets.
        Some(secrets::COMMAND) => match (args.next(), args.next()) {
            (Some(socket), Some(control)) => {
                secrets::server::serve(socket.as_ref(), control.as_ref(), args.collect())
            }
            _ => Err(AgentError::Config(USAGE.into())),
        },
        Some(_) => Err(AgentError::Config(USAGE.into())),
    }
}

async fn serve(config: Config) -> Result<(), AgentError> {
    config.prepare()?;
    audit::install(Spool::new(&config.state_dir));
    let api = HttpApi::new(config.api_url.clone())?;
    let tasks = ApiTasks::new(
        HttpApi::new(config.api_url.clone())?,
        CredentialStore::new(&config.state_dir),
    );
    let runtime = QemuRuntime::new(&config.runtime)?.with_tasks(Arc::new(tasks));
    let mut agent = Agent::new(&config, api, runtime, Box::new(HttpImages::new()?));
    let mut shipper = Shipper::new(
        HttpApi::new(config.api_url.clone())?,
        config.api_url.clone(),
        CredentialStore::new(&config.state_dir),
        config.runtime.vm_dir.clone(),
    )
    .with_direct(agent.direct());
    tokio::spawn(console::direct::serve(
        agent.direct(),
        config.state_dir.join(console::direct::DIR),
    ));
    tokio::spawn(async move {
        loop {
            if let Err(err) = shipper.tick().await {
                tracing::warn!(error = %err, "console shipping failed");
            }
            tokio::time::sleep(SHIP_INTERVAL).await;
        }
    });
    tokio::spawn(libs::browser::view::serve(
        config.api_url.clone(),
        CredentialStore::new(&config.state_dir),
        config.runtime.vm_dir.clone(),
    ));
    tokio::spawn(content::serve(
        config.api_url.clone(),
        CredentialStore::new(&config.state_dir),
        config.runtime.vm_dir.clone(),
        Arc::clone(&config.runtime.unsecured),
    ));
    let woken = Arc::new(Notify::new());
    tokio::spawn(wake::serve(
        config.api_url.clone(),
        CredentialStore::new(&config.state_dir),
        Arc::clone(&woken),
    ));
    let mut terminate = signal(SignalKind::terminate())?;
    tracing::info!(name = %config.name, capacity = config.capacity, "naos-runner started");

    loop {
        match agent.cycle().await {
            Ok(0) => {}
            Ok(failures) => tracing::warn!(failures, "reconcile cycle left failed actions"),
            Err(err) => tracing::warn!(error = %err, "reconcile cycle failed"),
        }
        // Stopping the agent leaves VMs running; the next start reconciles them.
        tokio::select! {
            _ = terminate.recv() => break,
            _ = tokio::signal::ctrl_c() => break,
            () = tokio::time::sleep(agent.pause()) => {}
            () = woken.notified() => {}
        }
    }
    tracing::info!("naos-runner stopped by signal");
    Ok(())
}
