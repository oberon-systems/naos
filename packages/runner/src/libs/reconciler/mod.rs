use std::collections::{BTreeMap, HashSet};

use crate::libs::api::{
    Api, CheckpointFailure, CheckpointStatus, DesiredRun, DesiredState, DiffReport, LeaseReport,
    MergeReport, RunStatus, Transition,
};
use crate::libs::audit;
use crate::libs::checkpoint::{MERGE_FAILED, SNAPSHOT_FAILED};
use crate::libs::credentials::Credentials;
use crate::libs::error::AgentError;
use crate::libs::image::ImageSource;
use crate::libs::runtime::{LocalVm, Runtime};

pub const VM_LOST: &str = "vm lost";
pub const VM_START_FAILED: &str = "vm start failed";
pub const COLLECTION_FAILED: &str = "collection failed";

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Action {
    Claim(String),
    Start(String),
    Sync(LocalVm),
    /// Takes, or applies, the open checkpoint of a Run.
    Checkpoint(LocalVm),
    Fail {
        run_id: String,
        from: RunStatus,
        reason: &'static str,
    },
    Stop {
        run_id: String,
        vm: Option<LocalVm>,
    },
    Collect(LocalVm),
    Merge(LocalVm),
    DestroyOrphan(LocalVm),
}

pub fn plan(desired: &[DesiredRun], actual: &[LocalVm]) -> Vec<Action> {
    let mut actions = Vec::new();
    let mut vms: BTreeMap<&str, &LocalVm> = BTreeMap::new();
    for vm in actual {
        if vms.contains_key(vm.run_id.as_str()) {
            actions.push(Action::DestroyOrphan(vm.clone()));
        } else {
            vms.insert(&vm.run_id, vm);
        }
    }

    let mut seen = HashSet::new();
    for run in desired.iter().filter(|run| seen.insert(run.id.as_str())) {
        let (live, dead) = match vms.remove(run.id.as_str()).cloned() {
            Some(vm) if vm.running => (Some(vm), None),
            other => (None, other),
        };
        let run_id = run.id.clone();
        match run.status {
            RunStatus::Pending => {
                actions.extend(dead.map(Action::DestroyOrphan));
                actions.push(Action::Claim(run_id));
            }
            RunStatus::Starting => {
                actions.extend(dead.map(Action::DestroyOrphan));
                actions.push(Action::Start(run_id));
            }
            RunStatus::Started => match live {
                Some(vm) => {
                    actions.push(Action::Sync(vm.clone()));
                    if run.checkpoint.is_some() {
                        actions.push(Action::Checkpoint(vm));
                    }
                }
                None => {
                    actions.push(Action::Fail {
                        run_id,
                        from: RunStatus::Started,
                        reason: VM_LOST,
                    });
                    actions.extend(dead.map(Action::DestroyOrphan));
                }
            },
            RunStatus::Stopping => actions.push(Action::Stop {
                run_id,
                vm: live.or(dead),
            }),
            // A decided checkpoint goes to the host first, so the final diff no longer holds it.
            RunStatus::Collecting => match live.or(dead) {
                Some(vm) => {
                    if run
                        .checkpoint
                        .as_ref()
                        .is_some_and(|open| open.decision.is_some())
                    {
                        actions.push(Action::Checkpoint(vm.clone()));
                    }
                    actions.push(Action::Collect(vm));
                }
                None => actions.push(Action::Fail {
                    run_id,
                    from: RunStatus::Collecting,
                    reason: VM_LOST,
                }),
            },
            RunStatus::WaitingMerge => match (live.or(dead), &run.merge) {
                (Some(vm), Some(_)) => actions.push(Action::Merge(vm)),
                (Some(_), None) => {}
                (None, _) => actions.push(Action::Fail {
                    run_id,
                    from: RunStatus::WaitingMerge,
                    reason: VM_LOST,
                }),
            },
            RunStatus::Completed | RunStatus::Failed | RunStatus::Cancelled => {
                actions.extend(live.or(dead).map(Action::DestroyOrphan));
            }
        }
    }

    actions.extend(vms.into_values().cloned().map(Action::DestroyOrphan));
    actions
}

