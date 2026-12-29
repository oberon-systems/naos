#![deny(clippy::print_stdout, clippy::print_stderr)]

mod libs;

use std::io::IsTerminal;
use std::process::ExitCode;

use clap::{Args, Parser, Subcommand};

use libs::api::Api;
use libs::commands;
use libs::console::{self, Via};
use libs::error::{CliError, Result};
use libs::grants::{self, Answer, Mode};
use libs::merge::{self, Choice};
use libs::output;
use libs::store::Store;

/// Terminal client for naos.
#[derive(Debug, Parser)]
#[command(name = "naos-cli", version, about)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Log in; only the credential is kept, never the password.
    Login {
        #[arg(long, env = "NAOS_API_URL")]
        api: Option<String>,
        #[arg(long, env = "NAOS_USER")]
        user: Option<String>,
        /// Read the password from the first line of stdin.
        #[arg(long)]
        password_stdin: bool,
    },
    /// End every credential of this user and forget the local one.
    Logout,
    /// Who the saved credential belongs to.
    Whoami,
    /// List the profiles.
    Profiles {
        #[arg(long)]
        query: Option<String>,
    },
    /// Start a Run from a profile and attach to its console.
    Run {
        profile: String,
        /// Image id, name, version or name:version; the newest image by default.
        #[arg(long)]
        image: Option<String>,
        #[arg(long)]
        runner: Option<String>,
        /// Leave the console alone once the Run has started.
        #[arg(long)]
        detach: bool,
        /// Reach the console straight from the runner, through the api, or the first that works.
        #[arg(long, value_enum, default_value_t = Via::Auto)]
        via: Via,
    },
    /// List the Runs.
    Runs {
        #[arg(long, value_parser = ["active", "queued", "waiting_merge", "failed"])]
        state: Option<String>,
        #[arg(long)]
        status: Option<String>,
        #[arg(long, default_value_t = 50, value_parser = clap::value_parser!(u32).range(1..=100))]
        limit: u32,
    },
    /// Work in a Run's console; Ctrl-] detaches.
    Attach {
        run: String,
        /// Reach the console straight from the runner, through the api, or the first that works.
        #[arg(long, value_enum, default_value_t = Via::Auto)]
        via: Via,
    },
    /// Stop a Run; its changes wait for a merge.
    Stop { run: String },
    /// Pause a started Run's VM; its session waits as it is.
    Suspend { run: String },
    /// Let a suspended Run's VM go on.
    Resume { run: String },
    /// Review and merge a Run's changes into the host.
    Merge(MergeArgs),
    /// List what the Run's agent asked for, and what it holds.
    Grants { run: String },
    /// Allow a grant request, named by its seq or id.
    Grant {
        run: String,
        grant: String,
        #[arg(value_enum)]
        mode: Mode,
    },
    /// Deny a grant request.
    Deny { run: String, grant: String },
    /// Take an allowed grant back.
    Revoke { run: String, grant: String },
}

#[derive(Debug, Args)]
struct MergeArgs {
    run: String,
    /// Merge now while the Run goes on, through a checkpoint.
    #[arg(long)]
    now: bool,
    /// List the entries and leave.
    #[arg(long, conflicts_with_all = ["diff", "all", "path", "resolve", "reject"])]
    list: bool,
    /// Show the diff of one entry, by number or path.
    #[arg(long, value_name = "ENTRY", conflicts_with_all = ["all", "path", "resolve", "reject"])]
    diff: Option<String>,
    /// Select every entry.
    #[arg(long, conflicts_with_all = ["path", "reject"])]
    all: bool,
    /// Select one entry, by number or path; repeat for more.
    #[arg(long, value_name = "ENTRY", conflicts_with = "reject")]
    path: Vec<String>,
    /// Resolve a conflict: PATH=take|skip|export.
    #[arg(long, value_name = "PATH=HOW", conflicts_with = "reject")]
    resolve: Vec<String>,
    /// Merge nothing.
    #[arg(long)]
    reject: bool,
}

fn main() -> ExitCode {
    let cli = Cli::parse();
    let outcome = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(CliError::from)
        .and_then(|runtime| runtime.block_on(run(cli)));
    match outcome {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            output::note(format_args!("naos-cli: {err}"));
            ExitCode::FAILURE
        }
    }
}

async fn run(cli: Cli) -> Result<()> {
    let store = Store::from_env()?;
    if let Command::Login {
        api,
        user,
        password_stdin,
    } = cli.command
    {
        return commands::login(&store, api, user, password_stdin).await;
    }
    let mut api = Api::open(store)?;
    match cli.command {
        Command::Login { .. } => Ok(()),
        Command::Logout => {
            api.logout().await?;
            output::line("logged out")?;
            Ok(())
        }
        Command::Whoami => commands::whoami(&mut api).await,
        Command::Profiles { query } => commands::profiles(&mut api, query).await,
        Command::Run {
            profile,
            image,
            runner,
            detach,
            via,
        } => {
            let run = commands::start(&mut api, &profile, image.as_deref(), runner).await?;
            if detach {
                output::line(run.id)?;
                return Ok(());
            }
            console::attach(&mut api, &run.id, via).await.map(|_| ())
        }
        Command::Runs {
            state,
            status,
            limit,
        } => commands::runs(&mut api, state, status, limit).await,
        Command::Attach { run, via } => console::attach(&mut api, &run, via).await.map(|_| ()),
        Command::Stop { run } => commands::stop(&mut api, &run).await,
        Command::Suspend { run } => {
            output::line(commands::hold(&mut api, &run, "suspend").await?)?;
            Ok(())
        }
        Command::Resume { run } => {
            output::line(commands::hold(&mut api, &run, "resume").await?)?;
            Ok(())
        }
        Command::Grants { run } => grants::list(&mut api, &run).await,
        Command::Grant { run, grant, mode } => {
            grants::answer(&mut api, &run, &grant, Answer::Allow(mode)).await
        }
        Command::Deny { run, grant } => grants::answer(&mut api, &run, &grant, Answer::Deny).await,
        Command::Revoke { run, grant } => {
            grants::answer(&mut api, &run, &grant, Answer::Revoke).await
        }
        Command::Merge(args) => {
            let choice = Choice {
                list: args.list,
                diff: args.diff,
                all: args.all,
                paths: args.path,
                resolve: args.resolve,
                reject: args.reject,
                interactive: std::io::stdin().is_terminal(),
            };
            if args.now {
                merge::checkpoint_merge(&mut api, &args.run, &choice).await
            } else {
                merge::final_merge(&mut api, &args.run, &choice).await
            }
        }
    }
}