#[cfg(test)]
pub async fn reconcile<A: Api + Sync, R: Runtime>(
    api: &A,
    runtime: &R,
    images: &dyn ImageSource,
    credentials: &Credentials,
    desired: &DesiredState,
    actual: &[LocalVm],
) -> usize {
    reconcile_within(
        api,
        runtime,
        images,
        credentials,
        desired,
        actual,
        usize::MAX,
    )
    .await
}

/// The API assigns no more than the capacity; the runner claims no more either, whatever it says.
pub async fn reconcile_within<A: Api + Sync, R: Runtime>(
    api: &A,
    runtime: &R,
    images: &dyn ImageSource,
    credentials: &Credentials,
    desired: &DesiredState,
    actual: &[LocalVm],
    capacity: usize,
) -> usize {
    let executor = Executor {
        api,
        runtime,
        images,
        credentials,
        desired,
    };
    let mut failures = 0;
    let mut free = capacity.saturating_sub(actual.iter().filter(|vm| vm.running).count());
    // A Run whose checkpoint is still being copied or applied waits for a later pass.
    let mut busy = HashSet::new();
    for action in plan(&desired.runs, actual) {
        if let Action::Claim(run_id) = &action {
            if free == 0 {
                tracing::warn!(run_id, "not claimed: the runner is at its capacity");
                continue;
            }
            free -= 1;
        }
        if let Action::Collect(vm) | Action::Merge(vm) = &action {
            if busy.contains(&vm.run_id) {
                continue;
            }
        }
        let applied = match &action {
            Action::Checkpoint(vm) => match executor.run(&vm.run_id) {
                Ok(run) => executor.checkpoint(run, vm).await.map(|settled| {
                    if !settled {
                        busy.insert(vm.run_id.clone());
                    }
                }),
                Err(err) => Err(err),
            },
            _ => executor.apply(&action).await,
        };
        if let Err(err) = applied {
            failures += 1;
            tracing::warn!(error = %err, ?action, "reconcile action failed");
        }
    }
    failures
}

fn find<'a>(desired: &'a DesiredState, run_id: &str) -> Result<&'a DesiredRun, AgentError> {
    desired
        .runs
        .iter()
        .find(|run| run.id == run_id)
        .ok_or_else(|| AgentError::Runtime(format!("run {run_id} is not desired")))
}

struct Executor<'a, A, R> {
    api: &'a A,
    runtime: &'a R,
    images: &'a dyn ImageSource,
    credentials: &'a Credentials,
    desired: &'a DesiredState,
}

impl<A: Api + Sync, R: Runtime> Executor<'_, A, R> {
    async fn apply(&self, action: &Action) -> Result<(), AgentError> {
        match action {
            Action::Claim(run_id) => {
                self.advance(run_id, RunStatus::Pending, RunStatus::Starting, None)
                    .await?;
                audit::run_claimed(run_id);
                // A PENDING Run can still change; what it holds is fixed once it is claimed.
                let claimed = self.api.desired(self.credentials).await?;
                self.start(find(&claimed, run_id)?).await
            }
            Action::Start(run_id) => self.start(self.run(run_id)?).await,
            Action::Sync(vm) => self.runtime.sync(self.run(&vm.run_id)?, vm).await,
            Action::Checkpoint(vm) => self.checkpoint(self.run(&vm.run_id)?, vm).await.map(drop),
            Action::Fail {
                run_id,
                from,
                reason,
            } => {
                self.advance(run_id, *from, RunStatus::Failed, Some(reason))
                    .await?;
                audit::run_failed(run_id, reason);
                Ok(())
            }
            Action::Stop { run_id, vm } => {
                if let Some(vm) = vm {
                    self.runtime.stop(vm).await?;
                }
                self.advance(run_id, RunStatus::Stopping, RunStatus::Collecting, None)
                    .await
            }
            Action::Collect(vm) => {
                let err = match self.runtime.collect(self.run(&vm.run_id)?, vm).await {
                    Ok(diff) => {
                        let report = DiffReport {
                            lease_id: &self.desired.lease_id,
                            entries: &diff.entries,
                        };
                        return self
                            .api
                            .report_diff(self.credentials, &vm.run_id, &report)
                            .await;
                    }
                    Err(err) => err,
                };
                self.advance(
                    &vm.run_id,
                    RunStatus::Collecting,
                    RunStatus::Failed,
                    Some(COLLECTION_FAILED),
                )
                .await?;
                audit::run_failed(&vm.run_id, COLLECTION_FAILED);
                Err(err)
            }
            Action::Merge(vm) => {
                let run = self.run(&vm.run_id)?;
                let Some(decision) = &run.merge else {
                    return Ok(());
                };
                let outcome = self.runtime.merge(run, vm, decision).await?;
                let report = MergeReport {
                    lease_id: &self.desired.lease_id,
                    outcome: &outcome,
                };
                self.api
                    .report_merge(self.credentials, &vm.run_id, &report)
                    .await
            }
            Action::DestroyOrphan(vm) => {
                self.runtime.destroy(vm).await?;
                audit::orphan_destroyed(vm);
                Ok(())
            }
        }
    }

    /// A requested checkpoint is copied and collected while the Run is up; a decided one is
    /// applied. A failure is told to the API, which ends the checkpoint and leaves the Run alone.
    /// False while the copy or the merge is still going on.
    async fn checkpoint(&self, run: &DesiredRun, vm: &LocalVm) -> Result<bool, AgentError> {
        let Some(open) = &run.checkpoint else {
            return Ok(true);
        };
        let (credentials, lease_id) = (self.credentials, self.desired.lease_id.as_str());
        let done = match (open.status, &open.decision) {
            (CheckpointStatus::Requested | CheckpointStatus::Collecting, _)
                if run.status == RunStatus::Started =>
            {
                if open.status == CheckpointStatus::Requested {
                    let lease = LeaseReport { lease_id };
                    self.api
                        .checkpoint_collecting(credentials, &run.id, open.seq, &lease)
                        .await?;
                }
                match self.runtime.checkpoint(run, vm, open.seq).await {
                    Ok(None) => return Ok(false),
                    Ok(Some(diff)) => {
                        let report = DiffReport {
                            lease_id,
                            entries: &diff.entries,
                        };
                        return self
                            .api
                            .report_checkpoint_diff(credentials, &run.id, open.seq, &report)
                            .await
                            .map(|()| true);
                    }
                    Err(err) => (err, SNAPSHOT_FAILED),
                }
            }
            (CheckpointStatus::Waiting, Some(decision)) => {
                match self
                    .runtime
                    .merge_checkpoint(run, vm, open.seq, decision)
                    .await
                {
                    Ok(None) => return Ok(false),
                    Ok(Some(outcome)) => {
                        let report = MergeReport {
                            lease_id,
                            outcome: &outcome,
                        };
                        return self
                            .api
                            .report_checkpoint_merge(credentials, &run.id, open.seq, &report)
                            .await
                            .map(|()| true);
                    }
                    Err(err) => (err, MERGE_FAILED),
                }
            }
            _ => return Ok(true),
        };
        let (done, reason) = match done {
            (AgentError::Checkpoint { reason, detail }, _) => {
                (AgentError::Checkpoint { reason, detail }, reason)
            }
            other => other,
        };
        let failure = CheckpointFailure { lease_id, reason };
        self.api
            .fail_checkpoint(credentials, &run.id, open.seq, &failure)
            .await?;
        Err(done)
    }

    fn run(&self, run_id: &str) -> Result<&DesiredRun, AgentError> {
        find(self.desired, run_id)
    }

    async fn start(&self, run: &DesiredRun) -> Result<(), AgentError> {
        let run_id = run.id.as_str();
        match self.runtime.ensure(run, self.images).await {
            Ok(_) => {
                self.advance(run_id, RunStatus::Starting, RunStatus::Started, None)
                    .await
            }
            Err(err) => {
                self.advance(
                    run_id,
                    RunStatus::Starting,
                    RunStatus::Failed,
                    Some(VM_START_FAILED),
                )
                .await?;
                audit::run_failed(run_id, VM_START_FAILED);
                Err(err)
            }
        }
    }

    async fn advance(
        &self,
        run_id: &str,
        expected: RunStatus,
        target: RunStatus,
        reason: Option<&str>,
    ) -> Result<(), AgentError> {
        let transition = Transition {
            lease_id: &self.desired.lease_id,
            expected,
            target,
            reason,
        };
        self.api
            .transition(self.credentials, run_id, &transition)
            .await
    }
}

#[cfg(test)]
mod tests;
